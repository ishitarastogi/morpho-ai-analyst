"""Morpho AI Analyst — ask plain-English questions about Morpho's Variable Rate Markets and Vaults V2."""
import html
import itertools
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone

import plotly.graph_objects as go
import requests
import streamlit as st

import ai
import engine as E
import router

st.set_page_config(page_title="Morpho AI Analyst", page_icon="▮", layout="centered", initial_sidebar_state="auto")

# ---------------------------------------------------------------- settings
TYPED_PER_SESSION = 5
TYPED_PER_DAY = 280                 # 3 Groq models x 100 requests/day, with some room
STALE_MINUTES = 120                 # older than this: refresh in the background
MAX_MESSAGES = 12                   # thread length kept per session


def secret(name):
    try:
        return st.secrets.get(name, "") or os.environ.get(name, "")
    except Exception:
        return os.environ.get(name, "")


DATA_URL = secret("DATA_URL")   # raw URL of the repo's data branch, e.g. https://raw.githubusercontent.com/<you>/<repo>/data

ACC, ACCT, TXT, MUT, LINE, PANEL, BAR = "#FF7A2F", "#C2410C", "#0B0D10", "#5E6672", "#E6E7EA", "#F7F7F8", "#D9DCE1"
MONO = "'JetBrains Mono', ui-monospace, monospace"

# Example questions on the landing page. Each one is matched by router.match, so it's answered without the AI.
EXAMPLES = ["Best rate for USDC on Base", "Where can I borrow against cbBTC?", "Safest place to lend USDC",
            "Cheapest place to borrow USDC", "Which markets are full right now?", "Biggest vaults"]

