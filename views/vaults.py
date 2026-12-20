"""Vaults: every V2 vault with $100k+ deposits, with filters, a sortable table and per-vault details."""
import html

import streamlit as st

import common as C
import engine as E

MIN_DEPOSITS = {"$100k+": 100_000, "$1M+": 1_000_000, "$10M+": 10_000_000}

base = E.vaults()
base = base.assign(curator=base.curator_name.fillna("").replace("", "Unknown"),
                   had_loss_txt=base.had_loss.fillna(0).gt(0).map({True: "Yes", False: "No"}))

st.markdown('<div class="page-h">Vaults</div>', unsafe_allow_html=True)
tiles_slot = st.empty()            # filled once the filters are read

# ---------------------------------------------------------------- filters
with st.container(key="filters"):
    f = st.columns([2.2, 1, 1, 1, 1, 0.8], vertical_alignment="bottom")
    search = f[0].text_input("Search", placeholder="Vault or curator, e.g. Steakhouse", key="v_search")
    chain = f[1].selectbox("Chain", ["All"] + C.by_size(base, "chain", "deposits_usd"), key="v_chain")
    asset = f[2].selectbox("Asset", ["All"] + C.by_size(base, "asset_symbol", "deposits_usd"), key="v_asset")
    curator = f[3].selectbox("Curator", ["All"] + C.by_size(base, "curator", "deposits_usd"), key="v_curator")
    min_label = f[4].selectbox("Min deposits", list(MIN_DEPOSITS), key="v_min")
    loss_only = f[5].toggle("Had a loss", key="v_loss")

df = base[base.deposits_usd >= MIN_DEPOSITS[min_label]]
if search.strip():
    s = search.strip().lower()
    df = df[df.name.str.lower().str.contains(s, regex=False) | df.curator.str.lower().str.contains(s, regex=False)]
for col, val in (("chain", chain), ("asset_symbol", asset), ("curator", curator)):
    if val != "All":
        df = df[df[col] == val]
if loss_only:
    df = df[df.had_loss_txt == "Yes"]
df = df.sort_values("deposits_usd", ascending=False).reset_index(drop=True)


def wavg(values, weights):
    ok = values.notna() & weights.notna() & (weights > 0)
    return (values[ok] * weights[ok]).sum() / weights[ok].sum() if ok.any() else None


losses = int((df.had_loss_txt == "Yes").sum())
with tiles_slot.container():
    C.tiles([("Vaults", f"{len(df):,}", f"of {len(base):,} with $100k+"),
             ("Deposits", E.usd(df.deposits_usd.sum()), "total"),
             ("Avg 7d APY", E.pct(wavg(df.apy_7d, df.deposits_usd)), "weighted by deposits"),
             ("With a loss", f"{losses:,}", "past share-price drop")], small=True)

# ---------------------------------------------------------------- table
cols = ["name", "curator", "asset_symbol", "chain", "apy_7d", "apy_30d", "deposits_usd", "withdrawable_pct",
        "performance_fee_pct", "pending_changes", "had_loss_txt"]
event = st.dataframe(
    df[cols], hide_index=True, width="stretch", height=520,
    on_select="rerun", selection_mode="single-row",
    key=f"v_table_{search}_{chain}_{asset}_{curator}_{min_label}_{loss_only}",   # new filters: clear the selection
    column_config={
        "name": st.column_config.TextColumn("Vault", width="medium"),
        "curator": st.column_config.TextColumn("Curator"),
        "asset_symbol": st.column_config.TextColumn("Asset"),
        "chain": st.column_config.TextColumn("Chain"),
        "apy_7d": st.column_config.NumberColumn("7d APY", format="%.2f%%"),
        "apy_30d": st.column_config.NumberColumn("30d APY", format="%.2f%%"),
        "deposits_usd": st.column_config.NumberColumn("Deposits", format="$%,d"),
        "withdrawable_pct": st.column_config.ProgressColumn("Withdrawable", min_value=0, max_value=100, format="%.1f%%"),
        "performance_fee_pct": st.column_config.NumberColumn("Fee", format="%.1f%%"),
        "pending_changes": st.column_config.NumberColumn("Pending", format="%d", help="Curator changes waiting out a timelock"),
        "had_loss_txt": st.column_config.TextColumn("Had loss"),
    })

n1, n2 = st.columns([4, 1], vertical_alignment="center")
n1.markdown(f'<div class="note">{len(df)} V2 {E.plural(len(df), "vault")} with {min_label} deposits. '
            'APY is after fees, without rewards. Click a row for details.</div>', unsafe_allow_html=True)
csv = df[["chain", "vault_address"] + cols + ["withdrawable_usd", "idle_usd", "cap_timelock_days"]]
n2.download_button("Download CSV", csv.to_csv(index=False).encode(), file_name="morpho-vaults.csv", mime="text/csv",
                   width="stretch", disabled=df.empty)

# ---------------------------------------------------------------- details
rows = event.selection.rows if event else []
if rows and rows[0] < len(df):
    v = df.iloc[rows[0]]
    st.markdown(f'<div class="label" style="margin-top:22px">SELECTED · <b>{html.escape(v.vault)}</b></div>',
                unsafe_allow_html=True)
    left, right = st.columns(2)
    with left:
        C.draw_card(E.vault_snapshot(v.chain, v.vault_address), "v_snapshot")
    with right:
        C.draw_card(E.vault_lends(v.chain, v.vault_address), "v_lends")

C.footer()
