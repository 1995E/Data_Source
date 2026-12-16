import os
import io
import csv
import json
import time
import uuid
import math
import tempfile
import hashlib
import logging

from datetime import datetime, timezone

import pandas as pd
import requests
import streamlit as st

from sqlalchemy import create_engine, text, inspect
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ==========================================================
# 1. PAGE CONFIGURATION
# ==========================================================

st.set_page_config(
    page_title="SCEF Extractor",
    page_icon="📊",
    layout="wide"
)

st.title("📊 SCEF Data Extractor")


# ==========================================================
# 2. DATABASE CONFIGURATION
# ==========================================================

# Streamlit Secrets:
#
# DATABASE_URL = "postgresql+psycopg2://..."
#
# SCEF_TRACKING_WO_BEARER_TOKEN = "..."
# SCEF_MATERIAL_BEARER_TOKEN = "..."
# SCEF_MRP_BEARER_TOKEN = "..."

DATABASE_URL = st.secrets["DATABASE_URL"]

PAGE_SIZE = 1000
CSV_BATCH_SIZE = 5000

API_CONNECT_TIMEOUT = 20
API_READ_TIMEOUT = 180

MAX_API_RETRIES = 3
MIN_API_BATCH_SIZE = 100

MAX_TRACKING_WO_BATCH_SIZE = 10000
MAX_STANDARD_BATCH_SIZE = 5000


@st.cache_resource
def get_engine():

    return create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_size=3,
        max_overflow=2,
        connect_args={
            "connect_timeout": 30
        }
    )


engine = get_engine()


# ==========================================================
# 3. API CONFIGURATION
# ==========================================================

ORIGIN_URL = (
    "https://azrpscefappgwst.scef.iasp.tgscloud.net"
)

API_BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

COUNTRY = "Angola"

CONFIG = {

    "Tracking WO": {

        "title": "SCEF Tracking Work Orders",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/wo/tracking-for-wo"
        ),

        "table": "tracking_wo",

        "button": "Refresh Tracking WO",

        "token_secret": (
            "SCEF_TRACKING_WO_BEARER_TOKEN"
        ),

        "default_batch_size": 2000,

        "max_batch_size": MAX_TRACKING_WO_BATCH_SIZE,

        "default_filter": None
    },

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/material/availability-on-stock"
        ),

        "table": "material_overview",

        "button": "Refresh Materials",

        "token_secret": (
            "SCEF_MATERIAL_BEARER_TOKEN"
        ),

        "default_batch_size": 1000,

        "max_batch_size": MAX_STANDARD_BATCH_SIZE,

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
            API_BASE_URL
            + "/api/v1/mrp/list"
        ),

        "table": "planned_orders",

        "button": "Refresh Planned Orders",

        "token_secret": (
            "SCEF_MRP_BEARER_TOKEN"
        ),

        "default_batch_size": 1000,

        "max_batch_size": MAX_STANDARD_BATCH_SIZE,

        "default_filter": {
            "name": "Planned Order Status",
            "selected": ["Opened"],
            "currentlyShown": 100
        }
    }
}


# ==========================================================
# 4. TOKEN CONFIGURATION
# ==========================================================

def get_api_token(config):

    secret_name = config["token_secret"]

    token = st.secrets.get(secret_name, "")

    if not token:
        return ""

    token = str(token).strip()

    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    return token


# ==========================================================
# 5. DATABASE UTILITIES
# ==========================================================

