import time
from io import BytesIO
from pathlib import Path

import pandas as pd
import requests
import streamlit as st
from sqlalchemy import create_engine, inspect


# ==========================================================
# 1. PAGE CONFIGURATION
# ==========================================================

st.set_page_config(
    page_title="SCEF Extractor",
    page_icon="📊",
    layout="wide"
)


# ==========================================================
# 2. DATABASE CONFIGURATION
# ==========================================================

# Store database in a persistent local directory.
BASE_DIR = Path(__file__).resolve().parent

DATA_DIR = BASE_DIR / "database"

DATA_DIR.mkdir(
    parents=True,
    exist_ok=True
)

DB_FILE = DATA_DIR / "scef_data.db"

engine = create_engine(
    f"sqlite:///{DB_FILE.as_posix()}",
    connect_args={"timeout": 30}
)


# ==========================================================
# 3. API CONFIGURATION
# ==========================================================

ORIGIN_URL = (
    "https://azrpscefappgwst.scef.iasp.tgscloud.net"
)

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
# 4. SESSION STATE
# ==========================================================

if "auth_token" not in st.session_state:
    st.session_state.auth_token = ""


# ==========================================================
# 5. DATABASE FUNCTIONS
# ==========================================================

def save_to_database(df, table_name):

    if df.empty:
        raise ValueError(
            "No records returned. Existing database preserved."
        )

    # Convert nested JSON fields to strings for SQLite.
    clean_df = df.copy()

    for col in clean_df.columns:

        clean_df[col] = clean_df[col].map(
            lambda value: str(value)
            if isinstance(value, (dict, list))
            else value
        )

    with engine.begin() as conn:

        clean_df.to_sql(
            table_name,
            conn,
            if_exists="replace",
            index=False,
            chunksize=5000
        )


@st.cache_data(show_spinner=False, ttl=300)
def load_from_database(table_name):

    if table_name not in {
        "material_overview",
        "planned_orders"
    }:
        return pd.DataFrame()

    if not inspect(engine).has_table(table_name):
        return pd.DataFrame()

    with engine.connect() as conn:

        return pd.read_sql_query(
            f'SELECT * FROM "{table_name}"',
            conn
        )


def get_database_size():

    if DB_FILE.exists():

        size_mb = DB_FILE.stat().st_size / (1024 * 1024)

        return size_mb

    return 0.0


def get_database_tables():

    inspector = inspect(engine)

    tables = inspector.get_table_names()

    return tables


def get_table_count(table_name):

    allowed_tables = {
        "material_overview",
        "planned_orders"
    }

    if table_name not in allowed_tables:
        return 0

    if not inspect(engine).has_table(table_name):
        return 0

    with engine.connect() as conn:

        result = conn.exec_driver_sql(
            f'SELECT COUNT(*) FROM "{table_name}"'
        )

        return result.scalar() or 0


# ==========================================================
# 6. API HEADERS
# ==========================================================

def build_headers(token, origin):

    origin = origin.strip().rstrip("/")

    headers = {

        "Authorization": f"Bearer {token.strip()}",

        "Accept": "application/json, text/plain, */*",

        "Content-Type": "application/json",

        "Origin": origin,

        "Referer": f"{origin}/",

        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    }

    return headers


# ==========================================================
# 7. API PAGINATION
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

    is_complete = False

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

                items = None

                for key in ["items", "data", "results"]:

                    value = data.get(key)

                    if isinstance(value, list):
                        items = value
                        break

                if items is None:
                    raise ValueError(
                        "Unexpected API response structure."
                    )

            else:

                raise ValueError(
                    "Unsupported API response format."
                )

            if not items:

                is_complete = True
                break

            if not all(
                isinstance(item, dict)
                for item in items
            ):

                raise ValueError(
                    "API returned an unexpected record format."
                )

            all_records.extend(items)

            pages += 1

            status.text(
                f"Page {pages:,} | "
                f"Downloaded {len(all_records):,} {title}"
            )

            if page_limit > 0:

                progress_value = min(
                    pages / page_limit,
                    0.99
                )

            else:

                progress_value = min(
                    pages / (pages + 1),
                    0.99
                )

            progress.progress(progress_value)

            if len(items) < page_size:

                is_complete = True
                break

            offset += len(items)

            if delay > 0:
                time.sleep(delay)

    progress.progress(1.0)

    status.success(
        f"Completed! Downloaded "
        f"{len(all_records):,} records."
    )

    return pd.DataFrame(all_records), is_complete


# ==========================================================
# 8. SEARCH FUNCTION
# ==========================================================

def global_search(df, search_term):

    if not search_term:
        return df

    mask = pd.Series(
        False,
        index=df.index
    )

    for col in df.columns:

        mask |= (
            df[col]
            .astype("string")
            .str.contains(
                search_term,
                case=False,
                na=False,
                regex=False
            )
        )

    return df.loc[mask]


