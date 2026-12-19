import streamlit as st
st.set_page_config(page_title="Global Historical Filter Study", layout="wide")
from core.ui import render
page = st.sidebar.radio("Market", ["US", "UK", "Expanded US — All Nasdaq + Dow", "Live US — Today's Candidates"])
if page in ("US", "UK"):
    render(page)
elif page.startswith("Expanded"):
    from core.expanded_us_ui import render_expanded
    render_expanded()
else:
    from core.live_us_ui import render_live_us
    render_live_us()
