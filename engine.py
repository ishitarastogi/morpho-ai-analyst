"""Rules, data access, live lookups and the preset questions (no AI needed).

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
    v = q("SELECT name, chain, vault_address, asset_symbol, curator_name, deposits_usd FROM vaults WHERE deposits_usd >= ? "
          "ORDER BY deposits_usd DESC", (MIN_RANK_USD,))
    by_size = lambda col: list(m.groupby(col).supply_usd.sum().sort_values(ascending=False).index)
    return {
        "loan": by_size("loan_symbol"),
        "collateral": [c for c in by_size("collateral_symbol") if c != "IDLE"],
        "chain": by_size("chain"),
        "vault_asset": list(v.groupby("asset_symbol").deposits_usd.sum().sort_values(ascending=False).index),
        "vaults": [f"{n} · {c}" for n, c in zip(v.name, v.chain)],
        "vault_keys": list(zip(v.chain, v.vault_address)),
        "curator": list(v.assign(curator_name=v.curator_name.fillna("").replace("", "Unknown"))
                        .groupby("curator_name").deposits_usd.sum().sort_values(ascending=False).index),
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
        if c in ("Supply", "Borrow", "Withdrawable", "Deposits", "Available", "Amount", "Cap", "Supplied", "Borrowed", "Idle"):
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


# ---------------------------------------------------------------- more presets (saved data only, no live calls)
TREND_MIN_USD = 1_000_000       # "rising or falling", priciest borrow, hardest exits, concentration: $1M+ only
CATEGORY_NAMES = {"BTC": "BTC", "ETH": "ETH", "stablecoin": "stablecoin", "other": "other"}


def _num(x, d=2):
    """A plain number without trailing zeros (86, 91.5), or '–'."""
    return "–" if x is None or pd.isna(x) else f"{round(float(x), d):g}"


def _wavg(values, weights):
    """Size-weighted average, skipping missing values. Callers pass only $100k+ markets/vaults."""
    ok = values.notna() & weights.notna() & (weights > 0)
    w = weights[ok].sum()
    return (values[ok] * weights[ok]).sum() / w if w else None


def _lending(df):
    """Markets that count for lending questions: IDLE collateral markets left out, as in best_rate."""
    return df[df.collateral_symbol != "IDLE"]


def _one_market(chain_id, market_id):
    df = add_labels(q("SELECT * FROM markets WHERE chain_id=? AND market_id=?", (int(chain_id), market_id)))
    return None if df.empty else df.iloc[0]


def _curator(df):
    return df.curator_name.fillna("").replace("", "Unknown")


def _trend_text(n_up, n_down, n, what):
    flat = n - n_up - n_down
    return (f"Across **{n}** {what}, **{n_up}** {'has' if n_up == 1 else 'have'} a higher 7-day rate than 30-day rate and "
            f"**{n_down}** a lower one" + (f" ({flat} unchanged)." if flat else "."))


# market presets ------------------------------------------------
def market_snapshot(chain_id, market_id):
    r = _one_market(chain_id, market_id)
    if r is None:
        return cant("That market isn't in the data.")
    text = (f"{r.market} has **{usd(r.supply_usd)}** supplied and {usd(r.borrow_usd)} borrowed, so utilization is "
            f"{pct(r.utilization_pct, 1)} ({r.util_status.lower()}). Exit is **{r.exit.lower()}**: {usd(r.withdrawable_usd)} "
            f"can be withdrawn now. Lenders earn {pct(r.supply_apy_7d)} over 7 days and borrowers pay {pct(r.borrow_apy_7d)}.")
    windows = ["6h", "24h", "7d", "30d", "90d"]
    table = pd.DataFrame({"Window": windows,
                          "Supply APY %": [r[f"supply_apy_{w}"] for w in windows],
                          "Borrow APY %": [r[f"borrow_apy_{w}"] for w in windows]}).round(2)
    notes = [f"LLTV {_num(r.lltv_pct)}%. Created {r.created_date}. Rates leave out rewards."]
    if r.spike:
        notes.insert(0, "The 6h rate is over 2× the 7d rate, a sign that cash just got tight.")
    return Answer(f"{r.market} · LLTV {_num(r.lltv_pct)}%", text, table,
                  bars(windows, table["Supply APY %"], "pct", "Supply APY by window"), notes)


def rate_trend(token):
    df = _lending(markets(TREND_MIN_USD))
    df = df[_match(df.loan_symbol, token) & df.supply_apy_7d.notna() & df.supply_apy_30d.notna()]
    if df.empty:
        return cant(f"No {token} market with $1M+ supplied has both a 7-day and a 30-day rate.")
    df = df.assign(change=df.supply_apy_7d - df.supply_apy_30d)
    up, down = int((df.change > 0).sum()), int((df.change < 0).sum())
    text = _trend_text(up, down, len(df), f"{token} {plural(len(df), 'market')} with $1M+ supplied")
    w7, w30 = _wavg(df.supply_apy_7d, df.supply_usd), _wavg(df.supply_apy_30d, df.supply_usd)
    text += f" Weighted by size, the rate is {pct(w7)} over 7 days against {pct(w30)} over 30 days."
    df = df.reindex(df.change.abs().sort_values(ascending=False).index).head(10)
    t = df.iloc[0]
    text += f" The biggest move is {t.market}: {pct(t.supply_apy_30d)} → **{pct(t.supply_apy_7d)}**."
    return Answer(f"{token} rates rising or falling", text,
                  show(df, {"market": "Market", "supply_apy_30d": "30d APY %", "supply_apy_7d": "7d APY %",
                            "change": "Change (pts)", "supply_usd": "Supply"}),
                  bars(df.market, df.change, "num", "7d minus 30d APY (pts)"),
                  ["Change = 7-day APY minus 30-day APY, in percentage points. Markets under $1M supplied are left out."])


def easiest_exits(token):
    df = _lending(markets())
    df = df[_match(df.loan_symbol, token)]
    if df.empty:
        return cant(f"No {token} market with $100k+ supplied.")
    df = df.sort_values(["withdrawable_usd", "supply_usd"], ascending=[False, False]).head(10)
    t = df.iloc[0]
    text = (f"The easiest {token} market to exit is {t.market}: **{usd(t.withdrawable_usd)}** can be withdrawn now, "
            f"{pct(t.withdrawable_pct, 1)} of its {usd(t.supply_usd)} supplied. It pays {pct(t.supply_apy_7d)} over 7 days.")
    return Answer(f"Easiest {token} exits", text,
                  show(df, {k: MARKET_COLS[k] for k in ("market", "withdrawable_usd", "withdrawable_pct", "supply_usd",
                                                        "supply_apy_7d", "exit")}),
                  bars(df.market, df.withdrawable_usd, "usd", "Withdrawable now"),
                  ["Withdrawable = cash not lent out, which any lender can take right now."])


def by_collateral_type(token):
    df = _lending(markets())
    df = df[_match(df.loan_symbol, token)]
    if df.empty:
        return cant(f"No {token} market with $100k+ supplied.")
    df = df.assign(cat=df.collateral_category.fillna("other").map(lambda c: CATEGORY_NAMES.get(c, "other")))
    total = df.supply_usd.sum()
    g = pd.DataFrame([{"type": cat, "supply": d.supply_usd.sum(), "markets": len(d),
                       "apy": _wavg(d.supply_apy_7d, d.supply_usd)} for cat, d in df.groupby("cat")])
    g = g.assign(share=g.supply / total * 100).sort_values("supply", ascending=False)
    t = g.iloc[0]
    text = (f"{token} lenders have {usd(total)} in {len(df)} {plural(len(df), 'market')}. The biggest share, "
            f"**{pct(t.share, 0)}**, is against {t.type} collateral, at a weighted {pct(t.apy)} 7d APY.")
    out = show(g, {"type": "Collateral type", "supply": "Supplied", "share": "Share %", "markets": "Markets", "apy": "7d APY %"})
    return Answer(f"{token} lending by collateral", text, out, bars(g.type, g.supply, "usd", "Supplied"),
                  ["APY is weighted by supply. Only markets with $100k+ supplied; IDLE markets are left out."])


def max_borrow_power(collateral):
    df = markets()
    df = df[_match(df.collateral_symbol, collateral) & (df.withdrawable_usd >= MIN_RANK_USD)]
    if df.empty:
        return cant(f"No market takes {collateral} as collateral with $100k+ available to borrow.")
    df = df.sort_values(["lltv_pct", "withdrawable_usd"], ascending=[False, False]).head(15)
    t = df.iloc[0]
    text = (f"The highest LLTV against {collateral} with $100k+ to borrow is **{_num(t.lltv_pct)}%** in {t.market}: "
            f"{usd(t.withdrawable_usd)} available at {pct(t.borrow_apy_7d)} (7d borrow APY).")
    return Answer(f"Max borrow power for {collateral}", text,
                  show(df, {"market": "Market", "lltv_pct": "LLTV %", "withdrawable_usd": "Available",
                            "borrow_apy_7d": "7d borrow APY %", "util_status": "Status"}),
                  bars(df.market, df.lltv_pct, "pct", "LLTV"),
                  ["LLTV is the liquidation line, not a target: reach it and your position gets liquidated. "
                   "Borrow well below it.", "Available = cash in the market you could borrow right now."])


def chain_markets(chain):
    df = markets()
    df = df[df.chain == chain].sort_values("supply_usd", ascending=False)
    if df.empty:
        return cant(f"No market on {chain} with $100k+ supplied.")
    t, top = df.iloc[0], df.head(15)
    text = (f"The largest market on {chain} is {t.market} with **{usd(t.supply_usd)}** supplied. {chain} has "
            f"{len(df)} {plural(len(df), 'market')} with $100k+ supplied, {usd(df.supply_usd.sum())} in all.")
    return Answer(f"Biggest markets on {chain}", text,
                  show(top, {"market": "Market", "supply_usd": "Supply", "utilization_pct": "Util %",
                             "supply_apy_7d": "7d APY %", "exit": "Exit"}),
                  bars(top.market, top.supply_usd, "usd", "Supply"))


def running_hot():
    df = markets()
    df = df[df.util_status == "Running hot"].sort_values("supply_usd", ascending=False)
    if df.empty:
        return Answer("Markets running hot", "No market with $100k+ supplied is running hot (92-99% utilization) right now.")
    t, top = df.iloc[0], df.head(20)
    text = (f"**{len(df)}** {plural(len(df), 'market')} with $100k+ supplied {'is' if len(df) == 1 else 'are'} running hot "
            f"(utilization above 92% but under 99%). The largest is {t.market}, {usd(t.supply_usd)} supplied at "
            f"{pct(t.utilization_pct, 1)} utilization.")
    return Answer("Markets running hot", text,
                  show(top, {"market": "Market", "utilization_pct": "Util %", "supply_apy_7d": "7d APY %",
                             "supply_apy_6h": "6h APY %", "withdrawable_usd": "Withdrawable", "supply_usd": "Supply"}),
                  bars(top.market, top.utilization_pct, "pct", "Utilization"),
                  ["Above 92% the rate climbs fast to pull borrowers into repaying. Markets at 99%+ are in 'Full markets now'."])


def priciest_borrow():
    df = _lending(markets(TREND_MIN_USD))
    df = df[df.borrow_apy_7d.notna()].sort_values(["borrow_apy_7d", "supply_usd"], ascending=[False, False]).head(15)
    if df.empty:
        return Answer("Most expensive to borrow", "No market with $1M+ supplied has a 7-day borrow rate.")
    t = df.iloc[0]
    text = (f"The most expensive place to borrow is {t.market} at **{pct(t.borrow_apy_7d)}** (7-day average), "
            f"with utilization at {pct(t.utilization_pct, 1)}.")
    return Answer("Most expensive to borrow", text,
                  show(df, {"market": "Market", "borrow_apy_7d": "7d borrow APY %", "borrow_apy_6h": "6h borrow APY %",
                            "utilization_pct": "Util %", "supply_usd": "Supply"}),
                  bars(df.market, df.borrow_apy_7d, "pct", "7d borrow APY"),
                  ["Markets with $1M+ supplied only, so tiny markets with extreme rates are left out."])


def top_loan_tokens():
    df = _lending(markets())
    g = pd.DataFrame([{"token": tok, "supplied": d.supply_usd.sum(), "borrowed": d.borrow_usd.sum(), "markets": len(d),
                       "apy": _wavg(d.supply_apy_7d, d.supply_usd)} for tok, d in df.groupby(df.loan_symbol.fillna("?"))])
    g = g.assign(util=g.borrowed / g.supplied * 100).sort_values("supplied", ascending=False).head(15)
    t = g.iloc[0]
    text = (f"**{t.token}** is the most-lent token: {usd(t.supplied)} supplied across {t.markets} "
            f"{plural(t.markets, 'market')}, {pct(t.util, 0)} of it borrowed, earning a weighted {pct(t.apy)} 7d APY.")
    out = show(g, {"token": "Token", "supplied": "Supplied", "borrowed": "Borrowed", "util": "Util %", "markets": "Markets",
                   "apy": "7d APY %"})
    return Answer("Most-lent tokens", text, out, bars(g.token, g.supplied, "usd", "Supplied"),
                  ["APY is weighted by supply. Only markets with $100k+ supplied; IDLE markets are left out."])


def top_collateral():
    df = _lending(markets())
    g = pd.DataFrame([{"collateral": c, "borrowed": d.borrow_usd.sum(), "markets": len(d), "loans": d.loan_symbol.nunique()}
                      for c, d in df.groupby(df.collateral_symbol.fillna("?"))])
    total = g.borrowed.sum()
    g = g.assign(share=g.borrowed / total * 100).sort_values("borrowed", ascending=False).head(15)
    t = g.iloc[0]
    text = (f"The most-used collateral is **{t.collateral}**: {usd(t.borrowed)} is borrowed against it across {t.markets} "
            f"{plural(t.markets, 'market')}, {pct(t.share, 0)} of all borrowing in markets with $100k+ supplied.")
    out = show(g, {"collateral": "Collateral", "borrowed": "Borrowed", "share": "Share %", "markets": "Markets",
                   "loans": "Loan tokens"})
    return Answer("Most-used collateral", text, out, bars(g.collateral, g.borrowed, "usd", "Borrowed against"))


def market_vaults(chain_id, market_id):
    r = _one_market(chain_id, market_id)
    if r is None:
        return cant("That market isn't in the data.")
    a = q("""SELECT a.amount_usd, a.pct_of_vault, a.cap_usd, v.name, v.chain, v.curator_name, v.deposits_usd
             FROM vault_allocations a JOIN vaults v ON v.chain_id=a.chain_id AND v.vault_address=a.vault_address
             WHERE a.chain_id=? AND a.market_id=? AND a.amount_usd > 0 AND v.deposits_usd >= ?
             ORDER BY a.amount_usd DESC""", (int(chain_id), market_id, MIN_RANK_USD))
    if a.empty:
        return Answer(f"Vaults lending to {r.market}", f"No V2 vault with $100k+ deposits lends into {r.market} right now.")
    a = a.assign(vault=a.name + " · " + a.chain, curator=_curator(a), pct_of_vault=a.pct_of_vault.clip(upper=100),
                 pct_of_market=a.amount_usd / r.supply_usd * 100 if r.supply_usd else None)
    t, total = a.iloc[0], a.amount_usd.sum()
    text = (f"**{len(a)}** V2 {plural(len(a), 'vault')} lend into {r.market}, {usd(total)} together"
            + (f", {pct(total / r.supply_usd * 100, 0)} of its {usd(r.supply_usd)} supplied" if r.supply_usd else "")
            + f". The largest is {t.vault} (curated by {t.curator}) with {usd(t.amount_usd)}.")
    top = a.head(15)
    return Answer(f"Vaults lending to {r.market}", text,
                  show(top, {"vault": "Vault", "curator": "Curator", "amount_usd": "Amount", "pct_of_market": "% of market",
                             "pct_of_vault": "% of vault", "cap_usd": "Cap"}),
                  bars(top.vault, top.amount_usd, "usd", "Amount lent"),
                  ["Only V2 vaults with $100k+ deposits."])


# vault presets ------------------------------------------------
def vault_snapshot(chain, address):
    v = q("SELECT * FROM vaults WHERE chain=? AND vault_address=?", (chain, address))
    if v.empty:
        return cant("That vault isn't in the data.")
    v = v.iloc[0]
    cur = v.curator_name if isinstance(v.curator_name, str) and v.curator_name else "Unknown"
    loss = "has had a loss before" if pd.notna(v.had_loss) and v.had_loss > 0 else "has no recorded loss"
    text = (f"{v['name']} on {v.chain} (curated by {cur}) holds **{usd(v.deposits_usd)}**. {pct(v.withdrawable_pct, 0)} can be "
            f"withdrawn now, the performance fee is {_num(v.performance_fee_pct)}%, and it {loss}. "
            f"Its 7-day APY is **{pct(v.apy_7d)}**.")
    windows = [("1d", "apy_1d"), ("7d", "apy_7d"), ("30d", "apy_30d"), ("90d", "apy_90d"), ("Since launch", "apy_since_launch")]
    table = pd.DataFrame({"Window": [w for w, _ in windows], "APY %": [v[c] for _, c in windows]}).round(2)
    tl = "–" if v.cap_timelock_days is None or pd.isna(v.cap_timelock_days) else f"{_num(v.cap_timelock_days)} days"
    notes = ["APY is after fees, without rewards.",
             f"Created {v.created_date}. Cap timelock: {tl}. Pending curator changes: {_num(v.pending_changes, 0)}."]
    if v.management_fee_pct and v.management_fee_pct >= 0.01:
        notes.insert(0, f"Also charges a {_num(v.management_fee_pct)}% management fee.")
    return Answer(f"{v['name']} · {v.chain}", text, table, bars(table.Window, table["APY %"], "pct", "APY by window"), notes)


def vault_losses():
    df = vaults()
    df = df[df.had_loss.fillna(0) > 0].sort_values("deposits_usd", ascending=False)
    df = df.assign(curator_name=_curator(df))
    if df.empty:
        return Answer("Vaults with losses", "No V2 vault with $100k+ deposits shows a past loss.")
    t = df.iloc[0]
    text = (f"**{len(df)}** V2 {plural(len(df), 'vault')} with $100k+ deposits {'shows' if len(df) == 1 else 'show'} a past loss. "
            f"The largest is {t.vault} (curated by {t.curator_name}) with {usd(t.deposits_usd)}.")
    return Answer("Vaults with losses", text,
                  show(df, {**VAULT_COLS, "apy_since_launch": "APY since launch %"}), {},
                  ["A loss means depositors' share price fell at some point (for example bad debt passed on to them). "
                   "It doesn't say how large it was or whether it was made back."])


def pending_curator_changes():
    df = vaults()
    df = df[df.pending_changes.fillna(0) > 0].sort_values(["pending_changes", "deposits_usd"], ascending=[False, False])
    if df.empty:
        return Answer("Pending curator changes", "No V2 vault with $100k+ deposits has curator changes waiting right now.")
    t, top = df.iloc[0], df.head(20)
    tl = "" if pd.isna(t.cap_timelock_days) else f", timelock {_num(t.cap_timelock_days)} days"
    text = (f"**{len(df)}** V2 {plural(len(df), 'vault')} with $100k+ deposits {'has' if len(df) == 1 else 'have'} curator "
            f"changes waiting out a timelock. The most is {t.vault} with {_num(t.pending_changes, 0)} pending{tl}.")
    return Answer("Pending curator changes", text,
                  show(top.assign(curator_name=_curator(top)),
                       {"vault": "Vault", "curator_name": "Curator", "pending_changes": "Pending",
                        "cap_timelock_days": "Timelock days", "deposits_usd": "Deposits"}),
                  bars(top.vault, top.pending_changes, "num", "Pending changes"),
                  ["Pending changes (new markets, cap raises, fee changes...) take effect when their timelock ends, "
                   "which gives depositors time to leave.", "Timelock days is the cap-increase timelock."])


def lowest_fee_vaults(token):
    df = vaults()
    df = df[_match(df.asset_symbol, token)]
    if df.empty:
        return cant(f"No {token} V2 vault with $100k+ deposits.")
    zero, n = int((df.performance_fee_pct.fillna(-1) == 0).sum()), len(df)
    df = df.sort_values(["performance_fee_pct", "deposits_usd"], ascending=[True, False]).head(10)
    t = df.iloc[0]
    text = (f"The lowest performance fee among {token} vaults is **{_num(t.performance_fee_pct)}%** in {t.vault} "
            f"({usd(t.deposits_usd)}, {pct(t.apy_7d)} 7d APY). {zero} of the {n} {token} {plural(n, 'vault')} charge no performance fee.")
    return Answer(f"Lowest-fee {token} vaults", text,
                  show(df.assign(curator_name=_curator(df)),
                       {"vault": "Vault", "curator_name": "Curator", "performance_fee_pct": "Fee %",
                        "management_fee_pct": "Mgmt fee %", "apy_7d": "7d APY %", "deposits_usd": "Deposits"}), {},
                  ["Fee % is the performance fee, taken from interest earned. APY is already after fees."])


def vault_rate_trend(token):
    df = vaults()
    df = df[_match(df.asset_symbol, token) & (df.deposits_usd >= TREND_MIN_USD) & df.apy_7d.notna() & df.apy_30d.notna()]
    if df.empty:
        return cant(f"No {token} V2 vault with $1M+ deposits has both a 7-day and a 30-day APY.")
    df = df.assign(change=df.apy_7d - df.apy_30d)
    up, down = int((df.change > 0).sum()), int((df.change < 0).sum())
    text = _trend_text(up, down, len(df), f"{token} {plural(len(df), 'vault')} with $1M+ deposits")
    text += (f" Weighted by size, vaults pay {pct(_wavg(df.apy_7d, df.deposits_usd))} over 7 days against "
             f"{pct(_wavg(df.apy_30d, df.deposits_usd))} over 30 days.")
    df = df.reindex(df.change.abs().sort_values(ascending=False).index).head(10)
    t = df.iloc[0]
    text += f" The biggest move is {t.vault}: {pct(t.apy_30d)} → **{pct(t.apy_7d)}**."
    return Answer(f"{token} vault rates rising or falling", text,
                  show(df, {"vault": "Vault", "apy_30d": "30d APY %", "apy_7d": "7d APY %", "change": "Change (pts)",
                            "deposits_usd": "Deposits"}),
                  bars(df.vault, df.change, "num", "7d minus 30d APY (pts)"),
                  ["Change = 7-day APY minus 30-day APY, in percentage points. Vaults under $1M deposits are left out."])


def curator_rankings():
    df = vaults().assign(curator=lambda d: _curator(d))
    g = pd.DataFrame([{"curator": c, "deposits": d.deposits_usd.sum(), "vaults": len(d),
                       "apy": _wavg(d.apy_7d, d.deposits_usd), "losses": int((d.had_loss.fillna(0) > 0).sum())}
                      for c, d in df.groupby("curator")]).sort_values("deposits", ascending=False)
    top = g.head(15)
    t = top.iloc[0]
    with_loss = int((top.losses > 0).sum())
    text = (f"**{t.curator}** manages the most in V2 vaults: {usd(t.deposits)} across {t.vaults} {plural(t.vaults, 'vault')} "
            f"at a weighted {pct(t.apy)} 7d APY. {with_loss} of the top {len(top)} curators have at least one vault with a past loss.")
    return Answer("Curator rankings", text,
                  show(top, {"curator": "Curator", "deposits": "Deposits", "vaults": "Vaults", "apy": "7d APY %",
                             "losses": "Vaults with a loss"}),
                  bars(top.curator, top.deposits, "usd", "Deposits"),
                  ["Only V2 vaults with $100k+ deposits. APY is weighted by deposits, after fees."])


def curator_vaults(curator):
    df = vaults().assign(curator=lambda d: _curator(d))
    df = df[_match(df.curator, curator)].sort_values("deposits_usd", ascending=False)
    if df.empty:
        return cant(f"No V2 vault with $100k+ deposits is curated by {curator}.")
    name, t, top = df.curator.iloc[0], df.iloc[0], df.head(15)
    text = (f"{name} curates **{len(df)}** V2 {plural(len(df), 'vault')} with $100k+ deposits, {usd(df.deposits_usd.sum())} in all. "
            f"The largest is {t.vault} with {usd(t.deposits_usd)} at {pct(t.apy_7d)} 7d APY.")
    notes = ["APY is after fees, without rewards."]
    if df.had_loss.fillna(0).any():
        notes.insert(0, f"{int((df.had_loss.fillna(0) > 0).sum())} of these vaults show a past loss.")
    return Answer(f"{name} vaults", text, show(top, VAULT_COLS), bars(top.vault, top.deposits_usd, "usd", "Deposits"), notes)


def new_vaults(days=30):
    df = vaults()
    df = df[df.created_date >= (pd.Timestamp.utcnow() - pd.Timedelta(days=days)).strftime("%Y-%m-%d")]
    df = df.sort_values("deposits_usd", ascending=False).head(15)
    if df.empty:
        return Answer("New vaults this month", f"No V2 vault created in the last {days} days has reached $100k deposits.")
    t = df.iloc[0]
    text = (f"**{len(df)}** V2 {plural(len(df), 'vault')} created in the last {days} days already {'has' if len(df) == 1 else 'have'} "
            f"$100k+ deposits. The largest is {t.vault} with {usd(t.deposits_usd)}.")
    return Answer("New vaults this month", text,
                  show(df.assign(curator_name=_curator(df)),
                       {"vault": "Vault", "curator_name": "Curator", "created_date": "Created", "deposits_usd": "Deposits",
                        "apy_7d": "7d APY %"}), {})


def vaults_by_chain():
    df = vaults()
    g = pd.DataFrame([{"chain": c, "deposits": d.deposits_usd.sum(), "vaults": len(d), "apy": _wavg(d.apy_7d, d.deposits_usd)}
                      for c, d in df.groupby("chain")]).sort_values("deposits", ascending=False)
    total, t = g.deposits.sum(), g.iloc[0]
    text = (f"**{t.chain}** has the most in V2 vaults: {usd(t.deposits)} across {t.vaults} {plural(t.vaults, 'vault')}, "
            f"{pct(t.deposits / total * 100, 0)} of the {usd(total)} across {len(g)} {plural(len(g), 'chain')}.")
    return Answer("Vaults by chain", text,
                  show(g, {"chain": "Chain", "deposits": "Deposits", "vaults": "Vaults", "apy": "7d APY %"}),
                  bars(g.chain, g.deposits, "usd", "Deposits"),
                  ["Only V2 vaults with $100k+ deposits. APY is weighted by deposits, after fees."])


def idle_vaults():
    df = vaults()
    df = df.assign(idle_pct=(df.idle_usd / df.deposits_usd * 100).clip(upper=100).round(2))   # rounded so 99.99999% ties 100%
    df = df[df.idle_pct >= 1].sort_values(["idle_pct", "deposits_usd"], ascending=[False, False])
    if df.empty:
        return Answer("Vaults holding idle cash", "No V2 vault with $100k+ deposits keeps 1% or more of it idle.")
    t, top = df.iloc[0], df.head(15)
    text = (f"**{len(df)}** V2 {plural(len(df), 'vault')} with $100k+ deposits {'keeps' if len(df) == 1 else 'keep'} 1% or more "
            f"as idle cash, {usd(df.idle_usd.sum())} in all. {t.vault} keeps **{pct(t.idle_pct, 0)}** of its "
            f"{usd(t.deposits_usd)} idle.")
    return Answer("Vaults holding idle cash", text,
                  show(top, {"vault": "Vault", "idle_usd": "Idle", "idle_pct": "Idle %", "deposits_usd": "Deposits",
                             "apy_7d": "7d APY %"}),
                  bars(top.vault, top.idle_pct, "pct", "Idle share"),
                  ["Idle cash earns nothing but can be withdrawn at once. A mostly idle vault may be new or winding down."])


def hardest_vault_exits():
    df = vaults()
    df = df[(df.deposits_usd >= TREND_MIN_USD) & df.withdrawable_pct.notna()]
    if df.empty:
        return Answer("Hardest vaults to exit", "No V2 vault with $1M+ deposits.")
    under = int((df.withdrawable_pct < 10).sum())
    df = df.sort_values(["withdrawable_pct", "deposits_usd"], ascending=[True, False]).head(15)
    t = df.iloc[0]
    text = (f"The hardest V2 vault to exit is {t.vault}: only **{pct(t.withdrawable_pct, 1)}** of its {usd(t.deposits_usd)} "
            f"can be withdrawn now. {under} {plural(under, 'vault')} with $1M+ deposits {'has' if under == 1 else 'have'} "
            f"under 10% withdrawable.")
    return Answer("Hardest vaults to exit", text,
                  show(df.assign(curator_name=_curator(df)),
                       {"vault": "Vault", "curator_name": "Curator", "withdrawable_pct": "Withdrawable %",
                        "withdrawable_usd": "Withdrawable", "deposits_usd": "Deposits"}),
                  bars(df.vault, df.withdrawable_pct, "pct", "Withdrawable now"),
                  ["Withdrawable = idle cash plus what the vault could pull from its markets right now."])


def concentrated_vaults():
    a = q("""SELECT v.name, v.chain, v.curator_name, v.deposits_usd, a.pct_of_vault, a.amount_usd,
                    m.collateral_symbol, m.loan_symbol
             FROM vault_allocations a JOIN vaults v ON v.chain_id=a.chain_id AND v.vault_address=a.vault_address
             LEFT JOIN markets m ON m.chain_id=a.chain_id AND m.market_id=a.market_id
             WHERE v.deposits_usd >= ? AND a.amount_usd > 0 AND a.pct_of_vault IS NOT NULL""", (TREND_MIN_USD,))
    if a.empty:
        return Answer("Most concentrated vaults", "No V2 vault with $1M+ deposits has money in markets right now.")
    a = a.assign(vault=a.name + " · " + a.chain, top_pct=a.pct_of_vault.clip(upper=100).round(2), curator_name=_curator(a),
                 top_market=a.collateral_symbol.fillna("?") + " / " + a.loan_symbol.fillna("?"))
    df = a.sort_values("amount_usd", ascending=False).drop_duplicates("vault")   # each vault's largest market
    over_half = int((df.top_pct > 50).sum())
    df = df.sort_values(["top_pct", "deposits_usd"], ascending=[False, False]).head(15)
    t = df.iloc[0]
    text = (f"**{over_half}** of {a.vault.nunique()} V2 vaults with $1M+ deposits put more than half their money in one market. "
            f"{t.vault} has **{pct(t.top_pct, 0)}** of its {usd(t.deposits_usd)} in {t.top_market}.")
    return Answer("Most concentrated vaults", text,
                  show(df, {"vault": "Vault", "curator_name": "Curator", "top_market": "Largest market",
                            "top_pct": "% in it", "deposits_usd": "Deposits"}),
                  bars(df.vault, df.top_pct, "pct", "Share in largest market"),
                  ["A vault with most of its money in one market is only as safe as that market. Share is of the vault's "
                   "total assets, capped at 100%."])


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
    # market presets
    ("Market snapshot", "market_snapshot", ["market"]),
    ("Rates rising or falling for a token", "rate_trend", ["loan"]),
    ("Easiest exits for a token", "easiest_exits", ["loan"]),
    ("Lending by collateral type", "by_collateral_type", ["loan"]),
    ("Max borrow power for a collateral", "max_borrow_power", ["collateral"]),
    ("Biggest markets on a chain", "chain_markets", ["chain"]),
    ("Markets running hot", "running_hot", []),
    ("Most expensive to borrow", "priciest_borrow", []),
    ("Most-lent tokens", "top_loan_tokens", []),
    ("Most-used collateral", "top_collateral", []),
    ("Which vaults lend to a market?", "market_vaults", ["market"]),
    # vault presets
    ("Vault snapshot", "vault_snapshot", ["vault"]),
    ("Vaults with losses", "vault_losses", []),
    ("Pending curator changes", "pending_curator_changes", []),
    ("Lowest-fee vaults for a token", "lowest_fee_vaults", ["vault_asset"]),
    ("Vault rates rising or falling", "vault_rate_trend", ["vault_asset"]),
    ("Curator rankings", "curator_rankings", []),
    ("A curator's vaults", "curator_vaults", ["curator"]),
    ("New vaults this month", "new_vaults", []),
    ("Vaults by chain", "vaults_by_chain", []),
    ("Vaults holding idle cash", "idle_vaults", []),
    ("Hardest vaults to exit", "hardest_vault_exits", []),
    ("Most concentrated vaults", "concentrated_vaults", []),
]
# the sidebar's "Vaults" tab; every other preset is a market preset
VAULT_PRESETS = {"best_vault", "biggest_vaults", "vault_lends", "vault_snapshot", "vault_losses", "pending_curator_changes",
                 "lowest_fee_vaults", "vault_rate_trend", "curator_rankings", "curator_vaults", "new_vaults",
                 "vaults_by_chain", "idle_vaults", "hardest_vault_exits", "concentrated_vaults"}
PRESET_INPUTS = {name: needs for _, name, needs in PRESETS}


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
    args = []                       # newer presets: inputs in order, market/vault tuples unpacked
    for need in PRESET_INPUTS[name]:
        v = kw.get(need)
        args += list(v) if isinstance(v, tuple) else [v]
    return globals()[name](*args)
