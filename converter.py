import time
import json
import sqlite3
from io import BytesIO
from pathlib import Path
from datetime import datetime, timezone

import pandas as pd
import requests
import streamlit as st
from sqlalchemy import create_engine, inspect


# ==========================================================
# 1. PAGE CONFIGURATION
# ==========================================================

st.set_page_config(
    page_title="SCEF Data Management",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded"
)


# ==========================================================
# 2. DATABASE CONFIGURATION
# ==========================================================

# Store database in a fixed directory beside this script.
# This prevents database location changes when Streamlit
# is launched from different working directories.

BASE_DIR = Path(__file__).resolve().parent

DATA_DIR = BASE_DIR / "database"

DATA_DIR.mkdir(
    parents=True,
    exist_ok=True
)

DB_FILE = DATA_DIR / "scef_data.db"

engine = create_engine(
    f"sqlite:///{DB_FILE.as_posix()}",
    connect_args={
        "check_same_thread": False,
        "timeout": 30
    }
)


# ==========================================================
# 3. API CONFIGURATION
# ==========================================================

ORIGIN_URL = (
    "https://azrpscefappgwst.scef.iasp.tgscloud.net"
)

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
# 5. DATABASE INITIALIZATION
# ==========================================================

def initialize_database():

    with engine.begin() as conn:

        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS refresh_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_name TEXT NOT NULL,
                refresh_time TEXT NOT NULL,
                total_rows INTEGER NOT NULL,
                country TEXT,
                pages_fetched INTEGER,
                is_complete INTEGER
            )
            """
        )


initialize_database()


# ==========================================================
# 6. DATABASE INFORMATION FUNCTIONS
# ==========================================================

def get_database_size():

    if not DB_FILE.exists():
        return 0.0

    size_bytes = DB_FILE.stat().st_size

    # Include SQLite write-ahead log if present.
    wal_file = Path(str(DB_FILE) + "-wal")

    if wal_file.exists():
        size_bytes += wal_file.stat().st_size

    return size_bytes / (1024 * 1024)


def get_available_tables():

    inspector = inspect(engine)

    return inspector.get_table_names()


def table_exists(table_name):

    return table_name in get_available_tables()


def get_table_count(table_name):

    # Only accept known table names.
    allowed_tables = {
        "material_overview",
        "planned_orders",
        "refresh_history"
    }

    if table_name not in allowed_tables:
        return 0

    if not table_exists(table_name):
        return 0

    with engine.connect() as conn:

        result = conn.exec_driver_sql(
            f'SELECT COUNT(*) FROM "{table_name}"'
        )

        return result.scalar() or 0


def get_database_info():

    tables = get_available_tables()

    records = []

    for table in tables:

        records.append({
            "Table Name": table,
            "Total Records": get_table_count(table)
        })

    return pd.DataFrame(records)


def get_last_refresh(table_name):

    with engine.connect() as conn:

        result = conn.exec_driver_sql(
            """
            SELECT
                refresh_time,
                total_rows
            FROM refresh_history
            WHERE table_name = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (table_name,)
        )

        row = result.fetchone()

    if row:
        return {
            "refresh_time": row[0],
            "total_rows": row[1]
        }

    return None


# ==========================================================
# 7. DATABASE SAVE FUNCTION
# ==========================================================

