import os
import re
import csv
import json
import time
import tempfile
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

import pandas as pd
import requests
import streamlit as st

from sqlalchemy import create_engine, text, inspect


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

# Keep the existing SQLite database location.
# This preserves compatibility with your current application.

DB_FILE = "scef_data.db"

engine = create_engine(
    f"sqlite:///{DB_FILE}",
    connect_args={
        "timeout": 60,
        "check_same_thread": False
    },
    pool_pre_ping=True
)

# Number of records displayed per page.
PAGE_SIZE = 1000

# Number of records written per SQLite batch.
DB_BATCH_SIZE = 2000

# Number of records processed per CSV export batch.
CSV_BATCH_SIZE = 5000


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
# 5. DATABASE UTILITY FUNCTIONS
# ==========================================================

def validate_table_name(table_name):

    allowed_tables = {
        "material_overview",
        "planned_orders"
    }

    if table_name not in allowed_tables:
        raise ValueError(
            f"Invalid database table: {table_name}"
        )

    return table_name


def quote_identifier(identifier):

    return '"' + identifier.replace('"', '""') + '"'


def table_exists(table_name):

    validate_table_name(table_name)

    return inspect(engine).has_table(table_name)


def get_table_columns(table_name):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return []

    inspector = inspect(engine)

    columns = inspector.get_columns(table_name)

    return [
        col["name"]
        for col in columns
    ]


def get_database_size():

    if not os.path.exists(DB_FILE):
        return 0.0

    size_bytes = os.path.getsize(DB_FILE)

    # Include SQLite WAL file if present.
    wal_file = DB_FILE + "-wal"

    if os.path.exists(wal_file):
        size_bytes += os.path.getsize(wal_file)

    return size_bytes / (1024 * 1024)


# ==========================================================
# 6. DATABASE REFRESH HISTORY
# ==========================================================

