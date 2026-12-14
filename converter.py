import os
import csv
import json
import time
import uuid
import tempfile
import logging

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

from sqlalchemy import (
    create_engine,
    text,
    inspect
)
from sqlalchemy.engine import URL


# ==========================================================
# 1. PAGE CONFIGURATION
# ==========================================================

st.set_page_config(
    page_title="SCEF Data Extractor",
    page_icon="📊",
    layout="wide"
)

logging.basicConfig(level=logging.INFO)

logger = logging.getLogger("SCEF")


# ==========================================================
# 2. POSTGRESQL DATABASE CONFIGURATION
# ==========================================================

# DATABASE_URL must be configured in Streamlit Secrets.
#
# Example:
#
# DATABASE_URL =
# postgresql+psycopg2://USER:PASSWORD@HOST:5432/DB
#
# Do not hardcode credentials in the application.


if "DATABASE_URL" not in st.secrets:

    st.error(
        "PostgreSQL connection is not configured. "
        "Add DATABASE_URL to Streamlit Secrets."
    )

    st.stop()


DATABASE_URL = st.secrets["DATABASE_URL"]


@st.cache_resource
def get_database_engine():

    return create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=1,
        pool_recycle=1800,
        pool_timeout=30,
        connect_args={
            "connect_timeout": 15
        }
    )


engine = get_database_engine()


# ==========================================================
# 3. PERFORMANCE CONFIGURATION
# ==========================================================

PAGE_SIZE = 1000

DB_BATCH_SIZE = 1000

CSV_BATCH_SIZE = 5000

MAX_EXPORT_MB = 20

MAX_API_BATCH_SIZE = 5000


# ==========================================================
# 4. SCEF API CONFIGURATION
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
# 5. DATABASE CONNECTION TEST
# ==========================================================

def test_database_connection():

    try:

        with engine.connect() as conn:

            conn.execute(
                text("SELECT 1")
            )

        return True, "Connected"

    except Exception as e:

        logger.error(
            "Database connection failed: %s",
            type(e).__name__
        )

        return False, (
            "Unable to connect to PostgreSQL. "
            "Check your database URL, permissions, "
            "SSL settings, and network access."
        )


connected, connection_message = (
    test_database_connection()
)

if not connected:

    st.error(connection_message)

    st.stop()


# ==========================================================
# 6. DATABASE TABLE VALIDATION
# ==========================================================

ALLOWED_TABLES = {
    "material_overview",
    "planned_orders"
}


def validate_table_name(table_name):

    if table_name not in ALLOWED_TABLES:

        raise ValueError(
            f"Invalid database table: {table_name}"
        )

    return table_name


def quote_identifier(identifier):

    return (
        '"'
        + identifier.replace('"', '""')
        + '"'
    )


def table_exists(table_name):

    validate_table_name(table_name)

    return inspect(engine).has_table(
        table_name
    )


def get_table_columns(table_name):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return []

    inspector = inspect(engine)

    return [
        column["name"]
        for column in inspector.get_columns(
            table_name
        )
    ]


# ==========================================================
# 7. INITIALIZE DATABASE
# ==========================================================

