"""Refresh Morpho data into morpho.db (latest) and history.db (one copy per day).

Run by GitHub Actions every hour. Each run:
  - big markets (>= $100k supplied) and all V2 vaults: refreshed every run
  - small markets and slow vault fields (long APYs, pending changes): 1/24 of them per run
  - token names and vault details: fetched once, then cached
Rows not refreshed this run keep their previous values and their updated_at time.

Morpho's public limit is 834 calls per 10 minutes per IP (over it = 7-day block).
We send 1 call per second (600 per 10 minutes) and stop at once if Morpho says slow down.

Usage:
  python fetch.py              normal hourly run
  python fetch.py --all        refresh everything (first run)
  python fetch.py --max-markets 30 --max-vaults 10   small test run
"""
import argparse
import hashlib
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone

import requests

API = "https://api.morpho.org"
DB, TMP_DB, HISTORY_DB = "morpho.db", "morpho.tmp.db", "history.db"
CALLS_PER_SECOND = float(os.environ.get("MORPHO_CALLS_PER_SECOND", "1.0"))
SMALL_USD = 100_000
HISTORY_DAYS = 90
ZERO = "0x0000000000000000000000000000000000000000"
MAX_FAILED_SHARE = 0.05

session = requests.Session()
session.headers["User-Agent"] = "morpho-ai-analyst/2.0"
stats = {"calls": 0, "failed": 0}


class Blocked(Exception):
    """Morpho told us to slow down for a long time. Stop and keep the old data."""


_last = [0.0]


def _wait():
    gap = 1.0 / CALLS_PER_SECOND
    now = time.monotonic()
    if now - _last[0] < gap:
        time.sleep(gap - (now - _last[0]))
    _last[0] = time.monotonic()


def get(path, params=None, tries=3, full=False):
    """One GET with pacing and retries. Returns the 'data' field (or the whole body with full=True), or None."""
    for attempt in range(tries):
        _wait()
        stats["calls"] += 1
        try:
            r = session.get(API + path, params=params, timeout=60)
        except requests.RequestException:
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code == 429:
            wait = int(r.headers.get("Retry-After", "30") or 30)
            if wait > 60:
                raise Blocked(f"Morpho rate limit: retry after {wait}s")
            time.sleep(wait)
            continue
        if r.status_code in (404, 206):
            return None
        if r.status_code >= 500:
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code != 200:
            stats["failed"] += 1
            return None
        body = r.json()
        return body if full else body.get("data")
    stats["failed"] += 1
    return None


def get_all(path, params):
    """Follow the cursor until the list ends."""
    out, cursor = [], None
    while True:
        p = list(params.items()) if isinstance(params, dict) else list(params)
        if cursor:
            p.append(("cursor", cursor))
        body = get(path, p, full=True)
        if body is None:
            return None       # a page failed: the list is incomplete
        if not body:
            return out
        out += body.get("data") or []
        cursor = body.get("cursor")
        if not cursor or not body.get("data"):
            return out


def in_slice(key, hour):
    """True for the 1/24 of items whose turn it is this hour."""
    return int(hashlib.md5(key.encode()).hexdigest(), 16) % 24 == hour


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def pct(x):
    return None if x is None else round(float(x) * 100, 4)


# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
  chain TEXT, chain_id INTEGER, market_id TEXT,
  loan_symbol TEXT, loan_token TEXT, loan_category TEXT, collateral_symbol TEXT, collateral_token TEXT, collateral_category TEXT,
  lltv_pct REAL, oracle TEXT, fee_pct REAL, created_date TEXT,
  supply_usd REAL, borrow_usd REAL, withdrawable_usd REAL,
  supply_tokens REAL, borrow_tokens REAL, withdrawable_tokens REAL,
  utilization_pct REAL, above_target_pct REAL,
  supply_apy_6h REAL, supply_apy_24h REAL, supply_apy_7d REAL, supply_apy_30d REAL, supply_apy_90d REAL,
  borrow_apy_6h REAL, borrow_apy_24h REAL, borrow_apy_7d REAL, borrow_apy_30d REAL, borrow_apy_90d REAL,
  is_small INTEGER, updated_at TEXT,
  PRIMARY KEY (chain_id, market_id));