def save_to_database(
    df,
    table_name,
    country,
    pages_fetched,
    is_complete
):

    if df.empty:
        raise ValueError(
            "The API returned no records. "
            "Existing database information was preserved."
        )

    # Convert nested API values into JSON strings.
    # SQLite cannot directly store Python lists/dictionaries.

    clean_df = df.copy()

    for col in clean_df.columns:

        clean_df[col] = clean_df[col].map(
            lambda value: json.dumps(value)
            if isinstance(value, (dict, list))
            else value
        )

    refresh_time = datetime.now(
        timezone.utc
    ).isoformat(timespec="seconds")

    # Save the dataset and refresh log in one transaction.
    # If either operation fails, the transaction rolls back.

    with engine.begin() as conn:

        clean_df.to_sql(
            table_name,
            conn,
            if_exists="replace",
            index=False,
            chunksize=5000
        )

        conn.exec_driver_sql(
            """
            INSERT INTO refresh_history (
                table_name,
                refresh_time,
                total_rows,
                country,
                pages_fetched,
                is_complete
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                table_name,
                refresh_time,
                len(clean_df),
                country,
                pages_fetched,
                int(is_complete)
            )
        )


# ==========================================================
# 8. DATABASE LOAD FUNCTION
# ==========================================================

@st.cache_data(show_spinner=False, ttl=300)
def load_from_database(table_name):

    allowed_tables = {
        "material_overview",
        "planned_orders"
    }

    if table_name not in allowed_tables:
        return pd.DataFrame()

    if not table_exists(table_name):
        return pd.DataFrame()

    with engine.connect() as conn:

        return pd.read_sql_query(
            f'SELECT * FROM "{table_name}"',
            conn
        )


# ==========================================================
# 9. API AUTHENTICATION HEADERS
# ==========================================================

def build_headers(
    token,
    origin,
    extra_key=None,
    extra_val=None
):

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

    if extra_key and extra_val:

        headers[extra_key.strip()] = extra_val.strip()

    return headers


# ==========================================================
# 10. API RESPONSE PARSER
# ==========================================================

def extract_items(data):

    if isinstance(data, list):
        return data

    if isinstance(data, dict):

        for key in ["items", "data", "results"]:

            value = data.get(key)

            if isinstance(value, list):
                return value

            if isinstance(value, dict):

                for nested_key in [
                    "items",
                    "results",
                    "records"
                ]:

                    nested = value.get(nested_key)

                    if isinstance(nested, list):
                        return nested

    raise ValueError(
        "Unexpected API response format. "
        "Expected a list of records."
    )


# ==========================================================
# 11. PAGINATED API EXTRACTION
# ==========================================================

def fetch_paginated_data(
    url,
    headers,
    country,
    filters,
    page_size,
    page_limit,
    delay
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

            items = extract_items(data)

            if not items:

                is_complete = True
                break

            if not all(
                isinstance(item, dict)
                for item in items
            ):
                raise ValueError(
                    "API records are not JSON objects."
                )

            all_records.extend(items)

            pages += 1

            status.text(
                f"Page {pages:,} | "
                f"Downloaded {len(all_records):,} records"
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
        f"Extraction completed: "
        f"{len(all_records):,} records."
    )

    return (
        pd.DataFrame(all_records),
        pages,
        is_complete
    )


# ==========================================================
# 12. SEARCH FUNCTION
# ==========================================================

def global_search(df, search_term):

    if not search_term:
        return df

    # Treat the search as literal text, not a regex.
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
# 13. EXCEL EXPORT
# ==========================================================

def create_excel_download(df, filename):

    if df.empty:
        return

    # Excel supports up to 1,048,576 rows per sheet.
    max_rows = 1048575

    if len(df) > max_rows:

        st.warning(
            "The dataset exceeds the Excel sheet limit. "
            "Please apply filters before exporting."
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
        label="📥 Download Excel",
        data=buffer.getvalue(),
        file_name=filename,
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        use_container_width=True
    )


# ==========================================================
# 14. MAIN NAVIGATION
# ==========================================================

st.title("SCEF Data Management Platform")

active_tab = st.segmented_control(
    "Navigation",
    [
        "Material Overview",
        "MRP Review",
        "Database Information"
    ],
    default="Material Overview"
)


# ==========================================================
# 15. SIDEBAR DATABASE STATUS
# ==========================================================

with st.sidebar:

    st.header("Database Status")

    db_size = get_database_size()

    st.metric(
        "Database Size",
        f"{db_size:.2f} MB"
    )

    st.caption(
        f"Database: {DB_FILE.name}"
    )

    st.caption(
        f"Location: {DB_FILE}"
    )

    st.divider()

    st.subheader("Available Tables")

    available_tables = get_available_tables()

    if available_tables:

        for table in available_tables:

            count = get_table_count(table)

            st.write(
                f"**{table}**"
            )

            st.caption(
                f"{count:,} records"
            )

    else:

        st.info("No tables available.")

    st.divider()

    st.success(
        "Saved database records can be viewed "
        "without a Bearer Token."
    )


# ==========================================================
# 16. DATABASE INFORMATION PAGE
# ==========================================================

if active_tab == "Database Information":

    st.header("Database Information")

    db_size = get_database_size()

    tables = get_available_tables()

    col1, col2, col3 = st.columns(3)

    with col1:

        st.metric(
            "Database Size",
            f"{db_size:.2f} MB"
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
            "Total Business Records",
            f"{total_records:,}"
        )

    st.divider()

    st.subheader("Available Tables")

    database_info = get_database_info()

    if not database_info.empty:

        st.dataframe(
            database_info,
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

    st.subheader("Database Refresh History")

    if table_exists("refresh_history"):

        with engine.connect() as conn:

            history_df = pd.read_sql_query(
                """
                SELECT
                    table_name AS "Table",
                    refresh_time AS "Refresh Date (UTC)",
                    total_rows AS "Total Records",
                    country AS "Country",
                    pages_fetched AS "Pages",
                    is_complete AS "Complete Extraction"
                FROM refresh_history
                ORDER BY id DESC
                LIMIT 100
                """,
                conn
            )

        if not history_df.empty:

            st.dataframe(
                history_df,
                use_container_width=True,
                hide_index=True
            )

        else:

            st.info(
                "No refresh history available."
            )

    st.divider()

    st.subheader("Inspect Saved Table")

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
            "Select Database Table",
            business_tables
        )

        preview_limit = st.number_input(
            "Preview Rows",
            min_value=10,
            max_value=5000,
            value=100,
            step=100
        )

        with engine.connect() as conn:

            preview_df = pd.read_sql_query(
                f'SELECT * FROM "{selected_table}" '
                f'LIMIT {int(preview_limit)}',
                conn
            )

        st.dataframe(
            preview_df,
            use_container_width=True,
            hide_index=True
        )

    else:

        st.info(
            "Refresh Material Overview or MRP Review "
            "to create the corresponding database tables."
        )


# ==========================================================
# 17. MATERIAL OVERVIEW / MRP REVIEW
# ==========================================================

else:

    cfg = CONFIG[active_tab]

    st.header(cfg["title"])

    # ------------------------------------------------------
    # LOAD SAVED DATABASE FIRST
    # ------------------------------------------------------

    # This operation does not require authentication.
    # It reads directly from the local SQLite database.

    df = load_from_database(
        cfg["table"]
    )

    # ------------------------------------------------------
    # DATABASE REFRESH CONTROLS
    # ------------------------------------------------------

    with st.sidebar:

        st.header("SCEF API Refresh")

        st.caption(
            "Authentication is required only when "
            "downloading fresh data from SCEF."
        )

        with st.expander(
            "API Configuration",
            expanded=False
        ):

            api_url = st.text_input(
                "API Endpoint",
                value=cfg["endpoint"],
                key=f"api_{active_tab}"
            )

            origin_url = st.text_input(
                "Origin URL",
                value=ORIGIN_URL,
                key=f"origin_{active_tab}"
            )

            auth_token = st.text_input(
                "Bearer Token",
                type="password",
                key="auth_token"
            )

            extra_header_name = st.text_input(
                "Extra Header Name (Optional)",
                key=f"header_name_{active_tab}"
            )

            extra_header_val = st.text_input(
                "Extra Header Value (Optional)",
                type="password",
                key=f"header_value_{active_tab}"
            )

            country = st.text_input(
                "Country",
                value="Angola",
                key=f"country_{active_tab}"
            )

            apply_filter = st.checkbox(
                "Apply Default API Filter",
                value=False,
                key=f"filter_{active_tab}"
            )

            batch_size = st.number_input(
                "Rows per API Call",
                min_value=100,
                max_value=50000,
                value=1000,
                step=100,
                key=f"batch_{active_tab}"
            )

            max_pages = st.number_input(
                "Maximum Pages (0 = All)",
                min_value=0,
                max_value=100000,
                value=0,
                step=1,
                key=f"pages_{active_tab}"
            )

            delay_sec = st.slider(
                "Delay Between Calls (seconds)",
                min_value=0.0,
                max_value=2.0,
                value=0.2,
                step=0.1,
                key=f"delay_{active_tab}"
            )

            allow_partial = st.checkbox(
                "Allow partial extraction to replace saved data",
                value=False,
                help=(
                    "Leave disabled to protect the database "
                    "from being replaced by a limited-page "
                    "or incomplete extraction."
                ),
                key=f"partial_{active_tab}"
            )

        refresh_data = st.button(
            cfg["button"],
            type="primary",
            use_container_width=True,
            key=f"refresh_{active_tab}"
        )

    # ------------------------------------------------------
    # REFRESH DATABASE ONLY WHEN REQUESTED
    # ------------------------------------------------------

    if refresh_data:

        if not auth_token.strip():

            st.error(
                "Please provide a valid Bearer Token "
                "to refresh the database."
            )

        elif not api_url.strip():

            st.error(
                "Please provide a valid API endpoint."
            )

        else:

            filters = []

            if apply_filter:

                filters = [
                    cfg["default_filter"]
                ]

            headers = build_headers(
                token=auth_token,
                origin=origin_url,
                extra_key=extra_header_name,
                extra_val=extra_header_val
            )

            try:

                fresh_df, pages_fetched, is_complete = (
                    fetch_paginated_data(
                        url=api_url,
                        headers=headers,
                        country=country,
                        filters=filters,
                        page_size=int(batch_size),
                        page_limit=int(max_pages),
                        delay=delay_sec
                    )
                )

                if fresh_df.empty:

                    st.warning(
                        "No records returned. "
                        "Existing database preserved."
                    )

                elif not is_complete and not allow_partial:

                    st.warning(
                        f"Downloaded {len(fresh_df):,} rows, "
                        "but extraction is incomplete. "
                        "Existing database was preserved. "
                        "Set Maximum Pages to 0 for a "
                        "full extraction."
                    )

                else:

                    save_to_database(
                        df=fresh_df,
                        table_name=cfg["table"],
                        country=country,
                        pages_fetched=pages_fetched,
                        is_complete=is_complete
                    )

                    # Invalidate cached database data.
                    load_from_database.clear()

                    st.success(
                        f"{len(fresh_df):,} records "
                        "successfully saved to SQLite."
                    )

                    # Reload saved records immediately.
                    df = load_from_database(
                        cfg["table"]
                    )

            except requests.exceptions.HTTPError as e:

                status_code = (
                    e.response.status_code
                    if e.response is not None
                    else None
                )

                if status_code in (401, 403):

                    st.error(
                        "API authentication or authorization "
                        "failed. Check your Bearer Token "
                        "and API access."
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

    # ------------------------------------------------------
    # DISPLAY SAVED DATA
    # ------------------------------------------------------

    if not df.empty:

        st.success(
            "Data loaded successfully from SQLite. "
            "No Bearer Token required."
        )

        last_refresh = get_last_refresh(
            cfg["table"]
        )

        if last_refresh:

            st.caption(
                "Last successful database refresh (UTC): "
                f"{last_refresh['refresh_time']}"
            )

        # --------------------------------------------------
        # FILTER CONTROLS
        # --------------------------------------------------

        col_search, col_filter = st.columns([3, 1])

        with col_search:

            search_term = st.text_input(
                "Search All Columns",
                placeholder=(
                    "Enter material number, description, "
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

                    selected_rec = st.selectbox(
                        "Recommendation",
                        ["All"] + sorted(options),
                        key="recommendation_filter"
                    )

                    if selected_rec != "All":

                        filtered_df = filtered_df[
                            filtered_df[rec_col].astype(str)
                            == selected_rec
                        ]

            else:

                st.caption(
                    "Material Overview"
                )

        # --------------------------------------------------
        # GLOBAL SEARCH
        # --------------------------------------------------

        filtered_df = global_search(
            filtered_df,
            search_term
        )

        # --------------------------------------------------
        # KPI CARDS
        # --------------------------------------------------

        total_records = len(df)

        filtered_records = len(filtered_df)

        total_columns = len(filtered_df.columns)

        col1, col2, col3 = st.columns(3)

        with col1:

            st.metric(
                "Total Saved Records",
                f"{total_records:,}"
            )

        with col2:

            st.metric(
                "Filtered Records",
                f"{filtered_records:,}"
            )

        with col3:

            st.metric(
                "Total Columns",
                f"{total_columns:,}"
            )

        st.divider()

        # --------------------------------------------------
        # DATA PREVIEW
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

        if filtered_records > display_limit:

            st.info(
                f"Showing the first {display_limit:,} "
                f"of {filtered_records:,} matching records."
            )

        # --------------------------------------------------
        # EXCEL EXPORT
        # --------------------------------------------------

        st.divider()

        st.subheader("Export Database Records")

        create_excel_download(
            filtered_df,
            f"{cfg['table']}.xlsx"
        )

    else:

        st.warning(
            "No saved records found for this dataset."
        )

        st.info(
            "Use the API Refresh section in the sidebar "
            "to download and save data for the first time. "
            "After saving, the data can be viewed without "
            "a Bearer Token."
        )