def initialize_database():

    with engine.begin() as conn:

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS refresh_history (

                    id BIGSERIAL PRIMARY KEY,

                    table_name TEXT NOT NULL,

                    refresh_time TIMESTAMPTZ NOT NULL,

                    total_records BIGINT NOT NULL,

                    pages_fetched INTEGER NOT NULL,

                    extraction_complete BOOLEAN NOT NULL

                )
                """
            )
        )


try:

    initialize_database()

except Exception:

    st.error(
        "Unable to initialize PostgreSQL tables. "
        "Check CREATE TABLE permissions."
    )

    st.stop()


# ==========================================================
# 8. DATABASE INFORMATION
# ==========================================================

def get_database_size():

    query = text(
        """
        SELECT
            pg_database_size(
                current_database()
            ) / 1048576.0
        """
    )

    with engine.connect() as conn:

        result = conn.execute(
            query
        ).scalar()

    return float(result or 0)


def get_available_tables():

    inspector = inspect(engine)

    return inspector.get_table_names()


def get_database_name():

    with engine.connect() as conn:

        return conn.execute(
            text("SELECT current_database()")
        ).scalar()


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

        return conn.execute(
            query,
            {
                "table_name": table_name
            }
        ).fetchone()


# ==========================================================
# 9. SQL SEARCH AND FILTERING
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
    # GLOBAL SEARCH
    # ------------------------------------------------------

    if search_term and search_term.strip():

        search_conditions = []

        escaped_search = (
            search_term.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )

        for column in columns:

            quoted_column = quote_identifier(
                column
            )

            search_conditions.append(
                f"CAST({quoted_column} AS TEXT) "
                "ILIKE :search ESCAPE '\\'"
            )

        if search_conditions:

            conditions.append(
                "("
                + " OR ".join(search_conditions)
                + ")"
            )

            params["search"] = (
                f"%{escaped_search}%"
            )

    # ------------------------------------------------------
    # RECOMMENDATION FILTER
    # ------------------------------------------------------

    if recommendation != "All":

        recommendation_columns = [
            column
            for column in columns
            if "recommend" in column.lower()
        ]

        if recommendation_columns:

            recommendation_column = (
                quote_identifier(
                    recommendation_columns[0]
                )
            )

            conditions.append(
                f"CAST({recommendation_column} AS TEXT) "
                "= :recommendation"
            )

            params["recommendation"] = (
                recommendation
            )

    where_clause = ""

    if conditions:

        where_clause = (
            " WHERE "
            + " AND ".join(conditions)
        )

    return where_clause, params


# ==========================================================
# 10. COUNT DATABASE RECORDS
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
# 11. SQL PAGINATION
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

    page_number = max(
        1,
        int(page_number)
    )

    page_size = max(
        1,
        min(int(page_size), 5000)
    )

    offset = (
        page_number - 1
    ) * page_size

    where_clause, params = build_sql_filter(
        table_name,
        search_term,
        recommendation
    )

    params["limit"] = page_size

    params["offset"] = offset

    # PostgreSQL does not support SQLite rowid.
    #
    # The imported tables include a dedicated
    # internal ordering column named _scef_row_id.

    columns = get_table_columns(table_name)

    if "_scef_row_id" in columns:

        order_clause = (
            'ORDER BY "_scef_row_id"'
        )

    else:

        # Compatibility with existing imported tables
        # that do not yet contain an ordering column.
        order_clause = ""

    query = text(
        f"""
        SELECT *
        FROM {quote_identifier(table_name)}
        {where_clause}
        {order_clause}
        LIMIT :limit
        OFFSET :offset
        """
    )

    with engine.connect() as conn:

        return pd.read_sql_query(
            query,
            conn,
            params=params
        )


# ==========================================================
# 12. RECOMMENDATION OPTIONS
# ==========================================================

def get_recommendation_options(table_name):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return ["All"]

    columns = get_table_columns(table_name)

    recommendation_columns = [
        column
        for column in columns
        if "recommend" in column.lower()
    ]

    if not recommendation_columns:
        return ["All"]

    column = quote_identifier(
        recommendation_columns[0]
    )

    query = text(
        f"""
        SELECT DISTINCT
            CAST({column} AS TEXT) AS recommendation
        FROM {quote_identifier(table_name)}
        WHERE {column} IS NOT NULL
        ORDER BY recommendation
        """
    )

    with engine.connect() as conn:

        rows = conn.execute(
            query
        ).fetchall()

    return ["All"] + [
        row[0]
        for row in rows
        if row[0] is not None
    ]


# ==========================================================
# 13. API AUTHENTICATION
# ==========================================================

def build_headers(token, origin):

    origin = origin.strip().rstrip("/")

    return {

        "Authorization": (
            f"Bearer {token.strip()}"
        ),

        "Accept": (
            "application/json, text/plain, */*"
        ),

        "Content-Type": "application/json",

        "Origin": origin,

        "Referer": f"{origin}/",

        "User-Agent": (
            "Mozilla/5.0 "
            "(Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 "
            "(KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    }


# ==========================================================
# 14. API RESPONSE PARSER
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

                    nested = value.get(
                        nested_key
                    )

                    if isinstance(nested, list):

                        return nested

    raise ValueError(
        "Unexpected API response format."
    )


# ==========================================================
# 15. NORMALIZE API RECORDS
# ==========================================================

def normalize_api_batch(items):

    df = pd.DataFrame(items)

    if df.empty:
        return df

    # Store source fields as text for consistent
    # schema across different API pages.
    #
    # This avoids failures when a column contains
    # different types in different API responses.

    for column in df.columns:

        df[column] = df[column].map(
            lambda value: (
                json.dumps(value, ensure_ascii=False)
                if isinstance(value, (dict, list))
                else (
                    None
                    if pd.isna(value)
                    else str(value)
                )
            )
        )

    return df


# ==========================================================
# 16. POSTGRESQL BATCH EXTRACTION
# ==========================================================

def fetch_and_save_to_postgresql(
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

    staging_table = (
        f"_staging_{table_name}_"
        f"{uuid.uuid4().hex[:10]}"
    )

    offset = 0

    pages = 0

    total_records = 0

    extraction_complete = False

    first_batch = True

    expected_columns = None

    progress = st.progress(0)

    status = st.empty()

    try:

        with requests.Session() as session:

            while True:

                if (
                    page_limit > 0
                    and pages >= page_limit
                ):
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
                        "Invalid API record format."
                    )

                # ------------------------------------------
                # NORMALIZE CURRENT API PAGE
                # ------------------------------------------

                batch_df = normalize_api_batch(
                    items
                )

                # Keep a consistent column structure
                # across all API pages.

                if first_batch:

                    expected_columns = (
                        batch_df.columns.tolist()
                    )

                    if "_scef_row_id" in expected_columns:

                        raise ValueError(
                            "Reserved column name "
                            "_scef_row_id found in API data."
                        )

                else:

                    # Stop safely if the API introduces
                    # previously unseen columns.
                    new_columns = (
                        set(batch_df.columns)
                        - set(expected_columns)
                    )

                    if new_columns:

                        raise ValueError(
                            "API schema changed during "
                            "extraction. New columns: "
                            + ", ".join(
                                sorted(new_columns)
                            )
                        )

                    batch_df = batch_df.reindex(
                        columns=expected_columns
                    )

                # ------------------------------------------
                # ADD STABLE ROW IDENTIFIER
                # ------------------------------------------

                batch_count = len(batch_df)

                batch_df.insert(
                    0,
                    "_scef_row_id",
                    range(
                        total_records + 1,
                        total_records + batch_count + 1
                    )
                )

                # ------------------------------------------
                # SAVE CURRENT BATCH TO POSTGRESQL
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
                        chunksize=DB_BATCH_SIZE,
                        method="multi"
                    )

                first_batch = False

                total_records += batch_count

                pages += 1

                status.text(
                    f"Page {pages:,} | "
                    f"Saved {total_records:,} records "
                    "to PostgreSQL staging table"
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

                progress.progress(
                    progress_value
                )

                if len(items) < page_size:

                    extraction_complete = True
                    break

                offset += len(items)

                del batch_df
                del items
                del data
                del response

                if delay > 0:

                    time.sleep(delay)

        # --------------------------------------------------
        # VALIDATE EXTRACTION
        # --------------------------------------------------

        if total_records == 0:

            raise ValueError(
                "API returned zero records. "
                "Existing database preserved."
            )

        if not extraction_complete:

            raise ValueError(
                "Extraction incomplete. "
                "Existing database preserved. "
                "Set Max Pages to 0."
            )

        # --------------------------------------------------
        # CREATE INDEX ON STAGING TABLE
        # --------------------------------------------------

        staging_index = (
            f"idx_{uuid.uuid4().hex[:12]}"
        )

        with engine.begin() as conn:

            conn.execute(
                text(
                    f"""
                    CREATE UNIQUE INDEX
                    {quote_identifier(staging_index)}
                    ON {quote_identifier(staging_table)}
                    ("_scef_row_id")
                    """
                )
            )

        # --------------------------------------------------
        # ATOMIC TABLE REPLACEMENT
        # --------------------------------------------------

        # PostgreSQL supports transactional DDL.
        # The old table remains available if this
        # transaction fails.

        with engine.begin() as conn:

            conn.execute(
                text(
                    f"""
                    DROP TABLE IF EXISTS
                    {quote_identifier(table_name)}
                    """
                )
            )

            conn.execute(
                text(
                    f"""
                    ALTER TABLE
                    {quote_identifier(staging_table)}
                    RENAME TO
                    {quote_identifier(table_name)}
                    """
                )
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
                    ),

                    "total_records": total_records,

                    "pages_fetched": pages,

                    "extraction_complete": True
                }
            )

        progress.progress(1.0)

        status.success(
            f"{total_records:,} records "
            "successfully saved to PostgreSQL."
        )

        return total_records

    except Exception:

        # Remove the staging table if extraction fails.

        try:

            with engine.begin() as conn:

                conn.execute(
                    text(
                        f"""
                        DROP TABLE IF EXISTS
                        {quote_identifier(staging_table)}
                        """
                    )
                )

        except Exception:

            logger.exception(
                "Unable to clean staging table."
            )

        raise


# ==========================================================
# 17. CSV EXPORT IN BATCHES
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
            ORDER BY "_scef_row_id"
            """
        )

        with engine.connect() as conn:

            result = conn.execution_options(
                stream_results=True
            ).execute(
                query,
                params
            )

            writer = csv.writer(
                temp_file
            )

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
# 18. STREAMLIT NAVIGATION
# ==========================================================