CREATE TABLE IF NOT EXISTS vaults (
  chain TEXT, chain_id INTEGER, vault_address TEXT, name TEXT,
  asset_symbol TEXT, asset_token TEXT, asset_category TEXT, curator_name TEXT, curator_address TEXT, curator_verified INTEGER,
  performance_fee_pct REAL, management_fee_pct REAL, created_date TEXT,
  deposits_usd REAL, withdrawable_usd REAL, idle_usd REAL, withdrawable_pct REAL,
  apy_1d REAL, apy_7d REAL, apy_30d REAL, apy_90d REAL, apy_since_launch REAL, had_loss INTEGER,
  cap_timelock_days REAL, pending_changes INTEGER, is_small INTEGER, updated_at TEXT, slow_updated_at TEXT,
  PRIMARY KEY (chain_id, vault_address));
CREATE TABLE IF NOT EXISTS vault_allocations (
  chain TEXT, chain_id INTEGER, vault_address TEXT, market_id TEXT, amount_usd REAL, pct_of_vault REAL,
  cap_usd REAL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS tokens (
  chain TEXT, chain_id INTEGER, address TEXT, symbol TEXT, name TEXT, decimals INTEGER,
  price_usd REAL, category TEXT, updated_at TEXT, PRIMARY KEY (chain_id, address));
CREATE TABLE IF NOT EXISTS curators (name TEXT, verified INTEGER, chain_id INTEGER, address TEXT);
CREATE TABLE IF NOT EXISTS vault_meta (chain_id INTEGER, vault_address TEXT, cap_timelock_days REAL,
  PRIMARY KEY (chain_id, vault_address));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def rows(con, sql, *a):
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute(sql, a)]


def upsert(con, table, row):
    cols = ",".join(row)
    con.execute(f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def migrate(con):
    """Add columns that newer versions of this script write, so an older morpho.db keeps working."""
    have = {r[1] for r in con.execute("PRAGMA table_info(markets)")}
    if "loan_category" not in have:
        con.execute("ALTER TABLE markets ADD COLUMN loan_category TEXT")
        con.execute("""UPDATE markets SET loan_category = (SELECT category FROM tokens t
                       WHERE t.chain_id = markets.chain_id AND t.address = lower(markets.loan_token))""")


def category(tags, symbol):
    tags = [t.lower() for t in (tags or [])]
    if "stablecoin" in tags:
        return "stablecoin"
    if "eth" in tags:
        return "ETH"
    if "btc" in tags:
        return "BTC"
    return "other"


# ---------------------------------------------------------------- run

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="refresh every market and vault field")
    ap.add_argument("--max-markets", type=int, default=0)
    ap.add_argument("--max-vaults", type=int, default=0)
    args = ap.parse_args()

    started, stamp = time.time(), now_utc()
    hour = datetime.now(timezone.utc).hour
    if os.path.exists(DB):
        shutil.copy(DB, TMP_DB)
    elif os.path.exists(TMP_DB):
        os.remove(TMP_DB)
    first_run = not os.path.exists(DB)
    full = args.all or first_run

    con = sqlite3.connect(TMP_DB)
    con.executescript(SCHEMA)
    migrate(con)
    try:
        run(con, full, hour, stamp, args)
    except Blocked as e:
        con.close()
        os.remove(TMP_DB)
        print(f"STOPPED: {e}. Kept the previous data. {stats['calls']} calls made.")
        sys.exit(2)

    if not (args.max_markets or args.max_vaults):     # a test slice doesn't count as a refresh
        con.execute("INSERT OR REPLACE INTO meta VALUES ('last_refresh', ?)", (stamp,))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('last_calls', ?)", (str(stats["calls"]),))
    con.commit()
    con.close()
    os.replace(TMP_DB, DB)
    snapshot(stamp)
    print(f"Done in {time.time() - started:.0f}s, {stats['calls']} calls, {stats['failed']} failed, {stamp}")


