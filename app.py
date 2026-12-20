"""Morpho AI Analyst — ask plain-English questions about Morpho's Variable Rate Markets and Vaults V2.

Entry file: shared setup (page config, CSS, data check, top bar), then one of three pages in views/.
"""
import streamlit as st

import common as C

st.set_page_config(page_title="Morpho AI Analyst", page_icon="▮", layout="wide", initial_sidebar_state="auto")
st.markdown(C.CSS, unsafe_allow_html=True)

pg = st.navigation([st.Page("views/ask.py", title="Ask", default=True),
                    st.Page("views/markets.py", title="Markets", url_path="markets"),
                    st.Page("views/vaults.py", title="Vaults", url_path="vaults")],
                   position="top")

topbar = st.empty()      # filled after the page runs, so the AI counter is never one step behind

meta, age = C.ensure_data()
if not meta:
    st.info("Loading data for the first time. This takes a few minutes, please check back shortly.")
    st.stop()
st.session_state.meta = meta
st.session_state.setdefault("typed", 0)

pg.run()

topbar.markdown(C.topbar_html(age), unsafe_allow_html=True)