active_tab = st.segmented_control(
    "Navigation Tabs",
    [
        "Material Overview",
        "MRP Review",
        "Database Information"
    ],
    default="Material Overview"
)

if active_tab is None:

    active_tab = "Material Overview"


# ==========================================================
# 19. SIDEBAR DATABASE STATUS
# ==========================================================

with st.sidebar:

    st.header("PostgreSQL Database")

    st.success(
        "Connected"
    )

    st.metric(
        "Database Size",
        f"{get_database_size():.2f} MB"
    )

    st.caption(
        f"Database: {get_database_name()}"
    )

    st.divider()

    st.subheader("Available Tables")

    for table in get_available_tables():

        st.write(
            f"• {table}"
        )

    st.divider()

    st.info(
        "This database can be shared with "
        "other authorized Streamlit applications."
    )


# ==========================================================
# 20. DATABASE INFORMATION PAGE
# ==========================================================

if active_tab == "Database Information":

    st.title(
        "PostgreSQL Database Information"
    )

    tables = get_available_tables()

    total_records = sum(
        count_database_records(table)
        for table in ALLOWED_TABLES
    )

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

        st.metric(
            "Total Business Records",
            f"{total_records:,}"
        )

    st.divider()

    st.subheader(
        "Available Database Tables"
    )

    table_information = []

    for table in tables:

        if table in ALLOWED_TABLES:

            records = count_database_records(
                table
            )

        else:

            records = None

        table_information.append({

            "Table": table,

            "Records": records
        })

    st.dataframe(
        pd.DataFrame(table_information),
        use_container_width=True,
        hide_index=True
    )

    st.divider()

    st.subheader(
        "Database Refresh History"
    )

    with engine.connect() as conn:

        history = pd.read_sql_query(
            text(
                """
                SELECT
                    table_name,
                    refresh_time,
                    total_records,
                    pages_fetched,
                    extraction_complete
                FROM refresh_history
                ORDER BY id DESC
                LIMIT 100
                """
            ),
            conn
        )

    st.dataframe(
        history,
        use_container_width=True,
        hide_index=True
    )


