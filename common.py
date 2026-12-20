"""Shared by every page: settings, CSS, data download/refresh, the top bar, and the answer card + chart."""
import html
import os
import subprocess
import sys
import threading
import time
from collections import Counter

import plotly.graph_objects as go
import requests
import streamlit as st

import engine as E

# ---------------------------------------------------------------- settings
TYPED_PER_SESSION = 5
TYPED_PER_DAY = 280                 # 3 Groq models x 100 requests/day, with some room
STALE_MINUTES = 120                 # older than this: refresh in the background

ACC, ACCT, TXT, MUT, LINE, PANEL, BAR = "#FF7A2F", "#C2410C", "#0B0D10", "#5E6672", "#E6E7EA", "#F7F7F8", "#D9DCE1"
MONO = "'JetBrains Mono', ui-monospace, monospace"


def secret(name):
    try:
        return st.secrets.get(name, "") or os.environ.get(name, "")
    except Exception:
        return os.environ.get(name, "")


DATA_URL = secret("DATA_URL")   # raw URL of the repo's data branch, e.g. https://raw.githubusercontent.com/<you>/<repo>/data

CSS = f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;700&display=swap');
html, body, [class*="css"], .stMarkdown, p, li, label {{ font-family: 'Inter', sans-serif; color: {TXT}; }}
[data-testid="stMainBlockContainer"], .block-container {{ padding-top: 4.6rem; padding-bottom: 2rem; max-width: 1440px; }}
.mono {{ font-family: {MONO}; }}

/* top nav (Streamlit header) */
header[data-testid="stHeader"] {{ border-bottom: 1px solid {LINE}; }}
header[data-testid="stHeader"] a p, header[data-testid="stHeader"] a span {{ font-family: {MONO}; font-size: 12.5px; letter-spacing: .4px; }}

/* top bar */
.topbar {{ display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap;
          border-bottom:1px solid {LINE}; padding-bottom:12px; margin-bottom:6px; }}