def initialize_database():

    with engine.begin() as conn:

        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS refresh_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_name TEXT,
                refresh_time TEXT,
                total_records INTEGER,
                pages_fetched INTEGER,
                extraction_complete INTEGER
            )
            """
        )


initialize_database()


def get_last_refresh(table_name):

    validate_table_name(table_name)

    query = text(
        """
        SELECT
            refresh_time,
            total_records
        FROM refresh_history
        WHERE table_name = :table_name
        ORDER BY id DESC
        LIMIT 1
        """
    )

    with engine.connect() as conn:

        result = conn.execute(
            query,
            {"table_name": table_name}
        ).fetchone()

    return result


# ==========================================================
# 7. SQL FILTERING
# ==========================================================

def build_sql_filter(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(table_name)

    columns = get_table_columns(table_name)

    conditions = []

    params = {}

    # ------------------------------------------------------
    # GLOBAL SEARCH ACROSS ALL COLUMNS
    # ------------------------------------------------------

    if search_term and search_term.strip():

        search_conditions = []

        # Escape SQL LIKE wildcard characters so
        # user input is treated as literal text.
        escaped_search = (
            search_term.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )

        for col in columns:

            quoted_col = quote_identifier(col)

            search_conditions.append(
                f"CAST({quoted_col} AS TEXT) "
                "LIKE :search COLLATE NOCASE "
                "ESCAPE '\\'"
            )

        if search_conditions:

            conditions.append(
                "(" + " OR ".join(search_conditions) + ")"
            )

            params["search"] = (
                f"%{escaped_search}%"
            )

    # ------------------------------------------------------
    # MRP RECOMMENDATION FILTER
    # ------------------------------------------------------

    if recommendation != "All":

        rec_cols = [
            col
            for col in columns
            if "recommend" in col.lower()
        ]

        if rec_cols:

            rec_col = quote_identifier(rec_cols[0])

            conditions.append(
                f"CAST({rec_col} AS TEXT) = :recommendation"
            )

            params["recommendation"] = recommendation

    # ------------------------------------------------------
    # BUILD WHERE CLAUSE
    # ------------------------------------------------------

    where_clause = ""

    if conditions:

        where_clause = (
            " WHERE " + " AND ".join(conditions)
        )

    return where_clause, params


# ==========================================================
# 8. COUNT DATABASE RECORDS
# ==========================================================

def count_database_records(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return 0

    where_clause, params = build_sql_filter(
        table_name,
        search_term,
        recommendation
    )

    query = text(
        f"""
        SELECT COUNT(*)
        FROM {quote_identifier(table_name)}
        {where_clause}
        """
    )

    with engine.connect() as conn:

        result = conn.execute(
            query,
            params
        ).scalar()

    return int(result or 0)


# ==========================================================
# 9. SQL PAGINATION
# ==========================================================

def load_database_page(
    table_name,
    page_number=1,
    page_size=1000,
    search_term="",
    recommendation="All"
):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return pd.DataFrame()

    page_number = max(1, int(page_number))

    page_size = max(1, min(int(page_size), 5000))

    offset = (page_number - 1) * page_size

    where_clause, params = build_sql_filter(
        table_name,
        search_term,
        recommendation
    )

    params["limit"] = page_size
    params["offset"] = offset

    query = text(
        f"""
        SELECT *
        FROM {quote_identifier(table_name)}
        {where_clause}
        ORDER BY rowid
        LIMIT :limit
        OFFSET :offset
        """
    )

    with engine.connect() as conn:

        df = pd.read_sql_query(
            query,
            conn,
            params=params
        )

    return df


# ==========================================================
# 10. MRP RECOMMENDATION OPTIONS
# ==========================================================

def get_recommendation_options(table_name):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return ["All"]

    columns = get_table_columns(table_name)

    rec_cols = [
        col
        for col in columns
        if "recommend" in col.lower()
    ]

    if not rec_cols:
        return ["All"]

    rec_col = quote_identifier(rec_cols[0])

    query = text(
        f"""
        SELECT DISTINCT
            CAST({rec_col} AS TEXT) AS recommendation
        FROM {quote_identifier(table_name)}
        WHERE {rec_col} IS NOT NULL
        ORDER BY recommendation
        """
    )

    with engine.connect() as conn:

        rows = conn.execute(query).fetchall()

    options = [
        row[0]
        for row in rows
        if row[0] is not None
    ]

    return ["All"] + options


# ==========================================================
# 11. API AUTHENTICATION
# ==========================================================

def build_headers(token, origin):

    origin = origin.strip().rstrip("/")

    return {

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


# ==========================================================
# 12. API RESPONSE PARSER
# ==========================================================

def extract_api_items(data):

    if isinstance(data, list):
        return data

    if isinstance(data, dict):

        for key in [
            "items",
            "data",
            "results"
        ]:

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
        "Unexpected API response format."
    )


# ==========================================================
# 13. CONVERT API RECORDS FOR SQLITE
# ==========================================================

def normalize_api_batch(items):

    df = pd.DataFrame(items)

    if df.empty:
        return df

    for col in df.columns:

        df[col] = df[col].map(
            lambda value: json.dumps(value)
            if isinstance(value, (dict, list))
            else value
        )

    return df


# ==========================================================
# 14. BATCH API EXTRACTION TO SQLITE
# ==========================================================

def fetch_and_save_to_sqlite(
    url,
    headers,
    country,
    filters,
    page_size,
    page_limit,
    delay,
    table_name
):

    validate_table_name(table_name)

    # Use a staging table to protect existing data.
    # Each refresh gets its own temporary table name.
    import uuid

    staging_table = (
        f"_staging_{table_name}_"
        f"{uuid.uuid4().hex[:12]}"
    )

    offset = 0

    pages = 0

    total_records = 0

    first_batch = True

    extraction_complete = False

    progress = st.progress(0)

    status = st.empty()

    try:

        with requests.Session() as session:

            while True:

                if page_limit > 0 and pages >= page_limit:
                    break

                payload = {

                    "apiName": None,

                    "count": int(page_size),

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

                items = extract_api_items(data)

                if not items:

                    extraction_complete = True
                    break

                if not all(
                    isinstance(item, dict)
                    for item in items
                ):

                    raise ValueError(
                        "API returned invalid records."
                    )

                # ------------------------------------------
                # CONVERT ONLY CURRENT API PAGE
                # ------------------------------------------

                batch_df = normalize_api_batch(items)

                # ------------------------------------------
                # WRITE CURRENT PAGE DIRECTLY TO SQLITE
                # ------------------------------------------

                with engine.begin() as conn:

                    batch_df.to_sql(
                        staging_table,
                        conn,
                        if_exists=(
                            "replace"
                            if first_batch
                            else "append"
                        ),
                        index=False,
                        chunksize=DB_BATCH_SIZE
                    )

                first_batch = False

                batch_count = len(batch_df)

                total_records += batch_count

                pages += 1

                # Release the current batch.
                del batch_df

                status.text(
                    f"Page {pages:,} | "
                    f"Saved {total_records:,} records "
                    "to temporary SQLite storage"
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

                    extraction_complete = True
                    break

                offset += len(items)

                del items
                del data
                del response

                if delay > 0:
                    time.sleep(delay)

        # --------------------------------------------------
        # PROTECT EXISTING DATABASE
        # --------------------------------------------------

        if total_records == 0:

            raise ValueError(
                "API returned zero records. "
                "Existing database preserved."
            )

        if not extraction_complete:

            raise ValueError(
                f"Extraction stopped after {pages:,} pages. "
                "Existing database preserved. "
                "Set Max Pages to 0 for a complete refresh."
            )

        # --------------------------------------------------
        # REPLACE OLD TABLE ONLY AFTER SUCCESS
        # --------------------------------------------------

        with engine.begin() as conn:

            conn.exec_driver_sql(
                f"""
                DROP TABLE IF EXISTS
                {quote_identifier(table_name)}
                """
            )

            conn.exec_driver_sql(
                f"""
                ALTER TABLE
                {quote_identifier(staging_table)}
                RENAME TO
                {quote_identifier(table_name)}
                """
            )

            conn.execute(
                text(
                    """
                    INSERT INTO refresh_history (
                        table_name,
                        refresh_time,
                        total_records,
                        pages_fetched,
                        extraction_complete
                    )
                    VALUES (
                        :table_name,
                        :refresh_time,
                        :total_records,
                        :pages_fetched,
                        :extraction_complete
                    )
                    """
                ),
                {
                    "table_name": table_name,
                    "refresh_time": datetime.now(
                        timezone.utc
                    ).isoformat(),
                    "total_records": total_records,
                    "pages_fetched": pages,
                    "extraction_complete": 1
                }
            )

        progress.progress(1.0)

        status.success(
            f"Completed! {total_records:,} records "
            "saved successfully."
        )

        return total_records

    except Exception:

        # Remove temporary table if extraction fails.
        with engine.begin() as conn:

            conn.exec_driver_sql(
                f"""
                DROP TABLE IF EXISTS
                {quote_identifier(staging_table)}
                """
            )

        raise


# ==========================================================
# 15. CSV EXPORT IN BATCHES
# ==========================================================

def export_database_to_csv(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return None

    where_clause, params = build_sql_filter(
        table_name,
        search_term,
        recommendation
    )

    # Use a temporary file instead of BytesIO.
    # This avoids storing the entire CSV in RAM.

    temp_file = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8-sig",
        newline="",
        suffix=".csv",
        delete=False
    )

    temp_path = temp_file.name

    try:

        query = text(
            f"""
            SELECT *
            FROM {quote_identifier(table_name)}
            {where_clause}
            ORDER BY rowid
            """
        )

        with engine.connect() as conn:

            result = conn.execution_options(
                stream_results=True
            ).execute(
                query,
                params
            )

            writer = csv.writer(temp_file)

            writer.writerow(
                result.keys()
            )

            while True:

                rows = result.fetchmany(
                    CSV_BATCH_SIZE
                )

                if not rows:
                    break

                writer.writerows(rows)

        temp_file.close()

        return temp_path

    except Exception:

        temp_file.close()

        if os.path.exists(temp_path):
            os.remove(temp_path)

        raise


# ==========================================================
# 16. STREAMLIT NAVIGATION
# ==========================================================

active_tab = st.segmented_control(
    "Navigation Tabs",
    [
        "Material Overview",
        "MRP Review"
    ],
    default="Material Overview"
)

if active_tab is None:
    active_tab = "Material Overview"

cfg = CONFIG[active_tab]

st.title(cfg["title"])


# ==========================================================
# 17. INTERNAL API PARAMETERS
# ==========================================================

# Hidden from the sidebar.

api_url = cfg["endpoint"]

origin_url = ORIGIN_URL

country = COUNTRY

table_name = cfg["table"]


# ==========================================================
# 18. SIDEBAR
# ==========================================================

with st.sidebar:

    st.header("Refresh Data")

    auth_token = st.text_input(
        "Bearer Token",
        type="password",
        key="auth_token",
        help=(
            "Required only when fetching fresh data. "
            "Saved records do not require authentication."
        )
    )

    apply_filter = st.checkbox(
        "Apply Default Filter",
        value=False,
        key=f"filter_{active_tab}"
    )

    # Limit API batch size to reduce memory pressure.
    batch_size = st.number_input(
        "Rows per API Call",
        min_value=100,
        max_value=100000,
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

    st.divider()

    st.subheader("Database Information")

    st.metric(
        "Database Size",
        f"{get_database_size():.2f} MB"
    )

    st.caption(
        f"Database: {DB_FILE}"
    )

    st.caption(
        "Saved records are available without "
        "a Bearer Token."
    )


# ==========================================================
# 19. REFRESH DATABASE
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

            with st.spinner(
                "Extracting and saving SCEF records..."
            ):

                total_saved = fetch_and_save_to_sqlite(
                    url=api_url,
                    headers=headers,
                    country=country,
                    filters=filters,
                    page_size=int(batch_size),
                    page_limit=int(max_pages),
                    delay=delay_sec,
                    table_name=table_name
                )

            st.success(
                f"{total_saved:,} records successfully "
                "saved to SQLite."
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

            st.info(
                "Previously saved database records "
                "have been preserved."
            )


# ==========================================================
# 20. DATABASE RECORD COUNT
# ==========================================================

if table_exists(table_name):

    total_records = count_database_records(
        table_name
    )

    st.success(
        f"{total_records:,} records available "
        "in the SQLite database."
    )

    last_refresh = get_last_refresh(
        table_name
    )

    if last_refresh:

        st.caption(
            "Last successful refresh (UTC): "
            f"{last_refresh[0]}"
        )

    # ======================================================
    # 21. SEARCH AND FILTER
    # ======================================================

    st.subheader("Search Database")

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

    recommendation = "All"

    with col_filter:

        if active_tab == "MRP Review":

            options = get_recommendation_options(
                table_name
            )

            recommendation = st.selectbox(
                "Recommendation",
                options,
                key=f"recommendation_{active_tab}"
            )

    # ======================================================
    # 22. FILTERED RECORD COUNT
    # ======================================================

    filtered_count = count_database_records(
        table_name,
        search_term,
        recommendation
    )

    columns = get_table_columns(
        table_name
    )

    # ======================================================
    # 23. KPI METRICS
    # ======================================================

    col1, col2, col3 = st.columns(3)

    with col1:

        st.metric(
            "Total Records",
            f"{total_records:,}"
        )

    with col2:

        st.metric(
            "Filtered Records",
            f"{filtered_count:,}"
        )

    with col3:

        st.metric(
            "Total Columns",
            len(columns)
        )

    st.divider()

    # ======================================================
    # 24. SQL PAGINATION
    # ======================================================

    st.subheader("Database Records")

    total_pages = max(
        1,
        (filtered_count + PAGE_SIZE - 1) // PAGE_SIZE
    )

    page_key = f"page_{active_tab}"

    # Reset pagination when filters change.
    filter_key = f"last_filter_{active_tab}"

    current_filter = (
        search_term,
        recommendation
    )

    if st.session_state.get(filter_key) != current_filter:

        st.session_state[filter_key] = current_filter

        st.session_state[page_key] = 1

    if page_key not in st.session_state:

        st.session_state[page_key] = 1

    # Clamp page number if result count decreases.
    if st.session_state[page_key] > total_pages:

        st.session_state[page_key] = total_pages

    page_number = st.number_input(
        "Page Number",
        min_value=1,
        max_value=total_pages,
        step=1,
        key=page_key
    )

    # Retrieve only 1,000 records from SQLite.
    page_df = load_database_page(
        table_name=table_name,
        page_number=page_number,
        page_size=PAGE_SIZE,
        search_term=search_term,
        recommendation=recommendation
    )

    st.caption(
        f"Page {page_number:,} of {total_pages:,} | "
        f"{filtered_count:,} matching records"
    )

    st.dataframe(
        page_df,
        use_container_width=True,
        height=650,
        hide_index=True
    )

    # ======================================================
    # 25. CSV EXPORT
    # ======================================================

    st.divider()

    st.subheader("Export Database Records")

    st.caption(
        "CSV export processes the database in batches "
        "without loading all records into a DataFrame."
    )

    export_key = f"export_path_{active_tab}"

    if st.button(
        "Prepare Filtered CSV",
        key=f"prepare_csv_{active_tab}"
    ):

        try:

            with st.spinner(
                "Preparing CSV export..."
            ):

                csv_path = export_database_to_csv(
                    table_name=table_name,
                    search_term=search_term,
                    recommendation=recommendation
                )

            # Remove previous temporary export.
            old_path = st.session_state.get(export_key)

            if (
                old_path
                and old_path != csv_path
                and os.path.exists(old_path)
            ):
                os.remove(old_path)

            st.session_state[export_key] = csv_path

            st.session_state[
                f"export_filter_{active_tab}"
            ] = (
                search_term,
                recommendation
            )

            st.success(
                "CSV export prepared successfully."
            )

        except Exception as e:

            st.error(
                f"CSV export failed: {e}"
            )

    csv_path = st.session_state.get(export_key)

    export_filter = st.session_state.get(
        f"export_filter_{active_tab}"
    )

    if (
        csv_path
        and os.path.exists(csv_path)
        and export_filter == (
            search_term,
            recommendation
        )
    ):

        # Streamlit's download button accepts file data.
        # Reading a very large CSV into bytes would increase
        # memory usage, so offer the prepared file through
        # a file-backed download where supported.

        st.caption(
            f"Prepared CSV size: "
            f"{os.path.getsize(csv_path) / (1024 * 1024):.2f} MB"
        )

        st.info(
            "The CSV has been generated on the server. "
            "For very large exports, use a server-side "
            "download endpoint or retrieve the file "
            "from the server's temporary directory."
        )

        # Limit in-app downloads to 20 MB to avoid
        # Streamlit download memory pressure.
        if os.path.getsize(csv_path) <= 20 * 1024 * 1024:

            with open(csv_path, "rb") as csv_file:

                st.download_button(
                    "📥 Download Filtered CSV",
                    data=csv_file.read(),
                    file_name=f"{table_name}.csv",
                    mime="text/csv",
                    use_container_width=True,
                    key=f"download_csv_{active_tab}"
                )

        else:

            st.warning(
                "The CSV exceeds the 20 MB in-app "
                "download threshold. It remains saved "
                "on the server for retrieval."
            )

else:

    st.warning(
        "No saved database records found."
    )

    st.info(
        "Enter your Bearer Token in the sidebar "
        "and refresh the dataset. "
        "After extraction, saved records will be "
        "available without a Bearer Token."
    )
