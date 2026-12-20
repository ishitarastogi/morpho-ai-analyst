"""Ask: the chat page (landing, thread, presets side panel, AI limits)."""
import html
import itertools
from collections import Counter
from datetime import datetime, timezone

import streamlit as st

import ai
import common as C
import engine as E
import router

MAX_MESSAGES = 12                   # thread length kept per session

# Example questions on the landing page. Each one is matched by router.match, so it's answered without the AI.
EXAMPLES = ["Best rate for USDC on Base", "Where can I borrow against cbBTC?", "Safest place to lend USDC",
            "Cheapest place to borrow USDC", "Which markets are full right now?", "Biggest vaults"]

st.markdown(C.NARROW_CSS, unsafe_allow_html=True)
S = C.shared()
meta = C.meta()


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
    return C.secret("GROQ_API_KEY")


def typed_answer(question):
    key = " ".join(question.lower().split())
    cache_key = (key, meta.get("last_refresh"))
    if cache_key in S["answers"]:
        S["asked"][key] += 1
        return S["answers"][cache_key], None
    quick = router.quick_answer(question)      # clear preset-style questions: no AI call, not counted
    if quick is not None:
        return quick, None
    if st.session_state.typed >= C.TYPED_PER_SESSION:
        return None, f"You've used your {C.TYPED_PER_SESSION} AI questions for this visit."
    if S["typed_today"] >= C.TYPED_PER_DAY:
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


# ---------------------------------------------------------------- thread
def ask(question):
    st.session_state.pending = {"kind": "ask", "q": question}


def new_chat():
    st.session_state.messages = []
    st.session_state.pop("pending", None)


def draw_question(m):
    small = "<small>PRESET</small>" if m.get("preset") else ""
    st.markdown(f'<div class="q"><div>{small}{html.escape(m["text"])}</div></div>', unsafe_allow_html=True)


def draw_notice(m):
    st.warning(m["text"] + " Presets in the sidebar still work.")
    if m["popular"]:
        st.markdown('<div class="label">ANSWERED TODAY · <b>FREE</b></div>', unsafe_allow_html=True)
        with st.container(key=f"pop_{m['id']}"):
            for i, p in enumerate(m["popular"]):
                st.button(p, key=f"pop_{m['id']}_{i}", on_click=ask, args=(p,), width="stretch")


def draw_message(m):
    if m["role"] == "user":
        draw_question(m)
    elif m["role"] == "answer":
        C.draw_card(m["answer"], m["id"])
    else:
        draw_notice(m)


def add(role, **kw):
    m = {"role": role, "id": next(st.session_state.ids), **kw}
    st.session_state.messages = (st.session_state.messages + [m])[-MAX_MESSAGES:]
    return m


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
The AI picks the query; every number comes from the data.</div>""", unsafe_allow_html=True)
    C.tiles([("Supplied", E.usd(s["supplied"]), "in markets"),
             ("In vaults", E.usd(s["deposited"]), "V2 deposits"),
             ("Top USDC vault", E.pct(s["top_apy"]), f"7d APY · {s['top_name'] or '$1M+ vaults'}"),
             ("Hot or full", s["hot"], f"of {s['markets']} markets · {s['full']} full")])
    st.markdown('<div class="label">TRY ONE · <b>FREE</b></div>', unsafe_allow_html=True)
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