# ==========================================================
# 21. MATERIAL OVERVIEW / MRP REVIEW
# ==========================================================

else:

    cfg = CONFIG[active_tab]

    st.title(
        cfg["title"]
    )

    table_name = cfg["table"]

    api_url = cfg["endpoint"]

    origin_url = ORIGIN_URL

    country = COUNTRY

    # ------------------------------------------------------
    # API REFRESH SIDEBAR
    # ------------------------------------------------------

    with st.sidebar:

        st.header(
            "Refresh SCEF Data"
        )

        auth_token = st.text_input(
            "Bearer Token",
            type="password",
            key="auth_token",
            help=(
                "Required only when fetching "
                "fresh SCEF data."
            )
        )

        apply_filter = st.checkbox(
            "Apply Default Filter",
            value=False,
            key=f"filter_{active_tab}"
        )

        batch_size = st.number_input(
            "Rows per API Call",
            min_value=100,
            max_value=MAX_API_BATCH_SIZE,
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

    # ------------------------------------------------------
    # REFRESH POSTGRESQL DATABASE
    # ------------------------------------------------------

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
                    "Extracting SCEF data..."
                ):

                    total_saved = (
                        fetch_and_save_to_postgresql(
                            url=api_url,
                            headers=headers,
                            country=country,
                            filters=filters,
                            page_size=int(batch_size),
                            page_limit=int(max_pages),
                            delay=delay_sec,
                            table_name=table_name
                        )
                    )

                st.success(
                    f"{total_saved:,} records "
                    "saved to shared PostgreSQL."
                )

            except requests.exceptions.HTTPError as e:

                status_code = (
                    e.response.status_code
                    if e.response is not None
                    else None
                )

                if status_code in (401, 403):

                    st.error(
                        "SCEF authentication failed. "
                        "Check your Bearer Token."
                    )

                else:

                    st.error(
                        f"API request failed: {e}"
                    )

            except Exception as e:

                st.error(
                    f"Database refresh failed: {e}"
                )

                st.info(
                    "Previously saved records "
                    "have been preserved."
                )

    # ------------------------------------------------------
    # DISPLAY SAVED DATABASE RECORDS
    # ------------------------------------------------------

    if table_exists(table_name):

        total_records = count_database_records(
            table_name
        )

        st.success(
            f"{total_records:,} records available "
            "in shared PostgreSQL."
        )

        last_refresh = get_last_refresh(
            table_name
        )

        if last_refresh:

            st.caption(
                "Last successful refresh: "
                f"{last_refresh[0]}"
            )

        # --------------------------------------------------
        # SEARCH AND FILTER
        # --------------------------------------------------

        col_search, col_filter = st.columns(
            [3, 1]
        )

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

                options = (
                    get_recommendation_options(
                        table_name
                    )
                )

                recommendation = st.selectbox(
                    "Recommendation",
                    options,
                    key=f"recommendation_{active_tab}"
                )

        # --------------------------------------------------
        # FILTERED RECORD COUNT
        # --------------------------------------------------

        filtered_count = count_database_records(
            table_name,
            search_term,
            recommendation
        )

        columns = get_table_columns(
            table_name
        )

        # --------------------------------------------------
        # KPI METRICS
        # --------------------------------------------------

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

        # --------------------------------------------------
        # SQL PAGINATION
        # --------------------------------------------------

        st.subheader(
            "Database Records"
        )

        total_pages = max(
            1,
            (
                filtered_count
                + PAGE_SIZE
                - 1
            ) // PAGE_SIZE
        )

        page_key = (
            f"page_{active_tab}"
        )

        filter_key = (
            f"last_filter_{active_tab}"
        )

        current_filter = (
            search_term,
            recommendation
        )

        if (
            st.session_state.get(filter_key)
            != current_filter
        ):

            st.session_state[filter_key] = (
                current_filter
            )

            st.session_state[page_key] = 1

        if page_key not in st.session_state:

            st.session_state[page_key] = 1

        if (
            st.session_state[page_key]
            > total_pages
        ):

            st.session_state[page_key] = (
                total_pages
            )

        page_number = st.number_input(
            "Page Number",
            min_value=1,
            max_value=total_pages,
            step=1,
            key=page_key
        )

        page_df = load_database_page(
            table_name=table_name,
            page_number=page_number,
            page_size=PAGE_SIZE,
            search_term=search_term,
            recommendation=recommendation
        )

        st.caption(
            f"Page {page_number:,} "
            f"of {total_pages:,}"
        )

        st.dataframe(
            page_df,
            use_container_width=True,
            height=650,
            hide_index=True
        )

        # --------------------------------------------------
        # CSV EXPORT
        # --------------------------------------------------

        st.divider()

        st.subheader(
            "Export Database Records"
        )

        export_key = (
            f"export_path_{active_tab}"
        )

        export_filter_key = (
            f"export_filter_{active_tab}"
        )

        if st.button(
            "Prepare Filtered CSV",
            key=f"prepare_csv_{active_tab}"
        ):

            try:

                with st.spinner(
                    "Preparing CSV..."
                ):

                    csv_path = (
                        export_database_to_csv(
                            table_name=table_name,
                            search_term=search_term,
                            recommendation=recommendation
                        )
                    )

                old_path = (
                    st.session_state.get(
                        export_key
                    )
                )

                if (
                    old_path
                    and old_path != csv_path
                    and os.path.exists(old_path)
                ):

                    os.remove(old_path)

                st.session_state[export_key] = (
                    csv_path
                )

                st.session_state[
                    export_filter_key
                ] = (
                    search_term,
                    recommendation
                )

                st.success(
                    "CSV prepared successfully."
                )

            except Exception as e:

                st.error(
                    f"CSV export failed: {e}"
                )

        csv_path = st.session_state.get(
            export_key
        )

        export_filter = st.session_state.get(
            export_filter_key
        )

        if (
            csv_path
            and os.path.exists(csv_path)
            and export_filter
            == (
                search_term,
                recommendation
            )
        ):

            csv_size_mb = (
                os.path.getsize(csv_path)
                / (1024 * 1024)
            )

            st.caption(
                f"CSV Size: {csv_size_mb:.2f} MB"
            )

            if csv_size_mb <= MAX_EXPORT_MB:

                with open(csv_path, "rb") as file:

                    st.download_button(
                        "📥 Download Filtered CSV",
                        data=file.read(),
                        file_name=f"{table_name}.csv",
                        mime="text/csv",
                        use_container_width=True,
                        key=f"download_{active_tab}"
                    )

            else:

                st.warning(
                    "CSV exceeds the configured "
                    "20 MB in-app download limit. "
                    "Use a dedicated authenticated "
                    "file-download service for "
                    "larger exports."
                )

    else:

        st.warning(
            "No records found in PostgreSQL."
        )

        st.info(
            "Refresh SCEF data to populate "
            "the shared PostgreSQL database."
        )
