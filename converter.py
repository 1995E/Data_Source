import time
from io import BytesIO
import pandas as pd
import requests
import streamlit as st
from sqlalchemy import create_engine


# ==========================================================
# PAGE CONFIG
# ==========================================================

st.set_page_config(
    page_title="SCEF Extractor",
    layout="wide"
)


# ==========================================================
# DATABASE
# ==========================================================

DB_FILE = "scef_data.db"

engine = create_engine(
    f"sqlite:///{DB_FILE}"
)


# ==========================================================
# CONFIGURATION
# ==========================================================

ORIGIN_URL = "https://azrpscefappgwst.scef.iasp.tgscloud.net"

COUNTRY = "Angola"

CONFIG = {

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
            "/api/v1/material/availability-on-stock"
        ),

        "table": "material_overview",

        "button": "Refresh Materials",

        "default_filter": {
            "name": "Availability status",
            "selected": [
                "At stock mini",
                "Missing",
                "OK"
            ],
            "currentlyShown": 100
        }
    },

    "MRP Review": {

        "title": "SCEF Planned Orders",

        "endpoint": (
            "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
            "/api/v1/mrp/list"
        ),

        "table": "planned_orders",

        "button": "Refresh Planned Orders",

        "default_filter": {
            "name": "Planned Order Status",
            "selected": ["Opened"],
            "currentlyShown": 100
        }
    }
}


# ==========================================================
# SESSION STATE
# ==========================================================

if "auth_token" not in st.session_state:
    st.session_state.auth_token = ""


# ==========================================================
# DATABASE FUNCTIONS
# ==========================================================

def save_to_database(df, table_name):

    if df.empty:
        raise ValueError(
            "No records returned. Existing database preserved."
        )

    df.to_sql(
        table_name,
        engine,
        if_exists="replace",
        index=False
    )


@st.cache_data(show_spinner=False)
def load_from_database(table_name):

    try:

        return pd.read_sql(
            f"SELECT * FROM {table_name}",
            engine
        )

    except Exception:

        return pd.DataFrame()


# ==========================================================
# API FUNCTIONS
# ==========================================================

def build_headers(
    token,
    origin,
    extra_key=None,
    extra_val=None
):

    headers = {

        "Authorization": f"Bearer {token.strip()}",

        "Accept": "application/json, text/plain, */*",

        "Content-Type": "application/json",

        "Origin": origin.rstrip("/"),

        "Referer": f"{origin.rstrip('/')}/",

        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    }

    if extra_key and extra_val:

        headers[extra_key.strip()] = extra_val.strip()

    return headers


# ==========================================================
# API PAGINATION
# ==========================================================

def fetch_paginated_data(
    url,
    headers,
    country,
    filters,
    page_size,
    page_limit,
    delay,
    title="records"
):

    all_records = []

    offset = 0

    pages = 0

    progress = st.progress(0)

    status = st.empty()

    with requests.Session() as session:

        while True:

            if page_limit > 0 and pages >= page_limit:
                break

            payload = {

                "apiName": None,

                "count": page_size,

                "country": country,

                "currentFilters": filters,

                "offset": offset,

                "sortColumn": None,

                "sortDirection": None,

                "viewName": None
            }

            response = session.post(
                url,
                headers=headers,
                json=payload,
                timeout=120
            )

            response.raise_for_status()

            data = response.json()

            if isinstance(data, list):

                items = data

            elif isinstance(data, dict):

                items = (
                    data.get("items")
                    or data.get("data")
                    or data.get("results")
                    or []
                )

            else:

                items = []

            if not items:
                break

            all_records.extend(items)

            pages += 1

            status.text(
                f"Page {pages:,} | "
                f"Downloaded {len(all_records):,} rows"
            )

            progress.progress(
                min(
                    0.99,
                    pages / max(page_limit, pages + 1)
                )
            )

            if len(items) < page_size:
                break

            offset += page_size

            time.sleep(delay)

    progress.progress(1.0)

    status.success(
        f"Completed! Downloaded "
        f"{len(all_records):,} rows"
    )

    return pd.DataFrame(all_records)


# ==========================================================
# SEARCH
# ==========================================================

def global_search(df, search_term):

    if not search_term:
        return df

    mask = (
        df.astype(str)
        .agg(" ".join, axis=1)
        .str.contains(
            search_term,
            case=False,
            na=False,
            regex=False
        )
    )

    return df.loc[mask]


# ==========================================================
# EXCEL DOWNLOAD
# ==========================================================

def create_excel_download(df, filename):

    if df.empty:
        return

    buffer = BytesIO()

    with pd.ExcelWriter(
        buffer,
        engine="openpyxl"
    ) as writer:

        df.to_excel(
            writer,
            index=False
        )

    st.download_button(
        "📥 Download Excel",
        data=buffer.getvalue(),
        file_name=filename,
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        )
    )