st.markdown(f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;700&display=swap');
html, body, [class*="css"], .stMarkdown, p, li, label {{ font-family: 'Inter', sans-serif; color: {TXT}; }}
[data-testid="stMainBlockContainer"], .block-container {{ padding-top: 4.2rem; padding-bottom: 2rem; max-width: 820px; }}
[data-testid="stBottomBlockContainer"] {{ max-width: 820px; }}
.mono {{ font-family: {MONO}; }}

/* top bar */
.topbar {{ display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap;
          border-bottom:1px solid {LINE}; padding-bottom:12px; margin-bottom:6px; }}
.brand {{ display:flex; align-items:center; gap:10px; font-weight:700; font-size:16px; letter-spacing:-0.2px; }}
.brand i {{ width:12px; height:12px; background:{ACC}; border-radius:2px; display:inline-block; }}
.live {{ font-family:{MONO}; font-size:11.5px; color:{MUT}; letter-spacing:.2px; }}
.live b {{ color:#16A34A; }}

/* landing */
.kicker {{ font-family:{MONO}; font-size:11.5px; color:{ACCT}; letter-spacing:1.4px; margin-top:28px; }}
.hero {{ font-size:46px; line-height:1.06; font-weight:800; letter-spacing:-1.6px; margin:12px 0 0; color:{TXT}; }}
.hero span {{ color:{ACC}; }}
.sub {{ color:{MUT}; font-size:15px; margin-top:14px; line-height:1.5; }}
.tiles {{ display:grid; grid-template-columns:repeat(4, minmax(0, 1fr)); gap:10px; margin:26px 0 30px; }}
.tile {{ border:1px solid {LINE}; border-radius:10px; padding:14px 14px 12px; background:#fff; }}
.tile .k {{ font-family:{MONO}; font-size:10.5px; color:{MUT}; letter-spacing:.8px; text-transform:uppercase; }}
.tile .v {{ font-family:{MONO}; font-size:22px; font-weight:700; margin-top:8px; color:{TXT}; }}
.tile .s {{ font-size:12px; color:{MUT}; margin-top:3px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.label {{ font-family:{MONO}; font-size:11px; color:{MUT}; letter-spacing:1.2px; margin:4px 0 8px; }}
.label b {{ color:{ACCT}; font-weight:500; }}
@media (max-width: 640px) {{
  .hero {{ font-size:34px; letter-spacing:-1px; }}
  .tiles {{ grid-template-columns:repeat(2, minmax(0, 1fr)); }}
}}

/* thread */
.q {{ display:flex; justify-content:flex-end; margin:18px 0 8px; }}
.q div {{ background:{PANEL}; border:1px solid {LINE}; border-radius:14px 14px 4px 14px; padding:9px 14px;
         max-width:80%; font-size:15px; line-height:1.45; }}
.q small {{ display:block; font-family:{MONO}; font-size:10.5px; color:{MUT}; letter-spacing:.8px; margin-bottom:2px; }}
[class*="st-key-card_"] {{ border:1px solid {LINE}; border-left:3px solid {ACC}; border-radius:8px;
                          padding:14px 18px 10px; background:#fff; gap:0.6rem; }}
.ch {{ display:flex; justify-content:space-between; align-items:baseline; gap:10px; }}
.ch .t {{ font-family:{MONO}; font-size:12px; color:{ACCT}; text-transform:uppercase; letter-spacing:.6px; font-weight:500; }}
.ch .tag {{ font-family:{MONO}; font-size:10.5px; color:{MUT}; border:1px solid {LINE}; border-radius:999px;
           padding:1px 8px; white-space:nowrap; }}
.ch .tag.ai {{ color:{ACCT}; border-color:#FBD3BC; background:#FFF6F0; }}
.a {{ font-size:15.5px; line-height:1.6; }}
.note {{ font-size:12.5px; color:{MUT}; line-height:1.5; }}
.thread-h {{ display:flex; align-items:center; height:100%; font-family:{MONO}; font-size:11px; color:{MUT}; letter-spacing:1.2px; }}

/* buttons */
.stButton button p {{ font-family:{MONO}; font-size:12.5px; }}
.st-key-run_box button {{ background:{TXT} !important; border:0 !important; border-radius:6px; }}
.st-key-run_box button p {{ color:#fff !important; font-weight:700; letter-spacing:.6px; }}
.st-key-run_box button:hover {{ background:#2a2e35 !important; }}
.st-key-chips button, [class*="st-key-pop_"] button {{ background:#fff; border:1px solid {LINE}; border-radius:999px;
    justify-content:flex-start; padding:6px 16px; min-height:40px; }}
.st-key-chips button p, [class*="st-key-pop_"] button p {{ font-family:'Inter', sans-serif; font-size:14px; color:{TXT}; }}
.st-key-chips button:hover, [class*="st-key-pop_"] button:hover {{ border-color:{ACC}; background:#FFF6F0; }}
.st-key-chips button:hover p, [class*="st-key-pop_"] button:hover p {{ color:{ACCT}; }}
.st-key-browse button, .st-key-newchat button {{ background:#fff; border:1px solid {LINE}; border-radius:6px; }}
.st-key-browse button:hover, .st-key-newchat button:hover {{ border-color:{ACC}; }}
.st-key-browse button:hover p, .st-key-newchat button:hover p {{ color:{ACCT}; }}
.st-key-newchat button {{ min-height:30px; padding:2px 12px; }}
.st-key-newchat button p {{ font-size:11.5px; }}

/* sidebar */
[data-testid="stSidebar"] {{ background:{PANEL}; border-right:1px solid {LINE}; }}
.side-h {{ font-family:{MONO}; font-size:11px; color:{MUT}; letter-spacing:1.2px; margin:6px 0 2px; }}
.side-h b {{ color:{ACCT}; font-weight:500; }}
.side-foot {{ font-size:11.5px; color:{MUT}; line-height:1.5; border-top:1px solid {LINE}; padding-top:10px; margin-top:24px; }}

div[data-testid="stDataFrame"] * {{ font-family:{MONO} !important; font-size:12.5px; }}
[data-testid="stExpander"] summary p {{ font-family:{MONO}; font-size:11.5px; color:{MUT}; letter-spacing:.4px; }}
[data-testid="stExpander"] details {{ border-color:{LINE}; }}
</style>""", unsafe_allow_html=True)

topbar = st.empty()      # filled at the very end, so the AI counter is never one step behind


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


@st.cache_data(show_spinner=False)
def landing_stats(stamp):
    """Numbers for the landing tiles. `stamp` (last refresh) keys the cache so new data gives new numbers."""
    supplied = E.q("SELECT SUM(supply_usd) s FROM markets").s.iloc[0]
    deposited = E.q("SELECT SUM(deposits_usd) s FROM vaults").s.iloc[0]
    v = E.vaults()
    v = v[(v.asset_symbol == "USDC") & (v.deposits_usd >= 1_000_000)].sort_values("apy_7d", ascending=False)
    top = v.iloc[0] if not v.empty else None
    m = E.markets()
    hot = int(m.util_status.isin(["Running hot", "Full", "Stuck"]).sum())
    full = int(m.util_status.isin(["Full", "Stuck"]).sum())
    return {"supplied": supplied, "deposited": deposited, "markets": len(m),
            "top_apy": None if top is None else top.apy_7d, "top_name": "" if top is None else top["name"],
            "hot": hot, "full": full}


# ---------------------------------------------------------------- limits
def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


if S["day"] != today():
    S.update(day=today(), typed_today=0, asked=Counter(), answers={})
st.session_state.setdefault("typed", 0)
st.session_state.setdefault("messages", [])
st.session_state.setdefault("ids", itertools.count())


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
        return None, f"You've used your {TYPED_PER_SESSION} AI questions for this visit."
    if S["typed_today"] >= TYPED_PER_DAY:
        return None, "The app has hit today's limit for AI questions."
    if not groq_key():
        return None, "AI questions are off on this copy of the app (no AI key set)."
    st.session_state.typed += 1
    S["typed_today"] += 1
    try:
        ans = ai.answer(question, groq_key())
    except ai.AIError as e:
        return E.cant(str(e)), None
    except Exception:
        return E.cant("Something went wrong answering that. Try a preset in the sidebar."), None
    if ans.source != "cant":
        S["answers"][cache_key] = ans
        S["asked"][key] += 1
    return ans, None


def popular_answers():
    """Questions answered today that anyone can open for free."""
    return [q for q, _ in S["asked"].most_common(5) if (q, meta.get("last_refresh")) in S["answers"]]


# ---------------------------------------------------------------- drawing
def md_bold(t):
    """Escape everything (token and vault names come from the chain), then turn **x** into bold."""
    parts = html.escape(t).split("**")
    return "".join(f"<b>{p}</b>" if i % 2 else p for i, p in enumerate(parts))


def fmt_value(v, fmt):
    if fmt == "usd":
        return E.usd(v)
    if fmt == "pct":
        return E.pct(v)
    if v is None:
        return "–"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"      # counts show as 3, not 3.00


def draw_chart(c):
    if not c or not c.get("labels"):
        return
    seen = Counter()
    labels = []
    for lab in c["labels"]:          # two markets can share a name (different LLTV): keep them as separate bars
        labels.append(lab + "\u200b" * seen[lab])
        seen[lab] += 1
    labels, values = labels[::-1], c["values"][::-1]                 # biggest on top
    colors = [BAR] * (len(labels) - 1) + [ACC]                       # the top result in orange
    text = [fmt_value(v, c.get("fmt")) for v in values]
    fig = go.Figure(go.Bar(x=values, y=labels, orientation="h", marker_color=colors, text=text, textposition="outside",
                           textfont=dict(family="JetBrains Mono", size=12, color=TXT), cliponaxis=False,
                           hovertemplate="%{y}: %{text}<extra></extra>"))
    fig.update_layout(height=max(160, 28 * len(labels) + 46), margin=dict(l=0, r=64, t=34, b=0),
                      title=dict(text=html.escape(c.get("title", "")).upper(),
                                 font=dict(family="JetBrains Mono", size=11, color=MUT), x=0),
                      plot_bgcolor="#fff", paper_bgcolor="#fff", bargap=0.38,
                      xaxis=dict(visible=False), yaxis=dict(tickfont=dict(family="Inter", size=12, color=TXT)))
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})


def ask(question):
    st.session_state.pending = {"kind": "ask", "q": question}


def new_chat():
    st.session_state.messages = []
    st.session_state.pop("pending", None)


def draw_question(m):
    small = f"<small>PRESET</small>" if m.get("preset") else ""
    st.markdown(f'<div class="q"><div>{small}{html.escape(m["text"])}</div></div>', unsafe_allow_html=True)


def draw_answer(m):
    a = m["answer"]
    title = "Can't answer" if a.source == "cant" else a.title
    tag = ('<span class="tag ai">AI · checked by code</span>' if a.source == "ai"
           else "" if a.source == "cant" else '<span class="tag">instant</span>')
    with st.container(key=f"card_{m['id']}"):
        st.markdown(f'<div class="ch"><span class="t">{html.escape(title)}</span>{tag}</div>'
                    f'<div class="a">{md_bold(a.text)}</div>', unsafe_allow_html=True)
        draw_chart(a.chart)
        if not a.table.empty:
            n = len(a.table)
            with st.expander(f"Data · {n} {E.plural(n, 'row')}"):
                st.dataframe(a.table, hide_index=True, width="stretch")
        sql = [n[5:] for n in a.notes if n.startswith("SQL: ")]
        notes = [n for n in a.notes if not n.startswith("SQL: ")]
        if notes:
            st.markdown("".join(f'<div class="note">{html.escape(n)}</div>' for n in notes), unsafe_allow_html=True)
        for s in sql:
            with st.expander("SQL"):
                st.code(s, language="sql")


def draw_notice(m):
    st.warning(m["text"] + " Presets in the sidebar still work.")
    if m["popular"]:
        st.markdown('<div class="label">ANSWERED TODAY · <b>FREE</b></div>', unsafe_allow_html=True)
        with st.container(key=f"pop_{m['id']}"):
            for i, p in enumerate(m["popular"]):
                st.button(p, key=f"pop_{m['id']}_{i}", on_click=ask, args=(p,), width="stretch")


def draw_message(m):
    {"user": draw_question, "answer": draw_answer, "notice": draw_notice}[m["role"]](m)


def add(role, **kw):
    m = {"role": role, "id": next(st.session_state.ids), **kw}
    st.session_state.messages = (st.session_state.messages + [m])[-MAX_MESSAGES:]
    return m


@st.dialog("Markets", width="large")
def markets_dialog():
    df = E.markets()
    c1, c2 = st.columns(2)
    chain = c1.selectbox("Chain", ["All"] + sorted(df.chain.unique()), key="dlg_chain")
    token = c2.selectbox("Loan token", ["All"] + list(df.groupby("loan_symbol").supply_usd.sum().sort_values(ascending=False).index),
                         key="dlg_token")
    if chain != "All":
        df = df[df.chain == chain]
    if token != "All":
        df = df[df.loan_symbol == token]
    df = df.sort_values("supply_usd", ascending=False)
    st.dataframe(E.show(df, {"market": "Market", "lltv_pct": "LLTV %", "supply_apy_7d": "7d APY %", "borrow_apy_7d": "7d borrow %",
                             "supply_usd": "Supply", "utilization_pct": "Util %", "util_status": "Status", "exit": "Exit"}),
                 hide_index=True, width="stretch", height=520)
    st.markdown(f'<div class="note">{len(df)} markets with $100k+ supplied. APYs are 7-day averages without rewards.</div>',
                unsafe_allow_html=True)


@st.dialog("Vaults", width="large")
def vaults_dialog():
    v = E.vaults().sort_values("deposits_usd", ascending=False)
    asset = st.selectbox("Asset", ["All"] + list(v.groupby("asset_symbol").deposits_usd.sum().sort_values(ascending=False).index),
                         key="dlg_asset")
    if asset != "All":
        v = v[v.asset_symbol == asset]
    st.dataframe(E.show(v, E.VAULT_COLS), hide_index=True, width="stretch", height=520)
    st.markdown(f'<div class="note">{len(v)} V2 vaults with $100k+ deposits. APY is after fees, without rewards.</div>',
                unsafe_allow_html=True)


# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.markdown('<div class="side-h">PRESETS · <b>NO LIMIT</b></div>', unsafe_allow_html=True)
    kind = st.segmented_control("Preset type", ["Markets", "Vaults"], default="Markets", required=True, key="preset_kind",
                                label_visibility="collapsed", width="stretch") or "Markets"
    group = [p for p in E.PRESETS if (p[1] in E.VAULT_PRESETS) == (kind == "Vaults")]
    labels = [p[0] for p in group]
    choice = st.selectbox("Preset", labels, key=f"preset_{kind}", label_visibility="collapsed")
    label, name, needs = group[labels.index(choice)]
    opts = E.options()
    kw, shown = {}, []
    for need in needs:
        if need == "market":
            mc = E.market_choices()
            pick = st.selectbox("Market", range(len(mc)), format_func=lambda j: mc[j][0])
            kw["market"] = (mc[pick][1], mc[pick][2])
            shown.append(mc[pick][0].split(" · LLTV")[0])
        elif need == "vault":
            pick = st.selectbox("Vault", range(len(opts["vaults"])), format_func=lambda j: opts["vaults"][j])
            kw["vault"] = opts["vault_keys"][pick]
            shown.append(opts["vaults"][pick])
        else:
            names = {"loan": "Token", "collateral": "Collateral", "chain": "Chain", "vault_asset": "Token", "curator": "Curator"}
            kw[need] = st.selectbox(names[need], opts[need], key=f"opt_{name}_{need}")
            shown.append(str(kw[need]))
    with st.container(key="run_box"):
        if st.button("RUN PRESET", width="stretch"):
            st.session_state.pending = {"kind": "preset", "name": name, "kw": kw,
                                        "q": " · ".join([label] + shown)}

    st.markdown('<div class="side-h" style="margin-top:22px">BROWSE</div>', unsafe_allow_html=True)
    with st.container(key="browse"):
        b1, b2 = st.columns(2)
        if b1.button("Markets", width="stretch"):
            markets_dialog()
        if b2.button("Vaults", width="stretch"):
            vaults_dialog()

    st.markdown(f'<div class="side-foot">Data: Morpho API (Variable Rate Markets + Vaults V2), updated '
                f'{html.escape(str(meta.get("last_refresh", "–")))}. Not financial advice. Built by @Ishita_30.</div>',
                unsafe_allow_html=True)


# ---------------------------------------------------------------- main
typed = st.chat_input("Ask about rates, markets, vaults…")
if typed and typed.strip():
    ask(typed.strip())
pending = st.session_state.pop("pending", None)

if not st.session_state.messages and not pending:
    # ---- landing
    s = landing_stats(meta.get("last_refresh", ""))
    chains = meta.get("chains", 0)
    st.markdown(f"""
<div class="kicker">MORPHO AI ANALYST</div>
<div class="hero">Ask anything about<br><span>Morpho lending.</span></div>
<div class="sub">{meta.get('markets', 0)} markets and {meta.get('vaults', 0)} vaults across {chains} {E.plural(chains, 'chain')}.
The AI picks the query; every number comes from the data.</div>
<div class="tiles">
  <div class="tile"><div class="k">Supplied</div><div class="v">{E.usd(s['supplied'])}</div><div class="s">in markets</div></div>
  <div class="tile"><div class="k">In vaults</div><div class="v">{E.usd(s['deposited'])}</div><div class="s">V2 deposits</div></div>
  <div class="tile"><div class="k">Top USDC vault</div><div class="v">{E.pct(s['top_apy'])}</div>
    <div class="s" title="{html.escape(s['top_name'])}">7d APY · {html.escape(s['top_name']) or '$1M+ vaults'}</div></div>
  <div class="tile"><div class="k">Hot or full</div><div class="v">{s['hot']}</div>
    <div class="s">of {s['markets']} markets · {s['full']} full</div></div>
</div>
<div class="label">TRY ONE · <b>FREE</b></div>""", unsafe_allow_html=True)
    with st.container(key="chips"):
        for r in range(0, len(EXAMPLES), 2):          # row by row, so phones keep the same order
            for i, col in zip(range(r, r + 2), st.columns(2)):
                col.button(EXAMPLES[i], key=f"ex_{i}", on_click=ask, args=(EXAMPLES[i],), width="stretch")
else:
    # ---- thread
    h1, h2 = st.columns([4, 1], vertical_alignment="center")
    h1.markdown('<div class="thread-h">THREAD</div>', unsafe_allow_html=True)
    with h2.container(key="newchat"):
        st.button("New chat", on_click=new_chat, width="stretch")
    for m in st.session_state.messages:
        draw_message(m)

    if pending:
        q = add("user", text=pending["q"], preset=pending["kind"] == "preset")
        draw_question(q)
        with st.spinner("Checking…" if pending["kind"] == "preset" else "Thinking…"):
            limit_msg = None
            if pending["kind"] == "preset":
                try:
                    ans = E.run_preset(pending["name"], **pending["kw"])
                except E.Budget as e:
                    ans = E.cant(str(e))
            else:
                ans, limit_msg = typed_answer(pending["q"])
        if limit_msg:
            draw_message(add("notice", text=limit_msg, popular=popular_answers()))
        else:
            draw_message(add("answer", answer=ans))

# ---------------------------------------------------------------- top bar (last, so the counter is current)
age_txt = "–" if age is None else (f"{age:.0f}m" if age < 120 else f"{age / 60:.0f}h")
status = ('<b>●</b> LIVE' if age is not None and age <= STALE_MINUTES
          else '<b style="color:#D97706">●</b> REFRESHING' if S["refreshing"] else '<b style="color:#D97706">●</b> STALE')
left = max(0, TYPED_PER_SESSION - st.session_state.typed)
topbar.markdown(f'<div class="topbar"><div class="brand"><i></i>Morpho AI Analyst</div>'
                f'<span class="live">{status} · {age_txt} ago · {left} AI {E.plural(left, "question")} left</span></div>',
                unsafe_allow_html=True)