def run(con, full, hour, stamp, args):
    # chains
    chains = {c["chain_id"]: c["name"] for c in (get("/v0/chains") or []) if "blue" in c.get("supported_protocols", [])}
    if not chains:
        raise Blocked("could not read the chain list")

    # market list: one call covers every chain (up to 1000 rows a page)
    params = [("listed", "true"), ("limit", "1000")] + [("chain_id", c) for c in chains]
    markets = get_all("/v0/blue/markets", params)
    vault_list = get_all("/v0/vaults-v2", {"limit": 1000})
    for name, got, table in (("market", markets, "markets"), ("vault", vault_list, "vaults")):
        before = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if not got or len(got) < 0.9 * before:
            raise Blocked(f"the {name} list came back incomplete ({len(got or [])} vs {before} last run)")
    test_run = bool(args.max_markets or args.max_vaults)
    if args.max_markets:
        markets = markets[: args.max_markets]
    if args.max_vaults:
        vault_list = vault_list[: args.max_vaults]

    # tokens: names once, prices every run for loan tokens and vault assets
    known = {(r["chain_id"], r["address"].lower()): r for r in rows(con, "SELECT * FROM tokens")}
    needed = set()
    for m in markets:
        needed.add((m["chain_id"], m["loan_token"].lower()))
        if m["collateral_token"] != ZERO:
            needed.add((m["chain_id"], m["collateral_token"].lower()))
    for v in vault_list:
        needed.add((v["chain_id"], v["asset_address"].lower()))
    for cid, addr in needed:
        if (cid, addr) not in known:
            t = get(f"/v0/tokens/{cid}:{addr}") or {}
            if not t.get("decimals") and t.get("decimals") != 0:
                continue      # lookup failed: try again next run rather than cache a bad row
            row = {"chain": chains.get(cid, str(cid)), "chain_id": cid, "address": addr,
                   "symbol": t.get("symbol") or addr[:8], "name": t.get("name"), "decimals": t.get("decimals"),
                   "price_usd": None, "category": category(t.get("tags"), t.get("symbol")), "updated_at": stamp}
            upsert(con, "tokens", row)
            known[(cid, addr)] = row
    priced = {(m["chain_id"], m["loan_token"].lower()) for m in markets} | {(v["chain_id"], v["asset_address"].lower()) for v in vault_list}
    for cid, addr in priced:
        p = get(f"/v0/tokens/{cid}:{addr}/price")
        if p and p.get("price") is not None:
            known[(cid, addr)]["price_usd"] = float(p["price"])
            con.execute("UPDATE tokens SET price_usd=?, updated_at=? WHERE chain_id=? AND address=?",
                        (float(p["price"]), stamp, cid, addr))
    con.commit()

    def tok(cid, addr):
        return known.get((cid, addr.lower()), {})

    def usd(raw, t):
        if raw is None or t.get("decimals") is None:
            return None, None
        amount = int(raw) / 10 ** t["decimals"]
        return (amount * t["price_usd"] if t.get("price_usd") is not None else None), amount

    # markets
    prev = {(r["chain_id"], r["market_id"]): r for r in rows(con, "SELECT chain_id, market_id, is_small FROM markets")}
    listed_ids = {(m["chain_id"], m["market_id"]) for m in markets}
    for key in (set() if test_run else set(prev) - listed_ids):  # delisted
        con.execute("DELETE FROM markets WHERE chain_id=? AND market_id=?", key)
    todo = [m for m in markets
            if full or (m["chain_id"], m["market_id"]) not in prev
            or not prev[(m["chain_id"], m["market_id"])]["is_small"]
            or in_slice(m["market_id"], hour)]
    failed = 0
    for m in todo:
        cid, mid = m["chain_id"], m["market_id"]
        sel = f"{cid}:{mid}"
        state = get(f"/v0/blue/markets/{sel}/state")
        apys = get(f"/v0/blue/markets/{sel}/apy-averages")
        if not state:
            failed += 1
            continue
        loan, coll = tok(cid, m["loan_token"]), tok(cid, m["collateral_token"])
        sup_usd, sup = usd(state["total_supply_assets"], loan)
        bor_usd, bor = usd(state["total_borrow_assets"], loan)
        wd_raw = int(state["total_supply_assets"]) - int(state["total_borrow_assets"])
        wd_usd, wd = usd(wd_raw, loan)
        util = (bor / sup * 100) if sup else None
        sa = (apys or {}).get("supply_apy_averages") or {}
        ba = (apys or {}).get("borrow_apy_averages") or {}
        idle = m["collateral_token"] == ZERO
        upsert(con, "markets", {
            "chain": chains.get(cid, str(cid)), "chain_id": cid, "market_id": mid,
            "loan_symbol": loan.get("symbol"), "loan_token": m["loan_token"], "loan_category": loan.get("category"),
            "collateral_symbol": "IDLE" if idle else coll.get("symbol"), "collateral_token": m["collateral_token"],
            "collateral_category": "idle" if idle else coll.get("category"),
            "lltv_pct": int(m["lltv_wad"]) / 1e16, "oracle": m.get("oracle_address"),
            "fee_pct": int(state.get("fee_wad") or 0) / 1e16,
            "created_date": datetime.fromtimestamp(m.get("creation_timestamp") or 0, timezone.utc).strftime("%Y-%m-%d"),
            "supply_usd": sup_usd, "borrow_usd": bor_usd, "withdrawable_usd": wd_usd,
            "supply_tokens": sup, "borrow_tokens": bor, "withdrawable_tokens": wd,
            "utilization_pct": util, "above_target_pct": (util - 90) if util is not None else None,
            "supply_apy_6h": pct(sa.get("6h")), "supply_apy_24h": pct(sa.get("24h")), "supply_apy_7d": pct(sa.get("7d")),
            "supply_apy_30d": pct(sa.get("30d")), "supply_apy_90d": pct(sa.get("90d")),
            "borrow_apy_6h": pct(ba.get("6h")), "borrow_apy_24h": pct(ba.get("24h")), "borrow_apy_7d": pct(ba.get("7d")),
            "borrow_apy_30d": pct(ba.get("30d")), "borrow_apy_90d": pct(ba.get("90d")),
            "is_small": int(sup_usd is not None and sup_usd < SMALL_USD), "updated_at": stamp})
    con.commit()
    if todo and failed / len(todo) > MAX_FAILED_SHARE:
        raise Blocked(f"{failed} of {len(todo)} markets failed")

    # curators (once a day, or when missing)
    have_curators = con.execute("SELECT COUNT(*) FROM curators").fetchone()[0]
    if full or hour == 0 or not have_curators:
        cur = get_all("/v0/curators", {"limit": 1000})
        if cur:
            con.execute("DELETE FROM curators")
            for c in cur:
                for a in c.get("addresses", []):
                    con.execute("INSERT INTO curators VALUES (?,?,?,?)",
                                (c["name"], int(bool(c.get("verified"))), a["chain_id"], a["curator_address"].lower()))
    curators = {(r["chain_id"], r["address"]): r for r in rows(con, "SELECT * FROM curators")}

    # vaults
    meta = {(r["chain_id"], r["vault_address"]): r for r in rows(con, "SELECT * FROM vault_meta")}
    prev_v = {(r["chain_id"], r["vault_address"]): r for r in rows(con, "SELECT * FROM vaults")}
    listed_v = {(v["chain_id"], v["vault_address"]) for v in vault_list}
    for key in (set() if test_run else set(prev_v) - listed_v):
        con.execute("DELETE FROM vaults WHERE chain_id=? AND vault_address=?", key)
        con.execute("DELETE FROM vault_allocations WHERE chain_id=? AND vault_address=?", key)
    for v in vault_list:
        cid, addr = v["chain_id"], v["vault_address"]
        sel = f"{cid}:{addr}"
        if (cid, addr) not in meta:
            d = get(f"/v0/vaults-v2/{sel}") or {}
            tl = {t["function_name"]: t for t in (d.get("governance") or {}).get("timelocks", [])}
            cap = tl.get("increaseAbsoluteCap", {})
            days = None if cap.get("is_abdicated") else (int(cap.get("timelock_seconds") or 0) / 86400 if cap else None)
            meta[(cid, addr)] = {"cap_timelock_days": days}
            if d:             # only cache a detail that actually came back
                upsert(con, "vault_meta", {"chain_id": cid, "vault_address": addr, "cap_timelock_days": days})
        state = get(f"/v1/vaults-v2/{sel}/state")
        if not state:
            continue
        asset = tok(cid, v["asset_address"])
        dep_usd, _ = usd(state.get("total_assets"), asset)
        wd_usd, _ = usd(state.get("withdrawable_assets"), asset)
        idle_usd, _ = usd(state.get("idle_assets"), asset)
        total = int(state.get("total_assets") or 0)
        wd_pct = int(state.get("withdrawable_assets") or 0) / total * 100 if total else None
        day = get(f"/v1/vaults-v2/{sel}/apy-averages", {"lookback": "one_day"}) or {}
        old = prev_v.get((cid, addr)) or {}
        slow = full or not old or in_slice(addr, hour)
        row_slow = {k: old.get(k) for k in ("apy_7d", "apy_30d", "apy_90d", "apy_since_launch", "had_loss", "pending_changes", "slow_updated_at")}
        if slow:
            loss = False
            for look, col in (("seven_days", "apy_7d"), ("thirty_days", "apy_30d"), ("ninety_days", "apy_90d"), ("inception", "apy_since_launch")):
                a = get(f"/v1/vaults-v2/{sel}/apy-averages", {"lookback": look}) or {}
                row_slow[col] = pct(a.get("apy"))
                # a loss = Morpho records one (APY with losses below APY without) or the share price fell (APY < 0)
                if a.get("apy") is not None and (a["apy"] < 0 or (a.get("apy_excluding_loss") is not None
                                                                  and a["apy_excluding_loss"] - a["apy"] > 1e-5)):
                    loss = True
            pend = get(f"/v0/vaults-v2/{sel}/pending-governance-actions")
            row_slow["had_loss"] = int(loss)
            row_slow["pending_changes"] = len(pend) if isinstance(pend, list) else None
            row_slow["slow_updated_at"] = stamp
        cur = curators.get((cid, (v.get("curator") or "").lower()), {})
        upsert(con, "vaults", {
            "chain": chains.get(cid, str(cid)), "chain_id": cid, "vault_address": addr, "name": v.get("name"),
            "asset_symbol": asset.get("symbol"), "asset_token": v["asset_address"], "asset_category": asset.get("category"),
            "curator_name": cur.get("name"), "curator_address": v.get("curator"), "curator_verified": cur.get("verified"),
            "performance_fee_pct": int(v.get("performance_fee_wad") or 0) / 1e16,
            "management_fee_pct": int(v.get("management_fee_wad") or 0) / 1e16,
            "created_date": datetime.fromtimestamp(v.get("creation_timestamp") or 0, timezone.utc).strftime("%Y-%m-%d"),
            "deposits_usd": dep_usd, "withdrawable_usd": wd_usd, "idle_usd": idle_usd, "withdrawable_pct": wd_pct,
            "apy_1d": pct(day.get("apy")), **row_slow,
            "cap_timelock_days": meta[(cid, addr)]["cap_timelock_days"],
            "is_small": int(dep_usd is not None and dep_usd < SMALL_USD), "updated_at": stamp})
        alloc = get(f"/v0/vaults-v2/{sel}/allocations")
        if alloc is not None:
            con.execute("DELETE FROM vault_allocations WHERE chain_id=? AND vault_address=?", (cid, addr))
            for a in alloc.get("allocations", []):
                for c in a.get("caps", []):
                    if c.get("cap_type") != "market_v1" or not c.get("market_id"):
                        continue
                    amt_usd, _ = usd(c.get("allocated_assets"), asset)
                    cap_usd, cap_amt = usd(c.get("absolute_cap"), asset)
                    upsert(con, "vault_allocations", {
                        "chain": chains.get(cid, str(cid)), "chain_id": cid, "vault_address": addr,
                        "market_id": c["market_id"], "amount_usd": amt_usd,
                        "pct_of_vault": int(c.get("allocated_assets") or 0) / total * 100 if total else None,
                        "cap_usd": cap_usd if cap_amt is not None and cap_amt < 1e15 else None, "updated_at": stamp})
        con.commit()
    vault_liquidity(con)


