"""Typed questions: one Groq call picks a route (preset, SQL or can't answer).
The model never writes the numbers in the answer: code fills them in from the query result."""
import difflib
import json
import re
import sqlite3
import time

import pandas as pd
import requests

import engine as E

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODELS = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]  # tried in order
# REPLACE is only blocked as a statement; replace(x, a, b) the text function is fine. The connection is read-only anyway.
FORBIDDEN = re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|PRAGMA|ATTACH|DETACH|VACUUM|EXEC)\b|\bREPLACE\b(?!\s*\()", re.I)
MAX_ROWS, MAX_SECONDS = 200, 3

SCHEMA = """
markets — one row per listed Morpho market (Variable Rate Markets) on every chain.
  chain, chain_id, market_id, loan_symbol (token lent and borrowed), loan_category ('stablecoin','ETH','BTC','other'),
  collateral_symbol ('IDLE' = no collateral),
  collateral_category ('stablecoin','ETH','BTC','other','idle'), lltv_pct (86 = 86%), fee_pct, created_date (YYYY-MM-DD),
  supply_usd, borrow_usd, withdrawable_usd (= supply - borrow, cash lenders can take out now),
  supply_tokens, borrow_tokens, withdrawable_tokens, utilization_pct, above_target_pct (utilization - 90),
  supply_apy_6h/_24h/_7d/_30d/_90d and borrow_apy_6h/_24h/_7d/_30d/_90d (percent, 4.7 = 4.7%, no rewards),
  is_small (1 if under $100k supplied), updated_at
vaults — one row per Morpho Vault V2.
  chain, vault_address, name, asset_symbol, asset_category, curator_name, curator_verified, performance_fee_pct,
  management_fee_pct, created_date, deposits_usd, withdrawable_usd, idle_usd, withdrawable_pct,
  apy_1d, apy_7d, apy_30d, apy_90d, apy_since_launch (percent, after fees, can be negative), had_loss (1 = depositors lost value at some point),
  cap_timelock_days (days before a cap increase takes effect), pending_changes (queued governance changes), updated_at
vault_allocations — where each vault's money sits. chain, chain_id, vault_address, market_id, amount_usd, pct_of_vault, cap_usd.
  Join to markets on chain_id AND market_id, to vaults on chain AND vault_address.
curators — name, verified, chain_id, address.
hist.markets_daily — one row per market per day (last 90 days): date, chain, market_id, loan_symbol, collateral_symbol,
  supply_usd, borrow_usd, withdrawable_usd, utilization_pct, supply_apy_24h, borrow_apy_24h.
hist.vaults_daily — date, chain, vault_address, name, deposits_usd, withdrawable_usd, withdrawable_pct, apy_1d.
"""

PRESET_HELP = "\n".join(f"- {name}: {label} (args: {', '.join(args) or 'none'})" for label, name, args in E.PRESETS)

RULES = """
- Rankings (best, biggest, cheapest, highest): only supply_usd >= 100000 (vaults: deposits_usd >= 100000). Ties: bigger first.
- "Best rate" = highest supply_apy_7d. "Cheapest borrow" = lowest borrow_apy_7d with withdrawable_usd > 0.
- Exclude collateral_symbol = 'IDLE' when ranking lending rates. "Biggest" needs supply_usd not null.
- Utilization: normal <= 92, running hot > 92, full >= 99. Exit: easy if withdrawable >= 9.5% of supply and >= $100k,
  tight 2-9.5%, hard < 2% or < $100k. Spike: supply_apy_6h > 2 * supply_apy_7d AND supply_apy_6h - supply_apy_7d >= 1. Rewards are never included.
- Match symbols with UPPER(col) = UPPER('X'). Chains are names like 'Ethereum', 'Base', 'Arbitrum'.
- Groups: "BTC / ETH / stablecoin collateral" means collateral_category ('BTC','ETH','stablecoin'), not a symbol.
  "Stablecoin lending" means loan_category = 'stablecoin'. "On average" means weighted by supply_usd
  (SUM(x*supply_usd)/SUM(supply_usd)), and only markets with supply_usd >= 100000.
- Use token symbols exactly as in the known lists below (cbBTC, not CBTC). Vault names: match with LIKE '%words%';
  the same name can exist on several chains, so return every match, biggest deposits first, never LIMIT 1.
- "Is <vault or market> safe/risky?" is NOT a can't: query its facts (vaults: withdrawable_pct, had_loss, apy_7d,
  cap_timelock_days, pending_changes, curator_name, curator_verified; markets: utilization_pct, withdrawable_usd, supply_usd).
- Return at most 20 rows unless asked. Column aliases: dollar amounts end in _usd (total_supply_usd), percentages end
  in _pct or contain apy (share_pct, avg_apy), counts plain (markets). Build a market label as
  collateral_symbol || ' / ' || loan_symbol || ' · ' || chain AS market.
"""

SYSTEM = f"""You answer questions about Morpho lending data (Variable Rate Markets and Vaults V2 only).
Pick ONE route and reply with ONLY a JSON object, no markdown.

1. If a preset answers EXACTLY what was asked, use it (presets do live checks the database can't). If the question
names a chain, token or filter the preset doesn't take (e.g. "lending on Arbitrum" vs by_chain, which compares all
chains), write SQL instead.
{{"route": "preset", "preset": "<name>", "args": {{"loan": "USDC", "chain": "Base", "collateral": "WETH", "vault_asset": "USDC"}}}}
Presets:
{PRESET_HELP}
"safe/safest/risky" questions about lending a token → safest. "can I withdraw / exit" for one market → can_withdraw is not
available by text, so use SQL on that market. Vault-by-name questions → SQL.

2. Otherwise write one read-only SQLite query:
{{"route": "sql", "sql": "<SELECT ...>", "headline": "<one sentence with {{column}} placeholders from the FIRST row>",
  "chart": {{"label": "<column>", "value": "<numeric column>", "fmt": "usd|pct|num"}} or {{}}}}
The headline must not contain any number you made up: only placeholders like {{supply_apy_7d}}.
Placeholders are filled with their unit already ($1.2M, 4.5%), so never write $ or % next to a placeholder.

3. If the data can't answer it (wallet positions, fixed-rate markets, Vaults V1, prices of tokens, rewards, oracle risk,
predictions, anything off topic), or it is unclear:
{{"route": "cant", "reason": "<one short sentence, plain words>"}}

Rules:{RULES}
Tables:{SCHEMA}
{{known}}"""


class AIError(Exception):
    pass


def ask_groq(question, api_key, models=MODELS):
    """Try each model in turn. Groq's free plan allows about 8,000 tokens a minute per model and one question
    uses about 2,500-2,800 (gpt-oss also spends ~450 tokens thinking), so in a rush every model can be busy for a few seconds: then wait once and go round again."""
    prompt = system_prompt()
    for round_ in range(2):
        waits = []
        for model in models:
            try:
                r = requests.post(GROQ_URL, timeout=40, headers={"Authorization": f"Bearer {api_key}"},
                                  json={"model": model, "temperature": 0, "max_tokens": 1500,
                                        "messages": [{"role": "system", "content": prompt},
                                                     {"role": "user", "content": question}]})
            except requests.RequestException:
                continue
            if r.status_code == 429:
                waits.append(_retry_after(r))
                continue
            if r.status_code in (503, 404, 400, 413):
                continue
            r.raise_for_status()
            plan = parse(r.json()["choices"][0]["message"]["content"])
            plan["_model"] = model
            return plan
        short = [w for w in waits if w is not None and w <= 12]
        if round_ == 0 and waits and len(short) == len(waits):
            time.sleep(min(short) + 0.5)       # every model was only briefly busy: wait, then one more round
            continue
        break
    raise AIError("The AI is busy right now (free-plan limits). Try again in a minute, or use a preset.")


def _retry_after(r):
    raw = r.headers.get("retry-after") or r.headers.get("x-ratelimit-reset-tokens") or ""
    m = re.match(r"^\s*([\d.]+)\s*(ms|s)?", raw)
    if not m:
        return None
    v = float(m.group(1))
    return v / 1000 if m.group(2) == "ms" else v


def system_prompt():
    """The fixed instructions plus the token, collateral and chain names in today's data, biggest first."""
    try:
        o = E.options()
        known = (f"Known chains: {', '.join(o['chain'])}\nKnown loan tokens: {', '.join(map(str, o['loan'][:40]))}\n"
                 f"Known collateral: {', '.join(map(str, o['collateral'][:80]))}\n"
                 f"Known vault assets: {', '.join(map(str, o['vault_asset'][:30]))}")
    except Exception:
        known = ""
    return SYSTEM.replace("{known}", known)


def parse(raw):
    raw = re.sub(r"```(?:json)?", "", raw)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise AIError("The AI reply wasn't readable.")
    try:
        return json.loads(m.group(0))
    except ValueError:
        raise AIError("The AI reply wasn't readable.")


def validate_sql(sql):
    s = sql.strip().rstrip(";").strip()
    if not re.match(r"^(SELECT|WITH)\b", s, re.I) or ";" in s or FORBIDDEN.search(s):
        raise AIError("Only single read-only SELECT queries are allowed.")
    return s


def run_sql(sql):
    con = E.connect()
    start = time.time()
    con.set_progress_handler(lambda: int(time.time() - start > MAX_SECONDS), 10_000)
    try:
        return pd.read_sql_query(f"SELECT * FROM ({sql}) LIMIT {MAX_ROWS}", con)
    except (sqlite3.OperationalError, pd.errors.DatabaseError) as e:
        if "interrupted" in str(e):
            raise AIError("That question is too heavy to run.")
        raise AIError("I couldn't build a working query for that. Try rewording it, or use a preset.")
    finally:
        con.close()


def fmt_value(col, v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "–"
    c = col.lower()
    if c.endswith("id") or c in ("year", "block"):
        return str(v)
    if c.startswith(("had_", "is_")) or c.endswith("verified"):
        return "Yes" if v else "No"
    if isinstance(v, (int, float)):
        if any(k in c for k in ("day", "time", "hour", "count")):
            return f"{v:,.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else f"{v:,}"
        if any(k in c for k in ("apy", "pct", "util", "%", "rate", "share", "lltv")):
            return f"{v:.2f}%"
        money = ("usd", "supply", "supplied", "borrow", "deposit", "withdrawable", "tvl", "amount", "liquidity", "cash", "cap")
        if any(k in c for k in money) and "token" not in c and "count" not in c and not c.startswith(("n_", "num")):
            return E.usd(v)
        return f"{v:,.2f}" if isinstance(v, float) else f"{v:,}"
    return str(v)


def fill(headline, df):
    if df.empty or not headline:
        return None
    row = df.iloc[0]
    cols = {c.lower(): c for c in df.columns}
    out, ok = headline, True
    out = re.sub(r"\$\s*(\{[^{}]+\})", r"\1", out)          # "$" + placeholder: the value already has $
    out = re.sub(r"(\{[^{}]+\})\s*%", r"\1", out)           # placeholder + "%": the value already has %
    for ph in re.findall(r"\{([^{}]+)\}", out):
        c = cols.get(ph.strip().lower())
        if c is None:
            ok = False
            break
        out = out.replace("{" + ph + "}", f"**{fmt_value(c, row[c])}**")
    rest = re.sub(r"\*\*[^*]+\*\*", "", out)
    if not ok or re.search(r"\d\s*%|\$\s*\d|\d+\.\d+|\d{3,}|\d+\s*[kKmMbB]\b", rest):
        return None   # placeholder missing, or an amount/rate that didn't come from the data
    return out


def known_names():
    """Every token symbol and chain in the data, with how much money sits behind it (to break ties)."""
    con = E.connect()
    try:
        size = {}
        for sym, usd in con.execute("""SELECT loan_symbol, SUM(supply_usd) FROM markets GROUP BY 1
                                       UNION ALL SELECT collateral_symbol, SUM(borrow_usd) FROM markets GROUP BY 1
                                       UNION ALL SELECT chain, SUM(supply_usd) FROM markets GROUP BY 1"""):
            if sym:
                size[sym] = size.get(sym, 0) + (usd or 0)
        for (sym,) in con.execute("SELECT DISTINCT symbol FROM tokens"):
            size.setdefault(sym, 0)
    finally:
        con.close()
    return size


def repair_names(sql):
    """Swap quoted names that aren't in the data for the closest real one ('CBTC' -> 'CBBTC'). When two are
    equally close (cbBTC, cbLTC), take the one with more money behind it. Returns (new SQL, swaps) or (None, [])."""
    size = known_names()
    upper = {n.upper(): n for n in size}
    changed, swaps = sql, []
    for lit in set(re.findall(r"'([^'%]{2,40})'", sql)):
        if lit.upper() in upper:
            real = upper[lit.upper()]
            if lit != real and not lit.isupper():          # right name, wrong case: 'wstEth' -> 'wstETH'
                changed = changed.replace(f"'{lit}'", f"'{real}'")
            continue
        scored = [(difflib.SequenceMatcher(None, lit.upper(), u).ratio(), u) for u in upper]
        best = max((r for r, _ in scored), default=0)
        if best < 0.75:
            continue
        near = [u for r, u in scored if r >= best - 0.05]
        real = upper[max(near, key=lambda u: size[upper[u]])]
        changed = changed.replace(f"'{lit}'", f"'{real.upper() if lit.isupper() else real}'")
        swaps.append((lit, real))
    return (changed, swaps) if changed != sql else (None, [])


def normalize_case(sql):
    """UPPER(col) = 'cbBTC' never matches. Make the quoted side go through the same UPPER()/LOWER()."""
    def fix(m):
        fn, whole, rhs = m.group(1).upper(), m.group(0), m.group(4)
        lhs = whole[: len(whole) - len(rhs)]
        return lhs + re.sub(r"'([^']*)'", lambda q: f"{fn}('{q.group(1)}')", rhs)
    return re.sub(r"\b(UPPER|LOWER)\(([^()]*)\)\s*(=|LIKE|IN)\s*(\([^()]*\)|'[^']*')", fix, sql, flags=re.I)


def nice(col):
    return re.sub(r"_(usd|pct)$", "", col).replace("_", " ")


def code_headline(df):
    """A plain headline written from the first row, for answers from the backup models."""
    row = df.iloc[0]
    texts = [c for c in df.columns if isinstance(row[c], str) and not c.lower().endswith(("address", "id"))]
    nums = [c for c in df.columns if c not in texts and not c.lower().endswith(("id", "address"))
            and isinstance(row[c], (int, float)) and not pd.isna(row[c])]
    label = " · ".join(str(row[c]) for c in texts[:2])
    parts = ", ".join(f"{nice(c)} **{fmt_value(c, row[c])}**" for c in nums[:3])
    lead = "Top result" if len(df) > 1 else "Result"
    body = f"**{label}** — {parts}" if label and parts else (f"**{label}**" if label else parts)
    return f"{lead}: {body}" + (f" ({len(df)} rows in the table)" if len(df) > 1 else "")


def table_for_display(df):
    out = df.copy()
    for c in out.columns:
        if out[c].dtype.kind in "fi":
            out[c] = [fmt_value(c, v) for v in out[c]]
    return out


def canonical(args):
    """Match the AI's token/chain names to the exact names in the data (USDC, not usdc)."""
    opts = E.options()
    lists = {"loan": opts["loan"], "collateral": opts["collateral"], "chain": opts["chain"], "vault_asset": opts["vault_asset"]}
    out = {}
    for k, v in args.items():
        names = {str(n).upper(): n for n in lists.get(k, [])}
        if k in lists and str(v).upper() not in names:
            continue          # unknown name: the preset will ask for it
        out[k] = names.get(str(v).upper(), v)
    return out


def answer(question, api_key):
    plan = ask_groq(question, api_key)
    route = plan.get("route")
    if route == "cant":
        return E.cant(plan.get("reason") or "The data can't answer that.")
    if route == "preset":
        args = canonical({k: v for k, v in (plan.get("args") or {}).items() if v})
        name = plan.get("preset")
        needs = {n: a for _, n, a in E.PRESETS}.get(name)
        if needs is None or any(a not in args for a in needs) or any(a in ("market", "vault") for a in needs):
            return E.cant("I couldn't tell which token or market you mean. Try a preset below.")
        try:
            ans = E.run_preset(name, **args)
        except E.Budget as e:
            return E.cant(str(e))
        ans.source = "ai"
        return ans
    sql = normalize_case(validate_sql(plan.get("sql") or ""))
    df, swaps = run_sql(sql), []
    if df.empty:
        fixed, swaps = repair_names(sql)       # a misspelled token or chain? try the closest real name once
        if fixed:
            sql, df = fixed, run_sql(fixed)
    if df.empty:
        return E.Answer("No results", "Nothing in the data matches that question. Check the token or chain name, "
                        "or try a preset.", source="ai", notes=[f"SQL: {sql}"])
    if not re.search(r"\border\s+by\b", sql, re.I):   # no order asked: biggest first
        size_col = next((c for c in ("deposits_usd", "supply_usd", "amount_usd", "borrow_usd") if c in df.columns), None)
        if size_col and len(df) > 1:
            df = df.sort_values(size_col, ascending=False).reset_index(drop=True)
    backup = plan.get("_model") not in (None, MODELS[0])
    text = (None if backup else fill(plan.get("headline", ""), df)) or code_headline(df)
    notes = [f"Read '{a}' as {b}, the closest name in the data." for a, b in swaps]
    chart = {}
    ch = plan.get("chart") or {}
    if ch.get("label") in df.columns and ch.get("value") in df.columns and len(df) > 1 and df[ch["value"]].dtype.kind in "fi":
        d = df.head(15)
        chart = E.bars(d[ch["label"]], d[ch["value"]], ch.get("fmt", "num"), ch["value"])
    return E.Answer("Answer", text, table_for_display(df), chart, notes + [f"SQL: {sql}"], source="ai")
