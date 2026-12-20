# Morpho AI Analyst

Ask plain-English questions about Morpho's **Variable Rate Markets** and **Vaults V2** across every chain Morpho runs on.

- **15 presets** (best rate, safest markets, can I withdraw, rate spikes, markets to avoid, cheapest borrow, vaults…) answer from the data with no AI and no limit.
- **Simple typed questions** ("best USDC rate on Base", "what can I borrow against cbBTC") go straight to a preset with no AI call and no limit (`router.py`).
- **Other typed questions** use one AI call each (Groq). The AI only picks a route and writes the query; every number in the answer is filled in by code from the data.
- Data refreshes every hour from the free Morpho API (no key needed).

## How it works

```
GitHub Actions (hourly, :17)  →  fetch.py  →  morpho.db + history.db  →  "data" branch
Streamlit app  ←  downloads the two files  ←  visitor asks  →  presets / one Groq call  →  answer
```

| File | What it does |
|---|---|
| `fetch.py` | Pulls markets, vaults, tokens and curators at 1 call per second (Morpho allows 834 per 10 minutes). Big markets and all vaults refresh every run; small markets and slow vault fields refresh once a day, 1/24 per run. Stops and keeps the old data if Morpho says slow down. |
| `engine.py` | The rules (utilization, exit, spike, safe checks), the 15 presets and the live lookups (top borrower, bad debt, reallocatable cash), capped at 40 calls per question. |
| `router.py` | Sends clear preset-style questions to a preset without the AI. Anything with numbers, filters or comparisons goes to the AI. |
| `ai.py` | Other typed questions: one Groq call returns a preset, a read-only SQL query, or "can't answer". Misspelled token names in a query that finds nothing are swapped for the closest real name (and the answer says so). |
| `app.py` | The Streamlit app: Ask, Markets and Vaults tabs. |

## Rules used in answers

- Rankings leave out markets and vaults under $100k.
- Best rate = highest 7-day average APY. Rewards are never included.
- Utilization: normal up to 92%, running hot above 92%, full at 99%+, stuck if full for over 48 hours.
- Exit: easy if about 10%+ of supply (9.5%+, so a market at the 90% target counts) and at least $100k can be withdrawn now, tight at 2–10%, hard below 2% or under $100k.
- Rate spike: 6-hour APY more than 2× the 7-day APY and at least 1 point higher.
- Safe: $10M+ supplied, utilization ≤92% and not stuck, easy exit, no spike, top borrower under 50%, no bad debt over $1,000 in 30 days (busy markets show a few cents of dust). Not checked: oracle drift, collateral DEX depth, rewards.

## Run it yourself

```bash
pip install -r requirements.txt
python fetch.py --all          # first run: about an hour at 1 call/second
GROQ_API_KEY=... streamlit run app.py
```

Quick test with a small slice: `python fetch.py --max-markets 30 --max-vaults 10` (a test slice deletes nothing and doesn't count as a refresh).

Offline pipeline tests (fake API, no network): `python tests/test_fetch.py`.
Router tests (need a `morpho.db` in the folder you run from): `python tests/test_router.py`.

## What happens when things break

- Morpho says slow down for more than a minute, or the market/vault list comes back short: the run stops and the previous data stays live.
- More than 5% of markets fail in one run: same, the previous data stays.
- A token or vault detail lookup fails: it isn't saved, and it's tried again next run.
- Data older than 2 hours: the header says STALE and the app starts its own refresh in the background.
- The AI is down or out of daily requests: the app tries the next model, then shows a can't-answer card. Presets keep working.
- Groq's free plan: 100 requests a day and 8,000 tokens a minute per model. One typed question uses about 2,500-2,800 tokens, so each model handles 2-3 questions a minute (about 8 a minute across the 3 models, about 300 a day). Groq's daily limit is a rolling 24 hours, not midnight.

## Deploy

1. Push this repo to GitHub (public, so Actions minutes are free).
2. Actions tab → "Refresh Morpho data" → Run workflow with **all** ticked. This creates the `data` branch.
3. On Streamlit Community Cloud, deploy `app.py` from `main`. In **Secrets** add `GROQ_API_KEY`, and in **Advanced settings → Environment** (or Secrets) add
   `DATA_URL = "https://raw.githubusercontent.com/<you>/<repo>/data"`.
4. GitHub turns off scheduled workflows after 60 days with no commits on `main`. Push any small change (or re-enable it in the Actions tab) if that happens.

Keys never go in the repo. Visitors don't need any key.

Built by [@Ishita_30](https://x.com/Ishita_30). Data: Morpho API. Not financial advice.