# ==========================================================
# 9. EXCEL DOWNLOAD
# ==========================================================

def create_excel_download(df, filename):

    if df.empty:
        return

    if len(df) > 1048575:

        st.warning(
            "Too many rows for a single Excel sheet. "
            "Please filter the data before exporting."
        )

        return

    buffer = BytesIO()

    with pd.ExcelWriter(
        buffer,
        engine="openpyxl"
    ) as writer:

        df.to_excel(
            writer,
            sheet_name="SCEF Data",
            index=False
        )

    st.download_button(
        "📥 Download Excel",
        data=buffer.getvalue(),
        file_name=filename,
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        use_container_width=True
    )


# ==========================================================
# 10. NAVIGATION
# ==========================================================

st.title("SCEF Data Management")

active_tab = st.segmented_control(
    "Navigation Tabs",
    [
        "Material Overview",
        "MRP Review",
        "Database Information"
    ],
    default="Material Overview"
)


# ==========================================================
# 11. DATABASE STATUS SIDEBAR
# ==========================================================

with st.sidebar:

    st.header("Database Status")

    st.metric(
        "Database Size",
        f"{get_database_size():.2f} MB"
    )

    st.caption(
        f"Database: {DB_FILE.name}"
    )

    st.divider()

    st.subheader("Available Tables")

    available_tables = get_database_tables()

    if available_tables:

        for table in available_tables:

            st.write(f"**{table}**")

            if table in {
                "material_overview",
                "planned_orders"
            }:

                st.caption(
                    f"{get_table_count(table):,} records"
                )

    else:

        st.info("No tables available.")

    st.divider()

    st.success(
        "Saved data is accessible without a Bearer Token."
    )


# ==========================================================
# 12. DATABASE INFORMATION PAGE
# ==========================================================

if active_tab == "Database Information":

    st.header("Database Information")

    tables = get_database_tables()

    col1, col2, col3 = st.columns(3)

    with col1:

        st.metric(
            "Database Size",
            f"{get_database_size():.2f} MB"
        )

    with col2:

        st.metric(
            "Available Tables",
            len(tables)
        )

    with col3:

        total_records = sum(
            get_table_count(table)
            for table in [
                "material_overview",
                "planned_orders"
            ]
        )

        st.metric(
            "Total Records",
            f"{total_records:,}"
        )

    st.divider()

    st.subheader("Available Database Tables")

    table_info = []

    for table in tables:

        table_info.append({

            "Table Name": table,

            "Total Records": get_table_count(table)
            if table in {
                "material_overview",
                "planned_orders"
            }
            else None
        })

    if table_info:

        st.dataframe(
            pd.DataFrame(table_info),
            use_container_width=True,
            hide_index=True
        )

    else:

        st.info("No database tables found.")

    st.divider()

    st.subheader("Database Location")

    st.code(
        str(DB_FILE),
        language="text"
    )

    st.divider()

    st.subheader("Preview Saved Data")

    business_tables = [
        table
        for table in [
            "material_overview",
            "planned_orders"
        ]
        if table in tables
    ]

    if business_tables:

        selected_table = st.selectbox(
            "Select Table",
            business_tables
        )

        preview_rows = st.number_input(
            "Rows to Preview",
            min_value=10,
            max_value=5000,
            value=100,
            step=100
        )

        with engine.connect() as conn:

            preview_df = pd.read_sql_query(
                f'SELECT * FROM "{selected_table}" '
                f'LIMIT {int(preview_rows)}',
                conn
            )

        st.dataframe(
            preview_df,
            use_container_width=True,
            hide_index=True
        )

    else:

        st.info(
            "No Material or MRP records saved yet."
        )


# ==========================================================
# 13. MATERIAL OVERVIEW / MRP REVIEW
# ==========================================================

