# ==========================================================
# SIDEBAR
# ==========================================================

with st.sidebar:

    st.header("Refresh Data")

    # Bearer Token
    auth_token = st.text_input(
        "Bearer Token",
        value=st.session_state.auth_token,
        type="password"
    )

    st.session_state.auth_token = auth_token

    # Apply Default Filter
    apply_filter = st.checkbox(
        "Apply Default Filter",
        value=False
    )

    # Rows per API Call
    batch_size = st.number_input(
        "Rows per Call",
        min_value=100,
        max_value=50000,
        value=1000,
        step=100
    )

    # Maximum Pages
    max_pages = st.number_input(
        "Max Pages (0 = All)",
        min_value=0,
        max_value=100000,
        value=0,
        step=1
    )

    # Delay Between API Calls
    delay_sec = st.slider(
        "Delay Between Calls (sec)",
        min_value=0.0,
        max_value=2.0,
        value=0.2,
        step=0.1
    )

    # Refresh Button
    refresh_data = st.button(
        cfg["button"],
        type="primary",
        use_container_width=True
    )