def vault_liquidity(con):
    """Withdrawable from a vault = idle cash + in each market it lends to, the smaller of its slice and the
    market's free cash. This is the 'Liquidity' figure in the Morpho app. (The API's withdrawable_assets only
    counts the vault's main liquidity market, so we keep whichever is larger, capped at the deposits.)"""
    con.execute("""
      UPDATE vaults SET withdrawable_usd = MAX(COALESCE(withdrawable_usd, 0), COALESCE(idle_usd, 0) + (
          SELECT SUM(MIN(a.amount_usd, COALESCE(m.withdrawable_usd, 0))) FROM vault_allocations a
          LEFT JOIN markets m ON m.chain_id = a.chain_id AND m.market_id = a.market_id
          WHERE a.chain_id = vaults.chain_id AND a.vault_address = vaults.vault_address AND a.amount_usd > 0))
      WHERE EXISTS (SELECT 1 FROM vault_allocations a WHERE a.chain_id = vaults.chain_id
                    AND a.vault_address = vaults.vault_address AND a.amount_usd > 0)""")
    con.execute("UPDATE vaults SET withdrawable_usd = MIN(withdrawable_usd, deposits_usd) WHERE deposits_usd IS NOT NULL")
    con.execute("UPDATE vaults SET withdrawable_pct = withdrawable_usd / deposits_usd * 100 WHERE deposits_usd > 0")
    con.commit()


