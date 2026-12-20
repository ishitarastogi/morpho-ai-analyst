"""Offline tests for fetch.py with a fake Morpho API."""
import os, sys, json, sqlite3, shutil, importlib
os.environ["MORPHO_CALLS_PER_SECOND"] = "100000"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fetch

import tempfile
WORK = os.path.join(tempfile.gettempdir(), "morpho-fetch-test")
USDC = "0x" + "a" * 40
WETH = "0x" + "b" * 40
ZERO = fetch.ZERO

class R:
    def __init__(self, code, body=None, headers=None):
        self.status_code, self._b, self.headers = code, body, headers or {}
    def json(self): return self._b

def mk_markets(n):
    out = []
    for i in range(n):
        out.append({"chain_id": 1, "market_id": f"0x{i:064x}", "loan_token": USDC,
                    "collateral_token": ZERO if i == 0 else WETH, "lltv_wad": "860000000000000000",
                    "oracle_address": "0xo", "creation_timestamp": 1790000000 + i})
    return out

class Fake:
    def __init__(self, n=20):
        self.markets = mk_markets(n)
        self.vaults = [{"chain_id": 1, "vault_address": "0x" + "c" * 40, "name": "Test USDC", "asset_address": USDC,
                        "curator": "0x" + "d" * 40, "performance_fee_wad": "100000000000000000", "management_fee_wad": None,
                        "creation_timestamp": 1790000000}]
        self.fail = {}       # path substring -> response
        self.calls = []
        self.supply = {}     # market index -> supply in USDC units
    def get(self, url, params=None, timeout=None):
        path = url.replace(fetch.API, "")
        self.calls.append(path)
        for k, resp in self.fail.items():
            if k in path:
                return resp() if callable(resp) else resp
        if path == "/v0/chains":
            return R(200, {"data": [{"chain_id": 1, "name": "Ethereum", "supported_protocols": ["blue", "vaults-v2"]}]})
        if path == "/v0/blue/markets":
            return R(200, {"data": self.markets, "cursor": None})
        if path == "/v0/vaults-v2":
            return R(200, {"data": self.vaults, "cursor": None})
        if path == "/v0/curators":
            return R(200, {"data": [{"name": "Tester", "verified": True, "addresses": [{"chain_id": 1, "curator_address": "0x" + "d" * 40}]}]})
        if path.startswith("/v0/tokens/") and path.endswith("/price"):
            return R(200, {"data": {"price": 1.0 if USDC in path else 3000.0}})
        if path.startswith("/v0/tokens/"):
            a = path.split(":")[1]
            return R(200, {"data": {"symbol": "USDC" if a == USDC else "WETH", "name": "x", "decimals": 6 if a == USDC else 18,
                                    "tags": ["stablecoin"] if a == USDC else ["eth"]}})
        if "/state" in path and "/blue/markets/" in path:
            i = int(path.split(":")[1].split("/")[0], 16)
            sup = self.supply.get(i, 1_000_000 if i % 2 else 50_000)   # odd: $1M big, even: $50k small
            return R(200, {"data": {"total_supply_assets": str(sup * 10**6), "total_borrow_assets": str(int(sup * 0.9) * 10**6), "fee_wad": "0"}})
        if "/apy-averages" in path and "/blue/markets/" in path:
            return R(200, {"data": {"supply_apy_averages": {"6h": 0.05, "24h": 0.05, "7d": 0.04, "30d": 0.04, "90d": 0.04},
                                    "borrow_apy_averages": {"6h": 0.06, "24h": 0.06, "7d": 0.05, "30d": 0.05, "90d": 0.05}}})
        if path.startswith("/v0/vaults-v2/") and path.count("/") == 3:
            return R(200, {"data": {"governance": {"timelocks": [{"function_name": "increaseAbsoluteCap", "timelock_seconds": 259200, "is_abdicated": False}]}}})
        if path.startswith("/v1/vaults-v2/") and path.endswith("/state"):
            return R(200, {"data": {"total_assets": str(2_000_000 * 10**6), "withdrawable_assets": str(100_000 * 10**6), "idle_assets": "0"}})
        if "/apy-averages" in path:
            return R(200, {"data": {"apy": 0.045, "apy_excluding_loss": 0.045}})
        if path.endswith("/pending-governance-actions"):
            return R(200, {"data": []})
        if path.endswith("/allocations"):
            return R(200, {"data": {"allocations": [{"caps": [{"cap_type": "market_v1", "market_id": f"0x{1:064x}",
                     "allocated_assets": str(2_000_000 * 10**6), "absolute_cap": str(10**30), "relative_cap_wad": "1"}]}]}})
        return R(404, {})

def run(fake, *argv):
    fetch.session.get = fake.get
    fetch.time.sleep = lambda s: None
    fetch.stats.update(calls=0, failed=0)
    sys.argv = ["fetch.py", *argv]
    try:
        fetch.main(); return 0
    except SystemExit as e:
        return e.code

def db(sql):
    return sqlite3.connect(os.path.join(WORK, "morpho.db")).execute(sql).fetchall()

results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))

shutil.rmtree(WORK, ignore_errors=True); os.makedirs(WORK); os.chdir(WORK)

