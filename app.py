"""Morpho AI Analyst — ask plain-English questions about Morpho's Variable Rate Markets and Vaults V2."""
import html
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

import ai
import engine as E
import router

st.set_page_config(page_title="Morpho AI Analyst", page_icon="▮", layout="centered")

# ---------------------------------------------------------------- settings
TYPED_PER_SESSION = 5
TYPED_PER_DAY = 280                 # 3 Groq models x 100 requests/day, with some room
STALE_MINUTES = 120                 # older than this: refresh in the background
def secret(name):
    try:
        return st.secrets.get(name, "") or os.environ.get(name, "")
    except Exception:
        return os.environ.get(name, "")


DATA_URL = secret("DATA_URL")   # raw URL of the repo's data branch, e.g. https://raw.githubusercontent.com/<you>/<repo>/data

ACC, ACCT, TXT, MUT, LINE, PANEL, TRACK = "#FF7A2F", "#C2410C", "#0B0D10", "#5E6672", "#E6E7EA", "#F7F7F8", "#EEF0F2"

st.markdown(f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;700&display=swap');
html, body, [class*="css"], .stMarkdown, p, li, label {{ font-family: 'Inter', sans-serif; color: {TXT}; }}
.block-container {{ padding-top: 1.6rem; max-width: 760px; }}
.mono {{ font-family: 'JetBrains Mono', monospace; }}
.hdr {{ display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid {LINE}; padding-bottom:10px; }}
.hdr h1 {{ font-size:20px; font-weight:700; margin:0; padding:0; letter-spacing:-0.2px; }}
.live {{ font-family:'JetBrains Mono',monospace; font-size:12px; color:{MUT}; }}
.live b {{ color:#16A34A; }}
.chips {{ display:flex; gap:8px; margin:10px 0 4px; flex-wrap:wrap; }}
.chip {{ font-family:'JetBrains Mono',monospace; font-size:11.5px; border:1px solid {LINE}; background:{PANEL};
        padding:3px 8px; border-radius:4px; color:{TXT}; }}
.card {{ border:1px solid {LINE}; border-radius:8px; padding:16px 18px; margin-top:12px; background:#fff; }}
.card .t {{ font-family:'JetBrains Mono',monospace; font-size:12px; color:{ACCT}; text-transform:uppercase; letter-spacing:.6px; }}
.card .a {{ font-size:16px; line-height:1.55; margin-top:6px; }}
.note {{ font-size:12.5px; color:{MUT}; margin-top:4px; }}
.stButton button, .stFormSubmitButton button {{ background:{TXT} !important; border:0 !important; border-radius:6px; }}
.stButton button p, .stFormSubmitButton button p {{ color:#fff !important; font-family:'JetBrains Mono',monospace; font-weight:700; }}
.stButton button:hover, .stFormSubmitButton button:hover {{ background:#2a2e35 !important; }}
div[data-testid="stDataFrame"] * {{ font-family:'JetBrains Mono',monospace !important; font-size:12.5px; }}
.stTabs [data-baseweb="tab"] {{ font-family:'JetBrains Mono',monospace; font-size:13px; }}
.stTabs [aria-selected="true"] {{ color:{ACCT}; }}
</style>""", unsafe_allow_html=True)


# ---------------------------------------------------------------- data
def download_data():
    if not DATA_URL:
        return
    for name in (E.DB, E.HISTORY_DB):
        try:
            r = requests.get(f"{DATA_URL.rstrip('/')}/{name}", timeout=60)
            if r.status_code == 200 and r.content[:15] == b"SQLite format 3":
                with open(name + ".dl", "wb") as f:
                    f.write(r.content)
                os.replace(name + ".dl", name)
        except requests.RequestException:
            pass


@st.cache_resource
def shared():
    """State shared by every visitor on this server."""
    return {"lock": threading.Lock(), "refreshing": False, "last_download": 0.0,
            "day": "", "typed_today": 0, "asked": Counter(), "answers": {}}


S = shared()


def background_refresh():
    def work():
        try:
            subprocess.run([sys.executable, "fetch.py"], timeout=3600, capture_output=True)
        finally:
            S["refreshing"] = False
    S["refreshing"] = True
    threading.Thread(target=work, daemon=True).start()


def ensure_data():
    with S["lock"]:
        if time.time() - S["last_download"] > 600 or not os.path.exists(E.DB):
            download_data()
            S["last_download"] = time.time()
        m = E.meta() if os.path.exists(E.DB) else {}
        age = E.age_minutes(m.get("last_refresh", ""))
        if (age is None or age > STALE_MINUTES) and not S["refreshing"]:
            background_refresh()
    return m, age


meta, age = ensure_data()
if not meta:
    st.info("Loading data for the first time. This takes a few minutes, please check back shortly.")
    st.stop()

# ---------------------------------------------------------------- header
age_txt = "–" if age is None else (f"{age:.0f}m" if age < 120 else f"{age / 60:.0f}h")
status = ('<b>●</b> LIVE' if age is not None and age <= STALE_MINUTES
          else '<b style="color:#D97706">●</b> REFRESHING' if S["refreshing"] else '<b style="color:#D97706">●</b> STALE')
st.markdown(f"""
<div class="hdr"><h1>Morpho AI Analyst</h1><span class="live">{status} · {age_txt} ago</span></div>
<div class="chips"><span class="chip">{meta.get('markets', 0)} MARKETS</span><span class="chip">{meta.get('vaults', 0)} VAULTS</span>
<span class="chip">{meta.get('chains', 0)} {'CHAIN' if meta.get('chains') == 1 else 'CHAINS'}</span><span class="chip">UPDATED {meta.get('last_refresh', '–')}</span></div>
""", unsafe_allow_html=True)


# ---------------------------------------------------------------- drawing
def draw_chart(c):
    if not c or not c.get("labels"):
        return
    labels, values = c["labels"][::-1], c["values"][::-1]
    fmt = c.get("fmt")
    text = [E.usd(v) if fmt == "usd" else (E.pct(v) if fmt == "pct" else ("–" if v is None else f"{v:,.2f}")) for v in values]
    fig = go.Figure(go.Bar(x=values, y=labels, orientation="h", marker_color=ACC, text=text, textposition="outside",
                           textfont=dict(family="JetBrains Mono", size=12, color=TXT), cliponaxis=False,
                           hovertemplate="%{y}: %{text}<extra></extra>"))
    fig.update_layout(height=max(180, 30 * len(labels) + 50), margin=dict(l=0, r=60, t=28, b=0),
                      title=dict(text=c.get("title", ""), font=dict(family="JetBrains Mono", size=12, color=MUT), x=0),
                      plot_bgcolor="#fff", paper_bgcolor="#fff", bargap=0.35,
                      xaxis=dict(visible=False), yaxis=dict(tickfont=dict(family="Inter", size=12, color=TXT)))
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})


def draw_answer(a: E.Answer):
    title = "CAN'T ANSWER" if a.source == "cant" else html.escape(a.title)
    st.markdown(f'<div class="card"><div class="t">{title}</div><div class="a">{md_bold(a.text)}</div></div>',
                unsafe_allow_html=True)
    draw_chart(a.chart)
    if not a.table.empty:
        st.dataframe(a.table, hide_index=True, width="stretch")
    for n in a.notes:
        if n.startswith("SQL: "):
            with st.expander("SQL used"):
                st.code(n[5:], language="sql")
        else:
            st.markdown(f'<div class="note">{html.escape(n)}</div>', unsafe_allow_html=True)


def md_bold(t):
    """Escape everything (token and vault names come from the chain), then turn **x** into bold."""
    parts = html.escape(t).split("**")
    return "".join(f"<b>{p}</b>" if i % 2 else p for i, p in enumerate(parts))


# ---------------------------------------------------------------- limits
def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


if S["day"] != today():
    S.update(day=today(), typed_today=0, asked=Counter(), answers={})
st.session_state.setdefault("typed", 0)


def groq_key():
    return secret("GROQ_API_KEY")


def typed_answer(question):
    key = " ".join(question.lower().split())
    cache_key = (key, meta.get("last_refresh"))
    if cache_key in S["answers"]:
        S["asked"][key] += 1
        return S["answers"][cache_key], None
    quick = router.quick_answer(question)      # clear preset-style questions: no AI call, not counted
    if quick is not None:
        return quick, None
    if st.session_state.typed >= TYPED_PER_SESSION:
        return None, f"You've used your {TYPED_PER_SESSION} typed questions for this visit."
    if S["typed_today"] >= TYPED_PER_DAY:
        return None, "The app has hit today's limit for typed questions."
    if not groq_key():
        return None, "Typed questions are off on this copy of the app (no AI key set)."
    st.session_state.typed += 1
    S["typed_today"] += 1
    try:
        ans = ai.answer(question, groq_key())
    except ai.AIError as e:
        return E.cant(str(e)), None
    except Exception:
        return E.cant("Something went wrong answering that. Try a preset below."), None
    if ans.source != "cant":
        S["answers"][cache_key] = ans
        S["asked"][key] += 1
    return ans, None


# ---------------------------------------------------------------- tabs
tab_ask, tab_markets, tab_vaults = st.tabs(["ASK", "MARKETS", "VAULTS"])

with tab_ask:
    with st.form("ask", clear_on_submit=False, border=False):
        c1, c2 = st.columns([5, 1])
        question = c1.text_input("Question", placeholder="e.g. Where can I earn the most on USDC on Base?",
                                 label_visibility="collapsed")
        go_btn = c2.form_submit_button("RUN", width="stretch")
    if go_btn and question.strip():
        with st.spinner("Thinking…"):
            ans, limit_msg = typed_answer(question.strip())
        if limit_msg:
            st.session_state.limit_msg = limit_msg
        else:
            st.session_state.answer = ans
    left = TYPED_PER_SESSION - st.session_state.typed      # drawn after the question so it's never one behind
    st.markdown(f'<div class="note mono">{left} AI questions left · simple questions and presets are unlimited</div>',
                unsafe_allow_html=True)

    if st.session_state.get("limit_msg"):
        st.warning(st.session_state.limit_msg + " Presets below still work.")
        popular = [q for q, _ in S["asked"].most_common(5) if (q, meta.get("last_refresh")) in S["answers"]]
        if popular:
            st.markdown('<div class="note">Answered today, free to open:</div>', unsafe_allow_html=True)
            for i, p in enumerate(popular):
                if st.button(p, key=f"pop_{i}"):
                    st.session_state.answer = S["answers"][(p, meta.get("last_refresh"))]

    st.markdown('<div class="t mono" style="margin-top:18px;font-size:12px;color:#5E6672">PRESETS · NO LIMIT</div>',
                unsafe_allow_html=True)
    labels = [p[0] for p in E.PRESETS]
    choice = st.selectbox("Preset", labels, label_visibility="collapsed")
    label, name, needs = E.PRESETS[labels.index(choice)]
    opts = E.options()
    kw = {}
    cols = st.columns(max(1, len(needs)) + 1)
    for i, need in enumerate(needs):
        with cols[i]:
            if need == "market":
                mc = E.market_choices()
                pick = st.selectbox("Market", range(len(mc)), format_func=lambda j: mc[j][0])
                kw["market"] = (mc[pick][1], mc[pick][2])
            elif need == "vault":
                pick = st.selectbox("Vault", range(len(opts["vaults"])), format_func=lambda j: opts["vaults"][j])
                kw["vault"] = opts["vault_keys"][pick]
            else:
                names = {"loan": "Token", "collateral": "Collateral", "chain": "Chain", "vault_asset": "Token"}
                kw[need] = st.selectbox(names[need], opts[need], key=f"opt_{name}_{need}")
    with cols[-1]:
        st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
        run_preset = st.button("RUN", key="run_preset", width="stretch")
    if run_preset:
        st.session_state.limit_msg = None
        with st.spinner("Checking…"):
            try:
                st.session_state.answer = E.run_preset(name, **kw)
            except E.Budget as e:
                st.session_state.answer = E.cant(str(e))

    if st.session_state.get("answer"):
        draw_answer(st.session_state.answer)

with tab_markets:
    df = E.markets()
    c1, c2 = st.columns(2)
    chain = c1.selectbox("Chain", ["All"] + sorted(df.chain.unique()))
    token = c2.selectbox("Loan token", ["All"] + list(df.groupby("loan_symbol").supply_usd.sum().sort_values(ascending=False).index))
    if chain != "All":
        df = df[df.chain == chain]
    if token != "All":
        df = df[df.loan_symbol == token]
    df = df.sort_values("supply_usd", ascending=False)
    st.dataframe(E.show(df, {"market": "Market", "lltv_pct": "LLTV %", "supply_apy_7d": "7d APY %", "borrow_apy_7d": "7d borrow %",
                             "supply_usd": "Supply", "utilization_pct": "Util %", "util_status": "Status", "exit": "Exit"}),
                 hide_index=True, width="stretch", height=560)
    st.markdown(f'<div class="note">{len(df)} markets with $100k+ supplied. APYs are 7-day averages without rewards.</div>',
                unsafe_allow_html=True)

with tab_vaults:
    v = E.vaults().sort_values("deposits_usd", ascending=False)
    asset = st.selectbox("Asset", ["All"] + list(v.groupby("asset_symbol").deposits_usd.sum().sort_values(ascending=False).index))
    if asset != "All":
        v = v[v.asset_symbol == asset]
    st.dataframe(E.show(v, E.VAULT_COLS), hide_index=True, width="stretch", height=560)
    st.markdown(f'<div class="note">{len(v)} V2 vaults with $100k+ deposits. APY is after fees, without rewards.</div>',
                unsafe_allow_html=True)

st.markdown(f'<div class="note" style="margin-top:28px;border-top:1px solid {LINE};padding-top:10px">'
            'Data: Morpho API (Variable Rate Markets + Vaults V2). Not financial advice. Built by @Ishita_30.</div>',
            unsafe_allow_html=True)