.brand {{ display:flex; align-items:center; gap:10px; font-weight:700; font-size:16px; letter-spacing:-0.2px; }}
.brand i {{ width:12px; height:12px; background:{ACC}; border-radius:2px; display:inline-block; }}
.live {{ font-family:{MONO}; font-size:11.5px; color:{MUT}; letter-spacing:.2px; }}
.live b {{ color:#16A34A; }}

/* landing + data pages */
.kicker {{ font-family:{MONO}; font-size:11.5px; color:{ACCT}; letter-spacing:1.4px; margin-top:28px; }}
.hero {{ font-size:46px; line-height:1.06; font-weight:800; letter-spacing:-1.6px; margin:12px 0 0; color:{TXT}; }}
.hero span {{ color:{ACC}; }}
.sub {{ color:{MUT}; font-size:15px; margin-top:14px; line-height:1.5; }}
.page-h {{ font-size:28px; font-weight:800; letter-spacing:-0.8px; margin:22px 0 0; }}
.tiles {{ display:grid; grid-template-columns:repeat(4, minmax(0, 1fr)); gap:10px; margin:26px 0 30px; }}
.tiles.small {{ margin:16px 0 18px; }}
.tile {{ border:1px solid {LINE}; border-radius:10px; padding:14px 14px 12px; background:#fff; }}
.tiles.small .tile {{ padding:11px 14px 10px; }}
.tile .k {{ font-family:{MONO}; font-size:10.5px; color:{MUT}; letter-spacing:.8px; text-transform:uppercase; }}
.tile .v {{ font-family:{MONO}; font-size:22px; font-weight:700; margin-top:8px; color:{TXT}; }}
.tiles.small .tile .v {{ font-size:19px; margin-top:6px; }}
.tile .s {{ font-size:12px; color:{MUT}; margin-top:3px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.label {{ font-family:{MONO}; font-size:11px; color:{MUT}; letter-spacing:1.2px; margin:4px 0 8px; }}
.label b {{ color:{ACCT}; font-weight:500; }}
.st-key-filters {{ margin-bottom: 2.2rem; }}   /* room for the table's toolbar, which sits just above the table */
.st-key-filters label p {{ font-family:{MONO}; font-size:10.5px; color:{MUT}; letter-spacing:.8px; text-transform:uppercase; }}
@media (max-width: 640px) {{
  .hero {{ font-size:34px; letter-spacing:-1px; }}
  .tiles {{ grid-template-columns:repeat(2, minmax(0, 1fr)); }}
  /* filters: 2 per row instead of one long column */
  .st-key-filters [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; gap: 0.6rem; }}
  .st-key-filters [data-testid="stColumn"] {{ flex: 1 1 calc(50% - 0.6rem) !important; min-width: calc(50% - 0.6rem) !important; }}
  .st-key-filters [data-testid="stColumn"]:first-child {{ flex-basis: 100% !important; min-width: 100% !important; }}
}}

/* thread + answer cards */
.q {{ display:flex; justify-content:flex-end; margin:18px 0 8px; }}
.q div {{ background:{PANEL}; border:1px solid {LINE}; border-radius:14px 14px 4px 14px; padding:9px 14px;
         max-width:80%; font-size:15px; line-height:1.45; }}
.q small {{ display:block; font-family:{MONO}; font-size:10.5px; color:{MUT}; letter-spacing:.8px; margin-bottom:2px; }}
[class*="st-key-card_"] {{ border:1px solid {LINE}; border-left:3px solid {ACC}; border-radius:8px;
                          padding:14px 18px 10px; background:#fff; gap:0.6rem; }}
/* Streamlit gives markdown a -1rem bottom margin; inside a card that makes the next element overlap the text */
[class*="st-key-card_"] [data-testid="stMarkdownContainer"] {{ margin-bottom: 0; }}
.ch {{ display:flex; justify-content:space-between; align-items:baseline; gap:10px; }}
.ch .t {{ font-family:{MONO}; font-size:12px; color:{ACCT}; text-transform:uppercase; letter-spacing:.6px; font-weight:500; }}
.ch .tag {{ font-family:{MONO}; font-size:10.5px; color:{MUT}; border:1px solid {LINE}; border-radius:999px;
           padding:1px 8px; white-space:nowrap; }}
.ch .tag.ai {{ color:{ACCT}; border-color:#FBD3BC; background:#FFF6F0; }}
.a {{ font-size:15.5px; line-height:1.6; }}
.note {{ font-size:12.5px; color:{MUT}; line-height:1.5; }}
.thread-h {{ display:flex; align-items:center; height:100%; font-family:{MONO}; font-size:11px; color:{MUT}; letter-spacing:1.2px; }}

/* buttons */
.stButton button p, .stDownloadButton button p {{ font-family:{MONO}; font-size:12.5px; }}
.st-key-run_box button {{ background:{TXT} !important; border:0 !important; border-radius:6px; }}
.st-key-run_box button p {{ color:#fff !important; font-weight:700; letter-spacing:.6px; }}
.st-key-run_box button:hover {{ background:#2a2e35 !important; }}
.st-key-chips button, [class*="st-key-pop_"] button {{ background:#fff; border:1px solid {LINE}; border-radius:999px;
    justify-content:flex-start; padding:6px 16px; min-height:40px; }}
.st-key-chips button p, [class*="st-key-pop_"] button p {{ font-family:'Inter', sans-serif; font-size:14px; color:{TXT}; }}
.st-key-chips button:hover, [class*="st-key-pop_"] button:hover {{ border-color:{ACC}; background:#FFF6F0; }}
.st-key-chips button:hover p, [class*="st-key-pop_"] button:hover p {{ color:{ACCT}; }}
.st-key-newchat button, .stDownloadButton button {{ background:#fff; border:1px solid {LINE}; border-radius:6px; }}
.st-key-newchat button:hover, .stDownloadButton button:hover {{ border-color:{ACC}; }}
.st-key-newchat button:hover p, .stDownloadButton button:hover p {{ color:{ACCT}; }}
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
</style>"""

# The Ask page is a chat: keep it to a readable column. The data pages use the full width.
NARROW_CSS = """<style>
[data-testid="stMainBlockContainer"], .block-container { max-width: 820px; }
[data-testid="stBottomBlockContainer"] { max-width: 820px; }
</style>"""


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


def background_refresh():
    S = shared()

    def work():
        try:
            subprocess.run([sys.executable, "fetch.py"], timeout=3600, capture_output=True)
        finally:
            S["refreshing"] = False
    S["refreshing"] = True
    threading.Thread(target=work, daemon=True).start()


def ensure_data():
    S = shared()
    with S["lock"]:
        if time.time() - S["last_download"] > 600 or not os.path.exists(E.DB):
            download_data()
            S["last_download"] = time.time()
        m = E.meta() if os.path.exists(E.DB) else {}
        age = E.age_minutes(m.get("last_refresh", ""))
        if (age is None or age > STALE_MINUTES) and not S["refreshing"]:
            background_refresh()
    return m, age


def meta():
    """This run's data info, set by app.py before the page runs."""
    return st.session_state.get("meta", {})


# ---------------------------------------------------------------- top bar
def topbar_html(age):
    S = shared()
    age_txt = "–" if age is None else (f"{age:.0f}m" if age < 120 else f"{age / 60:.0f}h")
    status = ('<b>●</b> LIVE' if age is not None and age <= STALE_MINUTES
              else '<b style="color:#D97706">●</b> REFRESHING' if S["refreshing"] else '<b style="color:#D97706">●</b> STALE')
    left = max(0, TYPED_PER_SESSION - st.session_state.get("typed", 0))
    return (f'<div class="topbar"><div class="brand"><i></i>Morpho AI Analyst</div>'
            f'<span class="live">{status} · {age_txt} ago · {left} AI {E.plural(left, "question")} left</span></div>')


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
        labels.append(lab + "​" * seen[lab])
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


def draw_card(a: E.Answer, key):
    """An answer card: title + tag, text, chart, data, notes, SQL. `key` must be unique on the page."""
    title = "Can't answer" if a.source == "cant" else a.title
    tag = ('<span class="tag ai">AI · checked by code</span>' if a.source == "ai"
           else "" if a.source == "cant" else '<span class="tag">instant</span>')
    with st.container(key=f"card_{key}"):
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


def tiles(items, small=False):
    """A row of stat tiles: items are (label, value, sub) tuples. Values are escaped here."""
    cells = "".join(f'<div class="tile"><div class="k">{html.escape(k)}</div><div class="v">{html.escape(str(v))}</div>'
                    f'<div class="s" title="{html.escape(s)}">{html.escape(s)}</div></div>' for k, v, s in items)
    st.markdown(f'<div class="tiles{" small" if small else ""}">{cells}</div>', unsafe_allow_html=True)


def by_size(df, col, size_col):
    """Values of `col`, biggest total first: the order for filter dropdowns."""
    return list(df.groupby(col)[size_col].sum().sort_values(ascending=False).index)


def footer():
    st.markdown(f'<div class="note" style="margin-top:28px;border-top:1px solid {LINE};padding-top:10px">'
                f'Data: Morpho API (Variable Rate Markets + Vaults V2), updated '
                f'{html.escape(str(meta().get("last_refresh", "–")))}. Not financial advice. Built by @Ishita_30.</div>',
                unsafe_allow_html=True)
