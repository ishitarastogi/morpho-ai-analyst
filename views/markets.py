"""Markets: every market with $100k+ supplied, with filters, a sortable table and per-market details."""
import html

import streamlit as st

import common as C
import engine as E

MIN_SUPPLY = {"$100k+": 100_000, "$1M+": 1_000_000, "$10M+": 10_000_000}
STATUSES = ["Normal", "Running hot", "Full", "Stuck"]
EXITS = ["Easy", "Tight", "Hard"]

base = E.markets()

st.markdown('<div class="page-h">Markets</div>', unsafe_allow_html=True)
tiles_slot = st.empty()            # filled once the filters are read

# ---------------------------------------------------------------- filters
with st.container(key="filters"):
    f = st.columns([2.2, 1, 1, 1, 1, 1, 1], vertical_alignment="bottom")
    search = f[0].text_input("Search", placeholder="Market or token, e.g. cbBTC", key="m_search")
    chain = f[1].selectbox("Chain", ["All"] + C.by_size(base, "chain", "supply_usd"), key="m_chain")
    loan = f[2].selectbox("Loan token", ["All"] + C.by_size(base, "loan_symbol", "supply_usd"), key="m_loan")
    coll = f[3].selectbox("Collateral", ["All"] + C.by_size(base, "collateral_symbol", "supply_usd"), key="m_coll")
    status = f[4].selectbox("Status", ["All"] + STATUSES, key="m_status")
    exit_ = f[5].selectbox("Exit", ["All"] + EXITS, key="m_exit")
    min_label = f[6].selectbox("Min supply", list(MIN_SUPPLY), key="m_min")

df = base[base.supply_usd >= MIN_SUPPLY[min_label]]
if search.strip():
    s = search.strip().lower()
    df = df[df.market.str.lower().str.contains(s, regex=False)]
for col, val in (("chain", chain), ("loan_symbol", loan), ("collateral_symbol", coll), ("util_status", status), ("exit", exit_)):
    if val != "All":
        df = df[df[col] == val]
df = df.sort_values("supply_usd", ascending=False).reset_index(drop=True)

hot = int(df.util_status.isin(["Running hot", "Full", "Stuck"]).sum())
full = int(df.util_status.isin(["Full", "Stuck"]).sum())
with tiles_slot.container():
    C.tiles([("Markets", f"{len(df):,}", f"of {len(base):,} with $100k+"),
             ("Supplied", E.usd(df.supply_usd.sum()), "total"),
             ("Borrowed", E.usd(df.borrow_usd.sum()),
              f"{E.pct(df.borrow_usd.sum() / df.supply_usd.sum() * 100, 0)} utilization" if len(df) else "–"),
             ("Hot or full", f"{hot:,}", f"{full} full")], small=True)

# ---------------------------------------------------------------- table
cols = ["market", "lltv_pct", "supply_apy_7d", "borrow_apy_7d", "supply_usd", "withdrawable_usd", "utilization_pct",
        "util_status", "exit"]
event = st.dataframe(
    df[cols], hide_index=True, width="stretch", height=520,
    on_select="rerun", selection_mode="single-row",
    key=f"m_table_{search}_{chain}_{loan}_{coll}_{status}_{exit_}_{min_label}",   # new filters: clear the selection
    column_config={
        "market": st.column_config.TextColumn("Market", width="large"),
        "lltv_pct": st.column_config.NumberColumn("LLTV", format="%.2f%%"),
        "supply_apy_7d": st.column_config.NumberColumn("7d APY", format="%.2f%%"),
        "borrow_apy_7d": st.column_config.NumberColumn("7d borrow", format="%.2f%%"),
        "supply_usd": st.column_config.NumberColumn("Supply", format="$%,d"),
        "withdrawable_usd": st.column_config.NumberColumn("Withdrawable", format="$%,d"),
        "utilization_pct": st.column_config.ProgressColumn("Util %", min_value=0, max_value=100, format="%.1f%%"),
        "util_status": st.column_config.TextColumn("Status"),
        "exit": st.column_config.TextColumn("Exit"),
    })

n1, n2 = st.columns([4, 1], vertical_alignment="center")
n1.markdown(f'<div class="note">{len(df)} {E.plural(len(df), "market")} with {min_label} supplied. '
            'APYs are 7-day averages without rewards. Click a row for details.</div>', unsafe_allow_html=True)
csv = df[["chain", "market_id", "market", "loan_symbol", "collateral_symbol"] + cols[1:] + ["borrow_usd"]]
n2.download_button("Download CSV", csv.to_csv(index=False).encode(), file_name="morpho-markets.csv", mime="text/csv",
                   width="stretch", disabled=df.empty)

# ---------------------------------------------------------------- details
rows = event.selection.rows if event else []
if rows and rows[0] < len(df):
    r = df.iloc[rows[0]]
    st.markdown(f'<div class="label" style="margin-top:22px">SELECTED · <b>{html.escape(r.market)}</b></div>',
                unsafe_allow_html=True)
    left, right = st.columns(2)
    with left:
        C.draw_card(E.market_snapshot(r.chain_id, r.market_id), "m_snapshot")
    with right:
        C.draw_card(E.market_vaults(r.chain_id, r.market_id), "m_vaults")

C.footer()