def snapshot(stamp):
    """Once a day, copy the key columns of markets and vaults into history.db."""
    today = stamp[:10]
    h = sqlite3.connect(HISTORY_DB)
    h.execute("ATTACH DATABASE ? AS cur", (DB,))
    h.executescript("""
      CREATE TABLE IF NOT EXISTS markets_daily AS SELECT '' AS date, chain, market_id, loan_symbol, collateral_symbol,
        supply_usd, borrow_usd, withdrawable_usd, utilization_pct, supply_apy_24h, borrow_apy_24h FROM cur.markets WHERE 0;
      CREATE TABLE IF NOT EXISTS vaults_daily AS SELECT '' AS date, chain, vault_address, name, deposits_usd,
        withdrawable_usd, withdrawable_pct, apy_1d FROM cur.vaults WHERE 0;""")
    if not h.execute("SELECT 1 FROM markets_daily WHERE date=? LIMIT 1", (today,)).fetchone():
        h.execute("""INSERT INTO markets_daily SELECT ?, chain, market_id, loan_symbol, collateral_symbol, supply_usd,
                     borrow_usd, withdrawable_usd, utilization_pct, supply_apy_24h, borrow_apy_24h FROM cur.markets""", (today,))
        h.execute("""INSERT INTO vaults_daily SELECT ?, chain, vault_address, name, deposits_usd, withdrawable_usd,
                     withdrawable_pct, apy_1d FROM cur.vaults""", (today,))
        h.execute("DELETE FROM markets_daily WHERE date < date(?, ?)", (today, f"-{HISTORY_DAYS} days"))
        h.execute("DELETE FROM vaults_daily WHERE date < date(?, ?)", (today, f"-{HISTORY_DAYS} days"))
    h.commit()
    h.close()


if __name__ == "__main__":
    main()