else:

    cfg = CONFIG[active_tab]

    st.header(cfg["title"])

    # ======================================================
    # INTERNAL API PARAMETERS
    # ======================================================

    # These parameters are no longer shown in the sidebar.

    api_url = cfg["endpoint"]

    origin_url = ORIGIN_URL

    country = COUNTRY

    # ======================================================
    # LOAD SAVED DATABASE
    # ======================================================

    # No Bearer Token is required to read saved data.

    df = load_from_database(
        cfg["table"]
    )

    # ======================================================
    # SIDEBAR REFRESH CONTROLS
    # ======================================================

    with st.sidebar:

        st.header("Refresh Data")

        auth_token = st.text_input(
            "Bearer Token",
            type="password",
            key="auth_token",
            help=(
                "Required only when downloading "
                "fresh data from SCEF."
            )
        )

        apply_filter = st.checkbox(
            "Apply Default Filter",
            value=False,
            key=f"filter_{active_tab}"
        )

        batch_size = st.number_input(
            "Rows per Call",
            min_value=100,
            max_value=50000,
            value=1000,
            step=100,
            key=f"batch_{active_tab}"
        )

        max_pages = st.number_input(
            "Max Pages (0 = All)",
            min_value=0,
            max_value=100000,
            value=0,
            step=1,
            key=f"pages_{active_tab}"
        )

        delay_sec = st.slider(
            "Delay Between Calls (sec)",
            min_value=0.0,
            max_value=2.0,
            value=0.2,
            step=0.1,
            key=f"delay_{active_tab}"
        )

        refresh_data = st.button(
            cfg["button"],
            type="primary",
            use_container_width=True,
            key=f"refresh_{active_tab}"
        )

    # ======================================================
    # REFRESH DATABASE
    # ======================================================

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

                fresh_df, is_complete = fetch_paginated_data(
                    url=api_url,
                    headers=headers,
                    country=country,
                    filters=filters,
                    page_size=int(batch_size),
                    page_limit=int(max_pages),
                    delay=delay_sec,
                    title=active_tab.lower()
                )

                if fresh_df.empty:

                    st.warning(
                        "No records returned. "
                        "Existing database preserved."
                    )

                elif not is_complete:

                    st.warning(
                        f"Downloaded {len(fresh_df):,} records, "
                        "but the extraction is incomplete. "
                        "Existing database was preserved. "
                        "Set Max Pages to 0 to retrieve "
                        "all available records."
                    )

                else:

                    save_to_database(
                        fresh_df,
                        cfg["table"]
                    )

                    load_from_database.clear()

                    df = load_from_database(
                        cfg["table"]
                    )

                    st.success(
                        f"{len(fresh_df):,} records "
                        "successfully saved to SQLite."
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
                    f"Refresh failed: {e}"
                )

                st.info(
                    "Previously saved database records "
                    "have been preserved."
                )

    # ======================================================
    # DISPLAY SAVED DATA
    # ======================================================

    if not df.empty:

        st.success(
            f"{len(df):,} records loaded "
            "from the local SQLite database."
        )

        # --------------------------------------------------
        # SEARCH AND FILTER
        # --------------------------------------------------

        col_search, col_filter = st.columns([3, 1])

        with col_search:

            search_term = st.text_input(
                "Search All Columns",
                placeholder=(
                    "Material number, description, "
                    "plant, planned order..."
                ),
                key=f"search_{active_tab}"
            )

        filtered_df = df

        with col_filter:

            if active_tab == "MRP Review":

                rec_cols = [
                    col
                    for col in df.columns
                    if "recommend" in col.lower()
                ]

                if rec_cols:

                    rec_col = rec_cols[0]

                    options = (
                        df[rec_col]
                        .dropna()
                        .astype(str)
                        .unique()
                        .tolist()
                    )

                    recommendation = st.selectbox(
                        "Recommendation",
                        ["All"] + sorted(options),
                        key="recommendation_filter"
                    )

                    if recommendation != "All":

                        filtered_df = filtered_df[
                            filtered_df[rec_col].astype(str)
                            == recommendation
                        ]

        # --------------------------------------------------
        # GLOBAL SEARCH
        # --------------------------------------------------

        filtered_df = global_search(
            filtered_df,
            search_term
        )

        # --------------------------------------------------
        # KPI METRICS
        # --------------------------------------------------

        col1, col2, col3 = st.columns(3)

        with col1:

            st.metric(
                "Total Saved Records",
                f"{len(df):,}"
            )

        with col2:

            st.metric(
                "Filtered Records",
                f"{len(filtered_df):,}"
            )

        with col3:

            st.metric(
                "Total Columns",
                len(filtered_df.columns)
            )

        st.divider()

        # --------------------------------------------------
        # DATA DISPLAY
        # --------------------------------------------------

        st.subheader("Saved Database Records")

        display_limit = st.selectbox(
            "Rows to Display",
            [100, 500, 1000, 5000],
            index=2,
            key=f"display_{active_tab}"
        )

        st.dataframe(
            filtered_df.head(display_limit),
            use_container_width=True,
            height=650,
            hide_index=True
        )

        if len(filtered_df) > display_limit:

            st.info(
                f"Showing first {display_limit:,} "
                f"of {len(filtered_df):,} matching records."
            )

        # --------------------------------------------------
        # EXCEL DOWNLOAD
        # --------------------------------------------------

        st.divider()

        st.subheader("Export Data")

        create_excel_download(
            filtered_df,
            f"{cfg['table']}.xlsx"
        )

    else:

        st.warning(
            "No saved data found for this dataset."
        )

        st.info(
            "Enter your Bearer Token and click Refresh "
            "to download data for the first time. "
            "After saving, the data will be available "
            "without a Bearer Token."
        )