ALLOWED_TABLES = {
    "tracking_wo",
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

    return '"' + identifier.replace('"', '""') + '"'


def table_exists(table_name):

    validate_table_name(table_name)

    return inspect(engine).has_table(table_name)


def get_table_columns(table_name):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return []

    return [
        col["name"]
        for col in inspect(engine).get_columns(table_name)
    ]


def get_database_size():

    query = text("""
        SELECT pg_database_size(current_database())
    """)

    with engine.connect() as conn:
        size_bytes = conn.execute(query).scalar()

    return float(size_bytes or 0) / (1024 * 1024)


# ==========================================================
# 6. INITIALIZE DATABASE
# ==========================================================

def initialize_database():

    with engine.begin() as conn:

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS refresh_history (
                id BIGSERIAL PRIMARY KEY,
                table_name TEXT,
                refresh_time TIMESTAMPTZ,
                total_records BIGINT,
                pages_fetched INTEGER,
                extraction_complete BOOLEAN
            )
        """))


initialize_database()


# ==========================================================
# 7. REFRESH HISTORY
# ==========================================================

def get_last_refresh(table_name):

    validate_table_name(table_name)

    query = text("""
        SELECT
            refresh_time,
            total_records
        FROM refresh_history
        WHERE table_name = :table_name
          AND extraction_complete = TRUE
        ORDER BY id DESC
        LIMIT 1
    """)

    with engine.connect() as conn:

        return conn.execute(
            query,
            {"table_name": table_name}
        ).fetchone()


# ==========================================================
# 8. SQL FILTERING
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

    if search_term and search_term.strip():

        escaped_search = (
            search_term.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )

        search_conditions = []

        for col in columns:

            if col == "_scef_row_id":
                continue

            quoted_col = quote_identifier(col)

            search_conditions.append(
                f"CAST({quoted_col} AS TEXT) "
                "ILIKE :search ESCAPE '\\'"
            )

        if search_conditions:

            conditions.append(
                "(" + " OR ".join(search_conditions) + ")"
            )

            params["search"] = f"%{escaped_search}%"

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

    where_clause = ""

    if conditions:
        where_clause = " WHERE " + " AND ".join(conditions)

    return where_clause, params


# ==========================================================
# 9. DATABASE RECORD COUNT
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

    query = text(f"""
        SELECT COUNT(*)
        FROM {quote_identifier(table_name)}
        {where_clause}
    """)

    with engine.connect() as conn:
        result = conn.execute(query, params).scalar()

    return int(result or 0)


# ==========================================================
# 10. SQL PAGINATION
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

    query = text(f"""
        SELECT *
        FROM {quote_identifier(table_name)}
        {where_clause}
        ORDER BY _scef_row_id
        LIMIT :limit
        OFFSET :offset
    """)

    with engine.connect() as conn:

        return pd.read_sql_query(
            query,
            conn,
            params=params
        )


# ==========================================================
# 11. RECOMMENDATION OPTIONS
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

    query = text(f"""
        SELECT DISTINCT
            CAST({rec_col} AS TEXT) AS recommendation
        FROM {quote_identifier(table_name)}
        WHERE {rec_col} IS NOT NULL
        ORDER BY recommendation
    """)

    with engine.connect() as conn:
        rows = conn.execute(query).fetchall()

    options = [
        row[0]
        for row in rows
        if row[0] is not None
    ]

    return ["All"] + options


# ==========================================================
# 12. API SESSION AND AUTHENTICATION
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


def create_api_session():

    session = requests.Session()

    # Retry only safe connection failures automatically.
    # Application-level retries handle POST timeouts
    # and server errors with reduced batch sizes.

    retry_strategy = Retry(
        total=2,
        connect=2,
        read=0,
        status=0,
        backoff_factor=1,
        allowed_methods=frozenset(["GET"])
    )

    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=5,
        pool_maxsize=5
    )

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    return session


# ==========================================================
# 13. API RESPONSE PARSER
# ==========================================================

def extract_api_items(data):

    if isinstance(data, list):
        return data

    if isinstance(data, dict):

        for key in [
            "items",
            "data",
            "results",
            "records",
            "content",
            "rows"
        ]:

            value = data.get(key)

            if isinstance(value, list):
                return value

            if isinstance(value, dict):

                for nested_key in [
                    "items",
                    "results",
                    "records",
                    "content",
                    "rows",
                    "data"
                ]:

                    nested = value.get(nested_key)

                    if isinstance(nested, list):
                        return nested

    raise ValueError(
        "Unexpected API response format."
    )


def extract_api_total(data):

    """
    Read total records when provided by the API.
    """

    if not isinstance(data, dict):
        return None

    containers = [data]

    for key in ["data", "result", "pagination", "page"]:

        value = data.get(key)

        if isinstance(value, dict):
            containers.append(value)

    for container in containers:

        for key in [
            "totalElements",
            "totalRecords",
            "totalCount",
            "totalItems",
            "total",
            "countTotal"
        ]:

            value = container.get(key)

            if isinstance(value, bool):
                continue

            if isinstance(value, (int, float)):
                return int(value)

            if isinstance(value, str) and value.isdigit():
                return int(value)

    return None


# ==========================================================
# 14. NORMALIZE API RECORDS
# ==========================================================

def normalize_api_batch(items):

    df = pd.DataFrame(items)

    if df.empty:
        return df

    for col in df.columns:

        df[col] = df[col].map(
            lambda value: (
                json.dumps(
                    value,
                    ensure_ascii=False,
                    default=str
                )
                if isinstance(value, (dict, list))
                else (
                    None
                    if value is None
                    else str(value)
                )
            )
        )

    return df


# ==========================================================
# 15. FAST POSTGRESQL COPY
# ==========================================================

def copy_dataframe_to_postgresql(
    df,
    table_name
):

    """
    Insert a DataFrame using PostgreSQL COPY.

    This avoids the overhead of generating thousands
    of individual INSERT statements.

    Compatible with psycopg2.
    """

    if df.empty:
        return

    columns = list(df.columns)

    quoted_columns = ", ".join(
        quote_identifier(col)
        for col in columns
    )

    buffer = io.StringIO()

    writer = csv.writer(
        buffer,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator="\n"
    )

    for row in df.itertuples(index=False, name=None):

        writer.writerow([
            "\\N" if value is None else value
            for value in row
        ])

    buffer.seek(0)

    raw_connection = engine.raw_connection()

    try:

        cursor = raw_connection.cursor()

        try:

            copy_sql = f"""
                COPY {quote_identifier(table_name)}
                ({quoted_columns})
                FROM STDIN
                WITH (
                    FORMAT CSV,
                    NULL '\\N'
                )
            """

            cursor.copy_expert(
                copy_sql,
                buffer
            )

            raw_connection.commit()

        except Exception:

            raw_connection.rollback()
            raise

        finally:
            cursor.close()

    finally:
        raw_connection.close()
        buffer.close()


# ==========================================================
# 16. API REQUEST WITH ADAPTIVE BATCH SIZE
# ==========================================================

def fetch_api_page(
    session,
    url,
    headers,
    country,
    filters,
    offset,
    requested_count,
    min_batch_size,
    status_placeholder
):

    """
    Attempt the configured batch size.

    If the API times out or returns a transient
    server error, reduce the batch size and retry.

    Returns:
        items
        actual_request_size
        api_total
    """

    current_count = int(requested_count)

    min_batch_size = min(
        current_count,
        int(min_batch_size)
    )

    retry_number = 0

    while True:

        payload = {
            "apiName": None,
            "count": current_count,
            "country": country,
            "currentFilters": filters,
            "offset": offset,
            "sortColumn": None,
            "sortDirection": None,
            "viewName": None
        }

        try:

            response = session.post(
                url,
                headers=headers,
                json=payload,
                timeout=(
                    API_CONNECT_TIMEOUT,
                    API_READ_TIMEOUT
                )
            )

            response.raise_for_status()

            data = response.json()

            items = extract_api_items(data)

            api_total = extract_api_total(data)

            if not isinstance(items, list):
                raise ValueError(
                    "Invalid API records."
                )

            return (
                items,
                current_count,
                api_total
            )

        except requests.exceptions.HTTPError as error:

            status_code = (
                error.response.status_code
                if error.response is not None
                else None
            )

            # Authentication errors must not be retried
            # using smaller batch sizes.

            if status_code in (401, 403):
                raise

            # Reduce batch size for server overload
            # or request-size rejection.

            retryable = (
                status_code in (
                    408,
                    413,
                    429,
                    500,
                    502,
                    503,
                    504
                )
            )

            if not retryable:
                raise

            last_error = error

        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError
        ) as error:

            last_error = error

        retry_number += 1

        if retry_number > MAX_API_RETRIES:

            raise RuntimeError(
                "API request failed after "
                f"{MAX_API_RETRIES} retries. "
                f"Offset: {offset}. "
                f"Last error: {type(last_error).__name__}"
            ) from last_error

        if current_count > min_batch_size:

            current_count = max(
                min_batch_size,
                current_count // 2
            )

        status_placeholder.warning(
            "API request was slow or failed. "
            f"Retrying offset {offset:,} "
            f"with {current_count:,} records "
            f"per request. "
            f"Attempt {retry_number}/{MAX_API_RETRIES}."
        )

        time.sleep(
            min(2 ** retry_number, 8)
        )


# ==========================================================
# 17. API EXTRACTION TO POSTGRESQL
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
        f"{uuid.uuid4().hex[:12]}"
    )

    offset = 0
    pages = 0
    total_records = 0

    extraction_complete = False
    staging_created = False

    all_columns = []

    current_batch_size = int(page_size)
    api_total_records = None

    progress = st.progress(0)

    status = st.empty()

    metrics_placeholder = st.empty()

    start_time = time.monotonic()

    # Prevent infinite loops when an API ignores
    # offset and repeatedly returns the same page.

    previous_page_signature = None

    try:

        with create_api_session() as session:

            while True:

                if page_limit > 0 and pages >= page_limit:
                    break

                status.info(
                    f"Requesting page {pages + 1:,} | "
                    f"Offset: {offset:,} | "
                    f"Batch size: {current_batch_size:,}"
                )

                # ------------------------------------------
                # FETCH API PAGE
                # ------------------------------------------

                (
                    items,
                  
