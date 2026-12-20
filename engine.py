"""Rules, data access, live lookups and the 15 preset questions (no AI needed).

Every number shown to a user comes from morpho.db / history.db or a live Morpho call made here.
The rules are the ones locked in the design doc (Q7).
"""
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pandas as pd
import requests

DB, HISTORY_DB = "morpho.db", "history.db"
API = "https://api.morpho.org"

# ---------------------------------------------------------------- rules (design doc Q7)
MIN_RANK_USD = 100_000          # markets/vaults under this are left out of rankings
TARGET_UTIL = 90                # Morpho's rate curve aims for 90% utilization
HOT_UTIL = 92                   # above this: running hot
FULL_UTIL = 99                  # at or above this: full
EASY_EXIT_PCT, TIGHT_EXIT_PCT = 9.5, 2   # a market at the 90% target has ~10% withdrawable: count that as easy
SPIKE_RATIO = 2                 # 6h APY more than 2x the 7d APY...
SPIKE_MIN_JUMP = 1              # ...and at least 1 percentage point higher (ignores 0.2% -> 0.6% noise)
CONCENTRATED_PCT = 50           # one wallet with more than half the borrows
SAFE_MIN_SUPPLY = 10_000_000
BAD_DEBT_USD = 1_000            # bad debt under this in 30 days is dust (busy markets show a few wei)
LIVE_CALL_BUDGET = 40
NOT_CHECKED = "Not checked: oracle drift, collateral DEX depth, rewards."


def util_label(util, stuck=False):
    if util is None or pd.isna(util):
        return "–"
    if util >= FULL_UTIL:
        return "Stuck" if stuck else "Full"
    if util > HOT_UTIL:
        return "Running hot"
    return "Normal"


def exit_label(withdrawable_usd, supply_usd):
    if not supply_usd or withdrawable_usd is None or pd.isna(withdrawable_usd) or pd.isna(supply_usd):
        return "–"
    share = withdrawable_usd / supply_usd * 100
    if withdrawable_usd < MIN_RANK_USD or share < TIGHT_EXIT_PCT:
        return "Hard"
    if share >= EASY_EXIT_PCT:
        return "Easy"
    return "Tight"


def is_spike(apy_6h, apy_7d):
    if apy_6h is None or apy_7d is None or pd.isna(apy_6h) or pd.isna(apy_7d) or apy_7d <= 0:
        return False
    return apy_6h > SPIKE_RATIO * apy_7d and apy_6h - apy_7d >= SPIKE_MIN_JUMP


# ---------------------------------------------------------------- data

def connect():
    """Read-only connection to morpho.db with history.db attached as `hist` when present."""
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, check_same_thread=False)
    if os.path.exists(HISTORY_DB):
        con.execute(f"ATTACH DATABASE 'file:{HISTORY_DB}?mode=ro' AS hist")
    return con


def q(sql, params=()):
    con = connect()
    try:
        return pd.read_sql_query(sql, con, params=params)
    finally:
        con.close()


def meta():
    try:
        m = dict(q("SELECT key, value FROM meta").values.tolist())
    except Exception:
        return {}
    counts = q("SELECT (SELECT COUNT(*) FROM markets) AS markets, (SELECT COUNT(*) FROM vaults) AS vaults, "
               "(SELECT COUNT(DISTINCT chain) FROM markets) AS chains").iloc[0].to_dict()
    m.update(counts)
    return m