# ==========================================================
# NAVIGATION
# ==========================================================

active_tab = st.segmented_control(
    "Navigation Tabs",
    [
        "Material Overview",
        "MRP Review"
    ],
    default="Material Overview"
)

cfg = CONFIG[active_tab]

st.title(cfg["title"])


# ==========================================================
# INTERNAL API PARAMETERS
# ==========================================================

# These parameters are configured internally.
# They are not displayed in the sidebar.

api_url = cfg["endpoint"]

origin_url = ORIGIN_URL

country = COUNTRY


# ==========================================================
# SIDEBAR
# ==========================================================

with st.sidebar:

    st.header("Refresh Data")

    # Bearer Token
    auth_token = st.text_input(
        "Bearer Token",
        type="password",
        key="auth_token",
        help="Required only when fetching fresh data."
    )

    # Apply Default Filter
    apply_filter = st.checkbox(
        "Apply Default Filter",
        value=False,
        key=f"filter_{active_tab}"
    )

    # Rows per API Call
    batch_size = st.number_input(
        "Rows per Call",
        min_value=100,
        max_value=1000000,
        value=1000,
        step=100,
        key=f"batch_{active_tab}"
    )

    # Maximum Pages
    max_pages = st.number_input(
        "Max Pages (0 = All)",
        min_value=0,
        max_value=100000,
        value=0,
        step=1,
        key=f"pages_{active_tab}"
    )

    # Delay Between Calls
    delay_sec = st.slider(
        "Delay Between Calls (sec)",
        min_value=0.0,
        max_value=2.0,
        value=0.2,
        step=0.1,
        key=f"delay_{active_tab}"
    )

    # Refresh Button
    refresh_data = st.button(
        cfg["button"],
        type="primary",
        use_container_width=True,
        key=f"refresh_{active_tab}"
    )


# ==========================================================
# REFRESH DATABASE
# ==========================================================

if refresh_data:

    if not auth_token.strip():

        st.error(
            "Please provide a valid Bearer Token."
        )

    else:

        filters = []

        if apply_filter:

            filters = [
                cfg["default_filter"]
            ]

        headers = build_headers(
            token=auth_token,
            origin=origin_url
        )

        try:

            fresh_df = fetch_paginated_data(
                url=api_url,
                headers=headers,
                country=country,
                filters=filters,
                page_size=int(batch_size),
                page_limit=int(max_pages),
                delay=delay_sec,
                title=active_tab
            )

            if fresh_df.empty:

                st.warning(
                    "No records returned. "
                    "Existing database preserved."
                )

            else:

                save_to_database(
                    fresh_df,
                    cfg["table"]
                )

                # Clear cached database data
                load_from_database.clear()

                st.success(
                    f"{len(fresh_df):,} rows stored "
                    f"in the SQLite database."
                )

        except requests.exceptions.HTTPError as e:

            status_code = (
                e.response.status_code
                if e.response is not None
                else None
            )

            if status_code in (401, 403):

                st.error(
                    "Authentication or authorization failed. "
                    "Please check your Bearer Token."
                )

            else:

                st.error(
                    f"API request failed: {e}"
                )

        except Exception as e:

            st.error(
                f"Error refreshing data: {e}"
            )


# ==========================================================
# LOAD DATA FROM DATABASE
# ==========================================================

df = load_from_database(
    cfg["table"]
)


# ==========================================================
# DISPLAY DATA
# ==========================================================

if not df.empty:

    st.success(
        f"{len(df):,} rows loaded "
        f"from the local SQLite database."
    )

    # ------------------------------------------------------
    # SEARCH
    # ------------------------------------------------------

    search_term = st.text_input(
        "Search All Columns",
        placeholder=(
            "Search by material number, description, "
            "plant, planned order..."
        ),
        key=f"search_{active_tab}"
    )

    filtered_df = global_search(
        df,
        search_term
    )

    # ------------------------------------------------------
    # METRICS
    # ------------------------------------------------------

    col1, col2 = st.columns(2)

    with col1:

        st.metric(
            "Rows",
            f"{len(filtered_df):,}"
        )

    with col2:

        st.metric(
            "Columns",
            len(filtered_df.columns)
        )

    # ------------------------------------------------------
    # EXCEL DOWNLOAD
    # ------------------------------------------------------

    create_excel_download(
        filtered_df,
        f"{cfg['table']}.xlsx"
    )

    # ------------------------------------------------------
    # DATAFRAME
    # ------------------------------------------------------

    st.dataframe(
        filtered_df.head(1000),
        use_container_width=True,
        height=700
    )

    if len(filtered_df) > 1000:

        st.info(
            f"Showing first 1,000 rows of "
            f"{len(filtered_df):,} available rows."
        )

else:

    st.warning(
        "Database is empty. "
        "Run a refresh to load data."
    )