# 1 first run
f = Fake(); code = run(f)
check("first run exits 0", code == 0, code)
check("first run stores 20 markets and 1 vault", db("select count(*) from markets")[0][0] == 20 and db("select count(*) from vaults")[0][0] == 1)
check("idle market labelled IDLE", db("select collateral_symbol from markets where market_id like '%0000'")[0][0] == "IDLE")
check("usd and utilization computed", db(f"select round(supply_usd), round(utilization_pct,1), round(withdrawable_usd) from markets where market_id='0x{1:064x}'")[0] == (1000000.0, 90.0, 100000.0))
check("small market flagged", db(f"select is_small from markets where market_id='0x{2:064x}'")[0][0] == 1)
check("vault liquidity = min(slice, market cash), capped", db("select round(withdrawable_usd) from vaults")[0][0] == 100000.0, db("select withdrawable_usd from vaults"))
check("history written once", sqlite3.connect("history.db").execute("select count(*) from markets_daily").fetchone()[0] == 20)
check("no temp file left", not os.path.exists("morpho.tmp.db"))

# 2 hourly run: only big markets refresh
before = dict(db("select market_id, updated_at from markets"))
fetch.in_slice = lambda k, h: False
import time as _t; real_now = fetch.now_utc; fetch.now_utc = lambda: "2099-01-01 00:00 UTC"
f.calls.clear(); code = run(f)
after = dict(db("select market_id, updated_at from markets"))
big_upd = sum(1 for k in after if after[k] == "2099-01-01 00:00 UTC")
check("hourly run: big refreshed, small carried over", code == 0 and big_upd == 10 and all(after[k] == before[k] for k in after if int(k, 16) % 2 == 0 and int(k,16)!=0), f"{big_upd} refreshed")
check("hourly run: no token re-lookups", not any(c.startswith("/v0/tokens/") and not c.endswith("/price") for c in f.calls))
check("history not duplicated same day", sqlite3.connect("history.db").execute("select count(*) from markets_daily").fetchone()[0] == 20)
fetch.now_utc = real_now

# 3 vault list fails -> keep old data
snap = db("select count(*) from vaults")
f.fail = {"/v0/vaults-v2": R(500, {})} ; f.fail = {"/v0/vaults-v2": lambda: R(500, {})}
f.vaults_backup = f.vaults
def only_list(): return R(500, {})
f2 = Fake(); f2.fail = {}
orig = f.get
def g(url, params=None, timeout=None):
    if url.endswith("/v0/vaults-v2"): return R(500, {})
    return orig(url, params, timeout)
f.fail = {}
fetch.session.get = g
fetch.stats.update(calls=0, failed=0); sys.argv = ["fetch.py"]
try: fetch.main(); code = 0
except SystemExit as e: code = e.code
check("vault list down: run stops (exit 2), vaults kept", code == 2 and db("select count(*) from vaults") == snap, code)
check("vault list down: no temp file left", not os.path.exists("morpho.tmp.db"))

# 4 long 429 -> stop, data unchanged
mtime = os.path.getmtime("morpho.db")
f.fail = {"/state": R(429, {}, {"Retry-After": "600"})}
code = run(f)
check("long 429: exit 2, DB untouched", code == 2 and os.path.getmtime("morpho.db") == mtime, code)
f.fail = {}

# 5 short 429 then success
n = {"c": 0}
def flaky():
    n["c"] += 1
    return R(429, {}, {"Retry-After": "1"}) if n["c"] == 1 else None
orig2 = f.get
def g2(url, params=None, timeout=None):
    if "/v0/chains" in url and n["c"] == 0:
        n["c"] += 1; return R(429, {}, {"Retry-After": "1"})
    return orig2(url, params, timeout)
fetch.session.get = g2; fetch.stats.update(calls=0, failed=0); sys.argv = ["fetch.py"]
try: fetch.main(); code = 0
except SystemExit as e: code = e.code
check("short 429: retried and finished", code == 0, code)

# 6 test run with --max-markets keeps the rest
code = run(f, "--max-markets", "3", "--max-vaults", "1")
check("--max-markets test run deletes nothing", code == 0 and db("select count(*) from markets")[0][0] == 20)

# 7 market list incomplete -> stop
f.markets = mk_markets(10)
code = run(f)
check("market list half missing: run stops, data kept", code == 2 and db("select count(*) from markets")[0][0] == 20, code)

# 8 one market delisted out of 20 -> removed
f.markets = mk_markets(20)[:19]
code = run(f)
check("one delisted market removed", code == 0 and db("select count(*) from markets")[0][0] == 19, code)
f.markets = mk_markets(20)

# 9 token lookup fails on first sight -> not cached, retried
shutil.rmtree(WORK); os.makedirs(WORK); os.chdir(WORK)
f = Fake()
f.fail = {f"/v0/tokens/1:{WETH}": R(500, {})}
def g3(url, params=None, timeout=None):
    if url.endswith(f"/v0/tokens/1:{WETH}"): return R(500, {})
    return Fake.get(f, url, params, timeout)
f.fail = {}
fetch.session.get = g3; fetch.stats.update(calls=0, failed=0); sys.argv = ["fetch.py"]
try: fetch.main(); code = 0
except SystemExit as e: code = e.code
cached = db(f"select count(*) from tokens where address='{WETH}'")[0][0]
check("failed token lookup not cached", code == 0 and cached == 0, (code, cached))
code = run(f)
check("token found on the next run", db(f"select symbol from tokens where address='{WETH}'") == [("WETH",)])

# 10 5% of market states failing -> stop
f.fail = {}
bad = {"n": 0}
def g4(url, params=None, timeout=None):
    if "/blue/markets/" in url and url.endswith("/state"):
        bad["n"] += 1
        if bad["n"] <= 9: return R(500, {})
    return Fake.get(f, url, params, timeout)
fetch.session.get = g4; fetch.stats.update(calls=0, failed=0); sys.argv = ["fetch.py", "--all"]
try: fetch.main(); code = 0
except SystemExit as e: code = e.code
check("over 5% of markets failing: run stops", code == 2, code)

print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