def age_minutes(stamp):
    try:
        t = datetime.strptime(stamp, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds() / 60
    except Exception:
        return None


def stuck_ids():
    """Markets at 99%+ now and in each of the last 2 daily snapshots (over 48 hours full)."""
    try:
        d = q("""SELECT market_id FROM hist.markets_daily WHERE date >= date('now','-2 days')
                 GROUP BY market_id HAVING COUNT(*) >= 2 AND MIN(utilization_pct) >= ?""", (FULL_UTIL,))
        return set(d.market_id)
    except Exception:
        return set()


def history_days():
    try:
        return int(q("SELECT COUNT(DISTINCT date) n FROM hist.markets_daily").n.iloc[0])
    except Exception:
        return 0


def markets(min_supply=MIN_RANK_USD):
    df = q("SELECT * FROM markets WHERE supply_usd >= ?", (min_supply,))
    return add_labels(df)


def add_labels(df):
    if df.empty:
        for c in ("util_status", "exit", "spike", "market"):
            df[c] = []
        return df
    stuck = stuck_ids()
    df["util_status"] = [util_label(u, m in stuck) for u, m in zip(df.utilization_pct, df.market_id)]
    df["exit"] = [exit_label(w, s) for w, s in zip(df.withdrawable_usd, df.supply_usd)]
    df["spike"] = [is_spike(a, b) for a, b in zip(df.supply_apy_6h, df.supply_apy_7d)]
    df["withdrawable_pct"] = df.withdrawable_usd / df.supply_usd * 100
    df["market"] = df.collateral_symbol.fillna("?") + " / " + df.loan_symbol.fillna("?") + " · " + df.chain
    return df


def options():
    """Values for the preset dropdowns."""
    m = q("SELECT loan_symbol, collateral_symbol, chain, supply_usd FROM markets WHERE supply_usd >= ?", (MIN_RANK_USD,))
    v = q("SELECT name, chain, vault_address, asset_symbol, deposits_usd FROM vaults WHERE deposits_usd >= ? "
          "ORDER BY deposits_usd DESC", (MIN_RANK_USD,))
    by_size = lambda col: list(m.groupby(col).supply_usd.sum().sort_values(ascending=False).index)
    return {
        "loan": by_size("loan_symbol"),
        "collateral": [c for c in by_size("collateral_symbol") if c != "IDLE"],
        "chain": by_size("chain"),
        "vault_asset": list(v.groupby("asset_symbol").deposits_usd.sum().sort_values(ascending=False).index),
        "vaults": [f"{n} · {c}" for n, c in zip(v.name, v.chain)],
        "vault_keys": list(zip(v.chain, v.vault_address)),
    }


def market_choices(limit=400):
    df = markets()
    df = df.sort_values("supply_usd", ascending=False).head(limit)
    return [(f"{r.market} · LLTV {r.lltv_pct:g}% · {usd(r.supply_usd)}", r.chain_id, r.market_id) for r in df.itertuples()]


# ---------------------------------------------------------------- formatting

def usd(x):
    if x is None or pd.isna(x):
        return "–"
    for div, s in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(x) >= div:
            return f"${x / div:.2f}{s}" if div > 1e3 else f"${x / div:.0f}K"
    return f"${x:,.0f}"


def plural(n, word):
    return word if n == 1 else word + "s"


def pct(x, d=2):
    return "–" if x is None or pd.isna(x) else f"{x:.{d}f}%"


# ---------------------------------------------------------------- live lookups

class Budget(Exception):
    pass


class Live:
    """Morpho calls made while answering one question. Capped at LIVE_CALL_BUDGET."""

    def __init__(self, budget=LIVE_CALL_BUDGET):
        self.left = budget
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "morpho-ai-analyst/2.0"

    def get(self, path, params=None, full=False):
        if self.left <= 0:
            raise Budget("This question needs too many live lookups.")
        self.left -= 1
        time.sleep(0.25)
        try:
            r = self.s.get(API + path, params=params, timeout=20)
        except requests.RequestException:
            return None
        if r.status_code != 200:
            return None
        return r.json() if full else r.json().get("data")

    def top_borrower_pct(self, chain_id, market_id, total_borrow_tokens, decimals):
        d = self.get(f"/v0/blue/markets/{chain_id}:{market_id}/borrow-positions", {"limit": 1})
        if not d or not total_borrow_tokens:
            return 0.0 if d == [] else None
        return int(d[0]["borrow_assets"]) / 10 ** decimals / total_borrow_tokens * 100

    def bad_debt_30d(self, chain_id, market_id, decimals):
        """Bad debt (in loan tokens) from liquidations in the last 30 days. Liquidations come newest first,
        so read pages of 1,000 until one goes past 30 days (at most 5 pages; the busiest market needs 4)."""
        since, total, cursor = time.time() - 30 * 86400, 0, None
        for _ in range(5):
            params = {"type": "liquidate", "limit": 1000, **({"cursor": cursor} if cursor else {})}
            body = self.get(f"/v0/blue/markets/{chain_id}:{market_id}/transactions", params, full=True)
            if body is None:
                return None
            rows = body.get("data") or []
            total += sum(int(t["data"].get("bad_debt_assets") or 0) for t in rows if t["created_at"] >= since)
            cursor = body.get("cursor")
            if not rows or rows[-1]["created_at"] < since or not cursor:
                return total / 10 ** decimals
        return None   # too many liquidations to check in budget: treat as not checked

    def liquidity(self, chain_id, market_id):
        return self.get(f"/v0/blue/markets/{chain_id}:{market_id}/liquidity")


def decimals_of(chain_id, address):
    d = q("SELECT decimals FROM tokens WHERE chain_id=? AND address=?", (int(chain_id), address.lower()))
    return int(d.decimals.iloc[0]) if len(d) and d.decimals.iloc[0] is not None else 18


# ---------------------------------------------------------------- answers

@dataclass
class Answer:
    title: str
    text: str
    table: pd.DataFrame = field(default_factory=pd.DataFrame)
    chart: dict = field(default_factory=dict)      # see bars()
    notes: list = field(default_factory=list)
    source: str = "preset"                          # preset | ai | cant


def bars(labels, values, fmt, title):
    """A horizontal bar chart: one bar per label, biggest on top."""
    return {"labels": [str(x) for x in labels], "values": [None if pd.isna(v) else float(v) for v in values],
            "fmt": fmt, "title": title}


def cant(reason):
    return Answer("Can't answer this one", reason, source="cant")


MARKET_COLS = {"market": "Market", "lltv_pct": "LLTV %", "supply_apy_7d": "7d APY %", "supply_apy_6h": "6h APY %",
               "supply_usd": "Supply", "withdrawable_usd": "Withdrawable", "withdrawable_pct": "Withdrawable %",
               "utilization_pct": "Util %", "util_status": "Status", "exit": "Exit"}


def show(df, cols):
    out = df[list(cols)].rename(columns=cols).reset_index(drop=True)
    for c in out.columns:
        if c in ("Supply", "Borrow", "Withdrawable", "Deposits", "Available", "Amount", "Cap", "Supplied", "Borrowed"):
            out[c] = out[c].map(usd)
        elif out[c].dtype.kind == "f":
            out[c] = out[c].round(2)
    return out


def rank_by_apy(df):
    return df.sort_values(["supply_apy_7d", "supply_usd"], ascending=[False, False])


def _match(series, value):
    return series.fillna("").str.upper() == str(value).upper()


# 1, 2
def best_rate(token, chain=None):
    df = markets()
    df = df[_match(df.loan_symbol, token) & (df.collateral_symbol != "IDLE")]
    if chain:
        df = df[df.chain == chain]
    where = f" on {chain}" if chain else ""
    if df.empty:
        return cant(f"No {token} market{where} with at least $100k supplied.")
    df = rank_by_apy(df).head(10)
    top = df.iloc[0]
    text = (f"The best 7-day rate for lending {token}{where} is **{pct(top.supply_apy_7d)}** in "
            f"{top.market} (LLTV {top.lltv_pct:g}%). Exit is **{top.exit.lower()}**: "
            f"{usd(top.withdrawable_usd)} ({pct(top.withdrawable_pct, 1)} of supply) can be withdrawn now"
            + (", under the $100k floor." if top.withdrawable_usd < MIN_RANK_USD else "."))
    notes = ["Rates are 7-day averages and leave out rewards.", "Markets under $100k supplied are left out."]
    if df.spike.any():
        notes.insert(0, f"{int(df.spike.sum())} of these show a rate spike (6h rate over 2× the 7d rate).")
    return Answer(f"Best {token} rate{where}", text,
                  show(df, {k: MARKET_COLS[k] for k in ("market", "lltv_pct", "supply_apy_7d", "supply_usd", "withdrawable_pct", "util_status", "exit")}),
                  bars(df.market, df.supply_apy_7d, "pct", "7d APY"), notes)


# 3
def safest(token, live=None):
    live = live or Live()
    df = markets(SAFE_MIN_SUPPLY)
    df = df[_match(df.loan_symbol, token) & (df.collateral_symbol != "IDLE")]
    df = df[(df.utilization_pct <= HOT_UTIL) & (df.exit == "Easy") & ~df.spike]
    if df.empty:
        return cant(f"No {token} market passes the first checks (≥$10M supplied, utilization ≤92%, easy exit, no spike).")
    df = rank_by_apy(df).head(8)
    top_b, bad = [], []
    for r in df.itertuples():          # cheap check first for every candidate
        try:
            top_b.append(live.top_borrower_pct(r.chain_id, r.market_id, r.borrow_tokens, decimals_of(r.chain_id, r.loan_token)))
        except Budget:
            top_b.append(None)
    for r, t in zip(df.itertuples(), top_b):
        if t is not None and t >= CONCENTRATED_PCT:
            bad.append(None)           # already fails: don't spend calls on it
            continue
        try:
            b = live.bad_debt_30d(r.chain_id, r.market_id, decimals_of(r.chain_id, r.loan_token))
            price = r.supply_usd / r.supply_tokens if r.supply_tokens else None
            bad.append(b * price if b is not None and price else None)
        except Budget:
            bad.append(None)
    df["top_borrower_pct"], df["bad_debt_usd"] = top_b, bad

    def verdict(t, b):
        if t is not None and t >= CONCENTRATED_PCT:
            return "No: one borrower"
        if b is not None and b >= BAD_DEBT_USD:
            return "No: bad debt"
        if t is None or b is None:
            return "Not checked"
        return "Yes"
    df["passes"] = [verdict(t, b) for t, b in zip(top_b, bad)]
    ok = df[df.passes == "Yes"]
    if ok.empty:
        text = (f"The {token} market that passed the first checks fails the borrower or bad-debt check." if len(df) == 1
                else f"None of the {len(df)} biggest candidates for {token} pass every check.")
    else:
        t = ok.iloc[0]
        text = (f"**{len(ok)}** {token} market{'s' if len(ok) > 1 else ''} pass every check. The best rate among them is "
                f"**{pct(t.supply_apy_7d)}** in {t.market}, with {usd(t.supply_usd)} supplied, "
                f"utilization {pct(t.utilization_pct, 1)} and the largest borrower at {pct(t.top_borrower_pct, 1)} of borrows.")
    table = show(df, {"market": "Market", "supply_apy_7d": "7d APY %", "supply_usd": "Supply", "utilization_pct": "Util %",
                      "withdrawable_pct": "Withdrawable %", "top_borrower_pct": "Top borrower %", "passes": "Passes"})
    return Answer(f"Safest {token} markets", text, table, {},
                  ["Checks: ≥$10M supplied, utilization ≤92%, easy exit, no rate spike, top borrower <50%, "
                   "no bad debt over $1,000 in 30 days.",
                   NOT_CHECKED])


# 4
def can_withdraw(chain_id, market_id, live=None):
    live = live or Live()
    df = add_labels(q("SELECT * FROM markets WHERE chain_id=? AND market_id=?", (int(chain_id), market_id)))
    if df.empty:
        return cant("That market isn't in the data.")
    r = df.iloc[0]
    liq = live.liquidity(chain_id, market_id) or {}
    dec = decimals_of(chain_id, r.loan_token)
    price = (r.supply_usd / r.supply_tokens) if r.supply_tokens else None
    realloc = int(liq.get("reallocatable_liquidity") or 0) / 10 ** dec * price if price and liq else None
    text = (f"Right now **{usd(r.withdrawable_usd)}** can be withdrawn from {r.market}, which is "
            f"{pct(r.withdrawable_pct, 1)} of the {usd(r.supply_usd)} supplied. Exit is **{r.exit.lower()}** and "
            f"utilization is {pct(r.utilization_pct, 1)} ({r.util_status.lower()}).")
    if realloc:
        text += f" Vaults could move in about {usd(realloc)} more if needed."
    table = pd.DataFrame({"": ["Supply", "Borrow", "Withdrawable now", "Vaults could add", "Utilization", "7d APY", "6h APY"],
                          "Value": [usd(r.supply_usd), usd(r.borrow_usd), usd(r.withdrawable_usd), usd(realloc),
                                    pct(r.utilization_pct, 1), pct(r.supply_apy_7d), pct(r.supply_apy_6h)]})
    notes = ["At high utilization the rate climbs quickly, which pulls borrowers to repay and frees cash."]
    if r.spike:
        notes.insert(0, "The 6h rate is over 2× the 7d rate, a sign that cash just got tight.")
    return Answer("Can I withdraw?", text, table, {}, notes)


# 5
def rate_spikes():
    df = markets()
    df = df[df.spike].assign(ratio=lambda d: d.supply_apy_6h / d.supply_apy_7d).sort_values("ratio", ascending=False).head(15)
    if df.empty:
        return Answer("Rate spikes now", "No market with $100k+ supplied has a 6h rate over 2× its 7d rate right now.")
    t = df.iloc[0]
    text = (f"**{len(df)}** {plural(len(df), 'market')} {'has' if len(df) == 1 else 'have'} a 6h rate more than 2× their 7d rate. The biggest jump is {t.market}: "
            f"**{pct(t.supply_apy_6h)}** over the last 6 hours against {pct(t.supply_apy_7d)} over 7 days.")
    return Answer("Rate spikes now", text,
                  show(df, {"market": "Market", "supply_apy_6h": "6h APY %", "supply_apy_7d": "7d APY %",
                            "utilization_pct": "Util %", "supply_usd": "Supply"}), {},
                  ["A spike usually means utilization jumped and the rate curve is pushing borrowers to repay."])


# 6
def avoid():
    df = markets()
    reasons = []
    for r in df.itertuples():
        why = []
        if r.util_status in ("Full", "Stuck"):
            why.append(r.util_status.lower())
        if r.spike:
            why.append("rate spike")
        if r.exit == "Hard":
            why.append("hard exit")
        reasons.append(", ".join(why))
    df["why"] = reasons
    df = df[df.why != ""].sort_values("supply_usd", ascending=False).head(20)
    if df.empty:
        return Answer("Markets to avoid", "No market with $100k+ supplied is full, stuck, spiking or hard to exit right now.")
    text = (f"**{len(df)}** {plural(len(df), 'market')} with $100k+ supplied {'is' if len(df) == 1 else 'are'} full, stuck, spiking or hard to exit right now. "
            f"The largest is {df.iloc[0].market} with {usd(df.iloc[0].supply_usd)} supplied ({df.iloc[0].why}).")
    return Answer("Markets to avoid", text,
                  show(df, {"market": "Market", "why": "Why", "utilization_pct": "Util %", "withdrawable_pct": "Withdrawable %",
                            "supply_usd": "Supply"}), {},
                  ["Bad debt is checked in 'Safest markets' and single-market checks, not in this list."])


# 7, 8
def cheapest_borrow(token, collateral=None):
    df = markets()
    df = df[_match(df.loan_symbol, token) & (df.withdrawable_usd > 0) & (df.collateral_symbol != "IDLE")]
    if collateral:
        df = df[_match(df.collateral_symbol, collateral)]
    against = f" against {collateral}" if collateral else ""
    if df.empty:
        return cant(f"No {token} market{against} with $100k+ supplied.")
    df = df.sort_values(["borrow_apy_7d", "withdrawable_usd"], ascending=[True, False]).head(10)
    t = df.iloc[0]
    text = (f"The cheapest place to borrow {token}{against} is {t.market} at **{pct(t.borrow_apy_7d)}** (7-day average), "
            f"with up to {usd(t.withdrawable_usd)} available and LLTV {t.lltv_pct:g}%.")
    return Answer(f"Cheapest {token} borrow{against}", text,
                  show(df, {"market": "Market", "borrow_apy_7d": "7d borrow APY %", "borrow_apy_6h": "6h borrow APY %",
                            "lltv_pct": "LLTV %", "withdrawable_usd": "Available", "util_status": "Status"}),
                  bars(df.market, df.borrow_apy_7d, "pct", "7d borrow APY"),
                  ["Available = cash in the market you could borrow right now."])


def borrow_against(collateral):
    df = markets()
    df = df[_match(df.collateral_symbol, collateral) & (df.withdrawable_usd > 0)]
    if df.empty:
        return cant(f"No market with $100k+ supplied takes {collateral} as collateral.")
    df = df.sort_values("withdrawable_usd", ascending=False).head(15)
    loans = df.loan_symbol.unique()
    text = (f"You can borrow **{len(loans)}** token{'s' if len(loans) > 1 else ''} against {collateral} "
            f"({', '.join(loans[:6])}) across {df.chain.nunique()} chain{'s' if df.chain.nunique() > 1 else ''}. "
            f"The most cash is in {df.iloc[0].market}: {usd(df.iloc[0].withdrawable_usd)} at "
            f"{pct(df.iloc[0].borrow_apy_7d)} with LLTV {df.iloc[0].lltv_pct:g}%.")
    return Answer(f"Borrow against {collateral}", text,
                  show(df, {"market": "Market", "lltv_pct": "LLTV %", "borrow_apy_7d": "7d borrow APY %",
                            "withdrawable_usd": "Available", "util_status": "Status"}), {})


# 9, 10, 11, 12
def biggest_markets():
    df = markets().sort_values("supply_usd", ascending=False).head(15)
    t = df.iloc[0]
    total = q("SELECT SUM(supply_usd) s FROM markets").s.iloc[0]
    text = (f"The largest market is {t.market} with **{usd(t.supply_usd)}** supplied. "
            f"The top 15 hold {pct(df.supply_usd.sum() / total * 100, 0)} of the {usd(total)} supplied across all markets.")
    return Answer("Biggest markets", text,
                  show(df, {"market": "Market", "supply_usd": "Supply", "utilization_pct": "Util %", "supply_apy_7d": "7d APY %",
                            "exit": "Exit"}), bars(df.market, df.supply_usd, "usd", "Supply"),
                  ["Markets whose loan token has no USD price are left out."])


def by_chain():
    df = q("""SELECT chain, SUM(supply_usd) supply, SUM(borrow_usd) borrow, COUNT(*) markets
              FROM markets GROUP BY chain ORDER BY supply DESC""")
    total = df.supply.sum()
    t = df.iloc[0]
    text = (f"**{t.chain}** has the most lending: {usd(t.supply)} supplied, {pct(t.supply / total * 100, 0)} of the "
            f"{usd(total)} across {len(df)} {plural(len(df), 'chain')}.")
    raw = df.supply.tolist()
    out = df.assign(utilization=df.borrow / df.supply * 100).rename(
        columns={"chain": "Chain", "supply": "Supplied", "borrow": "Borrowed", "markets": "Markets", "utilization": "Util %"})
    out["Supplied"], out["Borrowed"], out["Util %"] = out.Supplied.map(usd), out.Borrowed.map(usd), out["Util %"].round(1)
    return Answer("Lending by chain", text, out, bars(df.chain, raw, "usd", "Supplied"))


def new_markets(days=30):
    df = markets()
    df = df[df.created_date >= (pd.Timestamp.utcnow() - pd.Timedelta(days=days)).strftime("%Y-%m-%d")]
    df = df.sort_values("supply_usd", ascending=False).head(15)
    if df.empty:
        return Answer("New markets", f"No market created in the last {days} days has reached $100k supplied.")
    text = (f"**{len(df)}** {plural(len(df), 'market')} created in the last {days} days already {'has' if len(df) == 1 else 'have'} $100k+ supplied. "
            f"The largest is {df.iloc[0].market} with {usd(df.iloc[0].supply_usd)}.")
    return Answer("New markets this month", text,
                  show(df, {"market": "Market", "created_date": "Created", "supply_usd": "Supply", "supply_apy_7d": "7d APY %",
                            "utilization_pct": "Util %"}), {})


def full_now():
    df = markets()
    df = df[df.utilization_pct >= FULL_UTIL].sort_values("supply_usd", ascending=False)
    if df.empty:
        return Answer("Full markets", "No market with $100k+ supplied is at 99%+ utilization right now.")
    stuck = int((df.util_status == "Stuck").sum())
    text = (f"**{len(df)}** {plural(len(df), 'market')} with $100k+ supplied {'is' if len(df) == 1 else 'are'} at 99%+ utilization, so lenders there can withdraw almost nothing. "
            f"{stuck} of them {'has' if stuck == 1 else 'have'} been full for over 48 hours (stuck).")
    if history_days() < 2:
        text += " (The stuck check needs 2 days of history, which the app is still building.)"
    return Answer("Full markets now", text,
                  show(df.head(20), {"market": "Market", "utilization_pct": "Util %", "util_status": "Status",
                                     "supply_apy_7d": "7d APY %", "supply_usd": "Supply"}), {})


# 13, 14, 15
def vaults():
    df = q("SELECT * FROM vaults WHERE deposits_usd >= ?", (MIN_RANK_USD,))
    df["vault"] = df.name + " · " + df.chain
    return df


VAULT_COLS = {"vault": "Vault", "curator_name": "Curator", "apy_7d": "7d APY %", "deposits_usd": "Deposits",
              "withdrawable_pct": "Withdrawable %", "performance_fee_pct": "Fee %"}


def best_vault(token):
    df = vaults()
    df = df[_match(df.asset_symbol, token)].sort_values(["apy_7d", "deposits_usd"], ascending=[False, False]).head(10)
    if df.empty:
        return cant(f"No {token} V2 vault with $100k+ deposits.")
    t = df.iloc[0]
    text = (f"The best 7-day rate in a {token} vault is **{pct(t.apy_7d)}** in {t.vault} (curated by {t.curator_name}), "
            f"after a {t.performance_fee_pct:g}% fee. {pct(t.withdrawable_pct, 0)} of its {usd(t.deposits_usd)} can be withdrawn now.")
    notes = ["Vault APY is net of fees and leaves out rewards."]
    if df.had_loss.fillna(0).any():
        notes.insert(0, "One or more of these vaults shows a past loss (depositors lost value at some point).")
    return Answer(f"Best {token} vault", text, show(df, VAULT_COLS), bars(df.vault, df.apy_7d, "pct", "7d APY"), notes)


def biggest_vaults():
    df = vaults().sort_values("deposits_usd", ascending=False)
    cur = df.groupby("curator_name").deposits_usd.sum().sort_values(ascending=False)
    t = df.iloc[0]
    text = (f"The largest V2 vault is {t.vault} with **{usd(t.deposits_usd)}**. By curator, **{cur.index[0]}** manages the most "
            f"({usd(cur.iloc[0])} across its V2 vaults), followed by {cur.index[1]} ({usd(cur.iloc[1])}).")
    return Answer("Biggest vaults and curators", text, show(df.head(15), VAULT_COLS),
                  bars(cur.head(10).index, cur.head(10).values, "usd", "Deposits by curator"))


def vault_lends(chain, address):
    v = q("SELECT * FROM vaults WHERE chain=? AND vault_address=?", (chain, address))
    if v.empty:
        return cant("That vault isn't in the data.")
    v = v.iloc[0]
    a = q("""SELECT a.market_id, a.amount_usd, a.pct_of_vault, a.cap_usd, m.* FROM vault_allocations a
             LEFT JOIN markets m ON m.chain_id=a.chain_id AND m.market_id=a.market_id
             WHERE a.chain=? AND a.vault_address=? AND a.amount_usd > 0 ORDER BY a.amount_usd DESC""", (chain, address))
    if a.empty:
        return Answer(f"Where {v['name']} lends", f"{v['name']} has no money in markets right now.")
    a = add_labels(a.loc[:, ~a.columns.duplicated()])
    a["market"] = a.market.where(a.loan_symbol.notna(), "Unlisted market " + a.market_id.fillna("").str[:10] + "…")
    t = a.iloc[0]
    text = (f"{v['name']} lends into **{len(a)}** markets. The largest slice is {t.market}: {usd(t.amount_usd)}, "
            f"{pct(t.pct_of_vault, 1)} of the vault. Its top 3 markets hold {pct(a.pct_of_vault.head(3).sum(), 0)}.")
    return Answer(f"Where {v['name']} lends", text,
                  show(a, {"market": "Market", "amount_usd": "Amount", "pct_of_vault": "% of vault", "cap_usd": "Cap",
                           "utilization_pct": "Util %", "supply_apy_7d": "7d APY %"}), {})


PRESETS = [
    # (label, function name, inputs)
    ("Best rate for a token", "best_rate", ["loan"]),
    ("Best rate for a token on a chain", "best_rate_chain", ["loan", "chain"]),
    ("Safest markets for a token", "safest", ["loan"]),
    ("Can I withdraw from a market?", "can_withdraw", ["market"]),
    ("Rate spikes now", "rate_spikes", []),
    ("Markets to avoid", "avoid", []),
    ("Cheapest to borrow a token against a collateral", "cheapest_borrow", ["loan", "collateral"]),
    ("What can I borrow against a collateral?", "borrow_against", ["collateral"]),
    ("Biggest markets", "biggest_markets", []),
    ("Lending by chain", "by_chain", []),
    ("New markets this month", "new_markets", []),
    ("Full markets now", "full_now", []),
    ("Best vault for a token", "best_vault", ["vault_asset"]),
    ("Biggest vaults and curators", "biggest_vaults", []),
    ("Where does a vault lend?", "vault_lends", ["vault"]),
]


def run_preset(name, **kw):
    if name == "best_rate_chain":
        return best_rate(kw["loan"], kw["chain"])
    if name == "best_rate":
        return best_rate(kw["loan"])
    if name == "safest":
        return safest(kw["loan"])
    if name == "can_withdraw":
        return can_withdraw(*kw["market"])
    if name == "cheapest_borrow":
        return cheapest_borrow(kw["loan"], kw.get("collateral"))
    if name == "borrow_against":
        return borrow_against(kw["collateral"])
    if name == "best_vault":
        return best_vault(kw["vault_asset"])
    if name == "vault_lends":
        return vault_lends(*kw["vault"])
    return globals()[name]()
