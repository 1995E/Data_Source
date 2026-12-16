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
import re
from decimal import Decimal, InvalidOperation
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

# Required Streamlit Secrets:
#
# DATABASE_URL = "postgresql+psycopg2://..."
#
# SCEF_TRACKING_WO_BEARER_TOKEN = "..."
# SCEF_MATERIAL_BEARER_TOKEN = "..."
# SCEF_MRP_BEARER_TOKEN = "..."
#
# NEW:
# SCEF_MATERIAL_PRICE_BEARER_TOKEN = "..."


DATABASE_URL = st.secrets["DATABASE_URL"]

PAGE_SIZE = 1000
CSV_BATCH_SIZE = 5000
DB_INSERT_BATCH_SIZE = 500

API_CONNECT_TIMEOUT = 20
API_READ_TIMEOUT = 180

MAX_API_RETRIES = 3
MIN_API_BATCH_SIZE = 100

MAX_TRACKING_WO_BATCH_SIZE = 10000
MAX_STANDARD_BATCH_SIZE = 100000

# Material price configuration
PRICE_REQUEST_DELAY = 0.05
PRICE_REQUEST_TIMEOUT = (20, 60)
PRICE_MAX_RETRIES = 3
PRICE_COMMIT_BATCH_SIZE = 100

# Accepted valuation type prefixes
PRICE_VALUATION_PREFIXES = (
    "BLOC-",
    "BLOCK-"
)

# Priority:
# BLOC- first
# BLOCK- second
PRICE_VALUATION_PRIORITY = {
    "BLOC-": 0,
    "BLOCK-": 1
}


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

MATERIAL_PRICE_ENDPOINT = (
    API_BASE_URL
    + "/api/v1/material/material-price"
)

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

def get_secret_token(secret_name):

    token = st.secrets.get(
        secret_name,
        ""
    )

    if not token:
        return ""

    token = str(token).strip()

    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    return token


def get_api_token(config):

    return get_secret_token(
        config["token_secret"]
    )


def get_material_price_token():

    return get_secret_token(
        "SCEF_MATERIAL_PRICE_BEARER_TOKEN"
    )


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

    return [
        col["name"]
        for col in inspect(engine).get_columns(
            table_name
        )
    ]


def get_database_size():

    query = text("""
        SELECT pg_database_size(
            current_database()
        )
    """)

    with engine.connect() as conn:

        size_bytes = conn.execute(
            query
        ).scalar()

    return float(
        size_bytes or 0
    ) / (1024 * 1024)


# ==========================================================
# 6. INITIALIZE DATABASE
# ==========================================================

def initialize_database():

    with engine.begin() as conn:

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS
            refresh_history (
                id BIGSERIAL PRIMARY KEY,
                table_name TEXT,
                refresh_time TIMESTAMPTZ,
                total_records BIGINT,
                pages_fetched INTEGER,
                extraction_complete BOOLEAN
            )
        """))

        # Persistent material price cache
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS
            material_price_cache (
                material_number TEXT NOT NULL,
                plant TEXT NOT NULL,
                unit_price NUMERIC,
                valuation_type TEXT,
                currency TEXT,
                price_status TEXT,
                last_updated TIMESTAMPTZ,
                PRIMARY KEY (
                    material_number,
                    plant
                )
            )
        """))


initialize_database()


# ==========================================================
# 7. MATERIAL OVERVIEW PRICE COLUMN
# ==========================================================

def ensure_material_price_column():

    if not table_exists(
        "material_overview"
    ):
        return

    with engine.begin() as conn:

        conn.execute(text("""
            ALTER TABLE material_overview
            ADD COLUMN IF NOT EXISTS
            "Unit price" NUMERIC
        """))


ensure_material_price_column()


# ==========================================================
# 8. REFRESH HISTORY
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
            {
                "table_name": table_name
            }
        ).fetchone()


# ==========================================================
# 9. SQL FILTERING
# ==========================================================

def build_sql_filter(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(table_name)

    columns = get_table_columns(
        table_name
    )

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

            quoted_col = quote_identifier(
                col
            )

            search_conditions.append(
                f"CAST({quoted_col} AS TEXT) "
                "ILIKE :search ESCAPE '\\'"
            )

        if search_conditions:

            conditions.append(
                "("
                + " OR ".join(
                    search_conditions
                )
                + ")"
            )

            params["search"] = (
                f"%{escaped_search}%"
            )

    if recommendation != "All":

        rec_cols = [
            col
            for col in columns
            if "recommend" in col.lower()
        ]

        if rec_cols:

            rec_col = quote_identifier(
                rec_cols[0]
            )

            conditions.append(
                f"CAST({rec_col} AS TEXT) "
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
# 10. DATABASE RECORD COUNT
# ==========================================================

def count_database_records(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return 0

    where_clause, params = (
        build_sql_filter(
            table_name,
            search_term,
            recommendation
        )
    )

    query = text(f"""
        SELECT COUNT(*)
        FROM {quote_identifier(table_name)}
        {where_clause}
    """)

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
        min(
            int(page_size),
            5000
        )
    )

    offset = (
        page_number - 1
    ) * page_size

    where_clause, params = (
        build_sql_filter(
            table_name,
            search_term,
            recommendation
        )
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
# 12. RECOMMENDATION OPTIONS
# ==========================================================

def get_recommendation_options(
    table_name
):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return ["All"]

    columns = get_table_columns(
        table_name
    )

    rec_cols = [
        col
        for col in columns
        if "recommend" in col.lower()
    ]

    if not rec_cols:
        return ["All"]

    rec_col = quote_identifier(
        rec_cols[0]
    )

    query = text(f"""
        SELECT DISTINCT
            CAST({rec_col} AS TEXT)
            AS recommendation
        FROM {quote_identifier(table_name)}
        WHERE {rec_col} IS NOT NULL
        ORDER BY recommendation
    """)

    with engine.connect() as conn:

        rows = conn.execute(
            query
        ).fetchall()

    options = [
        row[0]
        for row in rows
        if row[0] is not None
    ]

    return ["All"] + options


# ==========================================================
# 13. API SESSION AND AUTHENTICATION
# ==========================================================

def build_headers(
    token,
    origin
):

    origin = origin.strip().rstrip("/")

    return {

        "Authorization": (
            f"Bearer {token.strip()}"
        ),

        "Accept": (
            "application/json, "
            "text/plain, */*"
        ),

        "Content-Type": (
            "application/json"
        ),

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


def create_api_session():

    session = requests.Session()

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

    session.mount(
        "https://",
        adapter
    )

    session.mount(
        "http://",
        adapter
    )

    return session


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

                    nested = value.get(
                        nested_key
                    )

                    if isinstance(nested, list):
                        return nested

    raise ValueError(
        "Unexpected API response format."
    )


def extract_api_total(data):

    if not isinstance(data, dict):
        return None

    containers = [data]

    for key in [
        "data",
        "result",
        "pagination",
        "page"
    ]:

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

            if isinstance(
                value,
                (int, float)
            ):
                return int(value)

            if (
                isinstance(value, str)
                and value.isdigit()
            ):
                return int(value)

    return None


# ==========================================================
# 15. NORMALIZE API RECORDS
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
                if isinstance(
                    value,
                    (dict, list)
                )
                else (
                    None
                    if value is None
                    else str(value)
                )
            )
        )

    return df


# ==========================================================
# 16. POSTGRESQL INSERT
# ==========================================================

def copy_dataframe_to_postgresql(
    df,
    table_name
):

    if df.empty:
        return

    columns = list(df.columns)

    quoted_columns = ", ".join(
        quote_identifier(col)
        for col in columns
    )

    raw_connection = engine.raw_connection()

    try:

        cursor = raw_connection.cursor()

        try:

            # ------------------------------------------
            # PSYCOPG 3
            # ------------------------------------------

            if hasattr(cursor, "copy"):

                copy_sql = (
                    f"COPY {quote_identifier(table_name)} "
                    f"({quoted_columns}) FROM STDIN"
                )

                with cursor.copy(
                    copy_sql
                ) as copy:

                    for row in df.itertuples(
                        index=False,
                        name=None
                    ):

                        copy.write_row(
                            tuple(
                                None
                                if pd.isna(value)
                                else str(value)
                                for value in row
                            )
                        )

                raw_connection.commit()
                return

            # ------------------------------------------
            # PSYCOPG2
            # ------------------------------------------

            elif hasattr(
                cursor,
                "copy_expert"
            ):

                buffer = io.StringIO()

                writer = csv.writer(
                    buffer,
                    quoting=csv.QUOTE_MINIMAL,
                    lineterminator="\n"
                )

                null_marker = (
                    "__SCEF_SQL_NULL__"
                )

                for row in df.itertuples(
                    index=False,
                    name=None
                ):

                    writer.writerow([
                        null_marker
                        if pd.isna(value)
                        else str(value)
                        for value in row
                    ])

                buffer.seek(0)

                copy_csv_sql = (
                    f"COPY {quote_identifier(table_name)} "
                    f"({quoted_columns}) "
                    "FROM STDIN WITH "
                    "(FORMAT CSV, "
                    "NULL '__SCEF_SQL_NULL__')"
                )

                cursor.copy_expert(
                    copy_csv_sql,
                    buffer
                )

                raw_connection.commit()
                buffer.close()
                return

            else:
                raw_connection.rollback()

        finally:
            cursor.close()

    except Exception:

        raw_connection.rollback()
        raise

    finally:
        raw_connection.close()

    # SQLAlchemy fallback

    with engine.begin() as conn:

        df.to_sql(
            table_name,
            conn,
            if_exists="append",
            index=False,
            chunksize=DB_INSERT_BATCH_SIZE,
            method=None
        )


# ==========================================================
# 17. API REQUEST WITH ADAPTIVE BATCH SIZE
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

    current_count = int(
        requested_count
    )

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

            items = extract_api_items(
                data
            )

            api_total = extract_api_total(
                data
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

            if status_code in (
                401,
                403
            ):
                raise

            if status_code not in (
                408,
                413,
                429,
                500,
                502,
                503,
                504
            ):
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
                f"Last error: "
                f"{type(last_error).__name__}"
            ) from last_error

        if current_count > min_batch_size:

            current_count = max(
                min_batch_size,
                current_count // 2
            )

        status_placeholder.warning(
            "API request failed. "
            f"Retrying offset {offset:,} "
            f"with {current_count:,} records. "
            f"Attempt "
            f"{retry_number}/{MAX_API_RETRIES}."
        )

        time.sleep(
            min(
                2 ** retry_number,
                8
            )
        )


# ==========================================================
# 18. API EXTRACTION TO POSTGRESQL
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

    current_batch_size = int(
        page_size
    )

    api_total_records = None

    progress = st.progress(0)
    status = st.empty()
    metrics_placeholder = st.empty()

    start_time = time.monotonic()

    previous_page_signature = None

    try:

        with create_api_session() as session:

            while True:

                if (
                    page_limit > 0
                    and pages >= page_limit
                ):
                    break

                status.info(
                    f"Requesting page {pages + 1:,} | "
                    f"Offset: {offset:,} | "
                    f"Batch: {current_batch_size:,}"
                )

                (
                    items,
                    actual_request_size,
                    reported_total
                ) = fetch_api_page(
                    session=session,
                    url=url,
                    headers=headers,
                    country=country,
                    filters=filters,
                    offset=offset,
                    requested_count=current_batch_size,
                    min_batch_size=MIN_API_BATCH_SIZE,
                    status_placeholder=status
                )

                current_batch_size = (
                    actual_request_size
                )

                if reported_total is not None:
                    api_total_records = reported_total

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

                if len(items) > actual_request_size:

                    raise ValueError(
                        "API returned more records "
                        "than requested."
                    )

                # --------------------------------------
                # DETECT REPEATED PAGES
                # --------------------------------------

                page_signature = hashlib.sha256(
                    json.dumps(
                        items,
                        sort_keys=True,
                        default=str,
                        ensure_ascii=False
                    ).encode("utf-8")
                ).hexdigest()

                if (
                    previous_page_signature is not None
                    and page_signature
                    == previous_page_signature
                ):

                    raise ValueError(
                        "API returned an identical "
                        "consecutive page. "
                        "Existing database preserved."
                    )

                previous_page_signature = (
                    page_signature
                )

                # --------------------------------------
                # NORMALIZE RECORDS
                # --------------------------------------

                batch_df = normalize_api_batch(
                    items
                )

                # --------------------------------------
                # CREATE STAGING TABLE
                # --------------------------------------

                if not staging_created:

                    all_columns = list(
                        batch_df.columns
                    )

                    if not all_columns:

                        raise ValueError(
                            "API returned records "
                            "without columns."
                        )

                    if "_scef_row_id" in all_columns:

                        raise ValueError(
                            "Reserved column conflict."
                        )

                    # Prevent conflict with the
                    # calculated Unit price column.

                    if table_name == "material_overview":

                        all_columns = [
                            col
                            for col in all_columns
                            if col != "Unit price"
                        ]

                        batch_df = batch_df.drop(
                            columns=["Unit price"],
                            errors="ignore"
                        )

                    column_definitions = ", ".join(
                        f"{quote_identifier(col)} TEXT"
                        for col in all_columns
                    )

                    with engine.begin() as conn:

                        conn.execute(text(f"""
                            CREATE TABLE
                            {quote_identifier(staging_table)}
                            (
                                _scef_row_id BIGINT
                                GENERATED ALWAYS AS IDENTITY
                                PRIMARY KEY,
                                {column_definitions}
                            )
                        """))

                    staging_created = True

                # --------------------------------------
                # ADD NEW COLUMNS
                # --------------------------------------

                if table_name == "material_overview":

                    batch_df = batch_df.drop(
                        columns=["Unit price"],
                        errors="ignore"
                    )

                new_columns = [
                    col
                    for col in batch_df.columns
                    if col not in all_columns
                ]

                if new_columns:

                    with engine.begin() as conn:

                        for col in new_columns:

                            conn.execute(text(f"""
                                ALTER TABLE
                                {quote_identifier(staging_table)}
                                ADD COLUMN
                                {quote_identifier(col)}
                                TEXT
                            """))

                    all_columns.extend(
                        new_columns
                    )

                # --------------------------------------
                # INSERT DATA
                # --------------------------------------

                batch_df = batch_df.reindex(
                    columns=all_columns
                )

                copy_dataframe_to_postgresql(
                    batch_df,
                    staging_table
                )

                batch_count = len(
                    batch_df
                )

                total_records += batch_count
                pages += 1
                offset += batch_count

                elapsed = max(
                    time.monotonic() - start_time,
                    0.001
                )

                records_per_second = (
                    total_records / elapsed
                )

                with metrics_placeholder.container():

                    col1, col2, col3, col4 = (
                        st.columns(4)
                    )

                    col1.metric(
                        "Records Extracted",
                        f"{total_records:,}"
                    )

                    col2.metric(
                        "Pages Completed",
                        f"{pages:,}"
                    )

                    col3.metric(
                        "Current Batch",
                        f"{current_batch_size:,}"
                    )

                    col4.metric(
                        "Records / Second",
                        f"{records_per_second:,.1f}"
                    )

                if api_total_records is not None:

                    if total_records > api_total_records:

                        raise ValueError(
                            "API returned more records "
                            "than its reported total."
                        )

                    progress_value = min(
                        total_records / max(
                            api_total_records,
                            1
                        ),
                        0.99
                    )

                elif page_limit > 0:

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

                if (
                    api_total_records is not None
                    and total_records >= api_total_records
                ):

                    extraction_complete = True
                    break

                if delay > 0:
                    time.sleep(delay)

        # ----------------------------------------------
        # VALIDATE EXTRACTION
        # ----------------------------------------------

        if total_records == 0:

            raise ValueError(
                "API returned zero records. "
                "Existing database preserved."
            )

        if not extraction_complete:

            raise ValueError(
                "Extraction stopped before completion. "
                "Set Max Pages to 0."
            )

        # ----------------------------------------------
        # ADD PRICE COLUMN TO STAGING TABLE
        # ----------------------------------------------

        if table_name == "material_overview":

            with engine.begin() as conn:

                conn.execute(text(f"""
                    ALTER TABLE
                    {quote_identifier(staging_table)}
                    ADD COLUMN IF NOT EXISTS
                    "Unit price" NUMERIC
                """))

        # ----------------------------------------------
        # ATOMIC TABLE REPLACEMENT
        # ----------------------------------------------

        with engine.begin() as conn:

            conn.execute(
                text("""
                    SELECT pg_advisory_xact_lock(
                        hashtext(:table_name)
                    )
                """),
                {
                    "table_name": table_name
                }
            )

            conn.execute(text(f"""
                DROP TABLE IF EXISTS
                {quote_identifier(table_name)}
            """))

            conn.execute(text(f"""
                ALTER TABLE
                {quote_identifier(staging_table)}
                RENAME TO
                {quote_identifier(table_name)}
            """))

            conn.execute(
                text("""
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
                        TRUE
                    )
                """),
                {
                    "table_name": table_name,
                    "refresh_time": datetime.now(
                        timezone.utc
                    ),
                    "total_records": total_records,
                    "pages_fetched": pages
                }
            )

        # ----------------------------------------------
        # RESTORE CACHED PRICES
        # ----------------------------------------------

        if table_name == "material_overview":

            try:

                restore_cached_material_prices()

            except Exception:

                logging.exception(
                    "Unable to restore cached prices."
                )

                status.warning(
                    "Materials refreshed, but cached "
                    "prices could not be restored. "
                    "Use Refresh Unit Prices."
                )

        progress.progress(1.0)

        elapsed = (
            time.monotonic() - start_time
        )

        status.success(
            "Extraction completed successfully. "
            f"{total_records:,} records saved "
            f"in {elapsed:,.1f} seconds."
        )

        return total_records

    except Exception:

        if staging_created:

            try:

                with engine.begin() as conn:

                    conn.execute(text(f"""
                        DROP TABLE IF EXISTS
                        {quote_identifier(staging_table)}
                    """))

            except Exception:

                logging.exception(
                    "Failed to remove staging table %s",
                    staging_table
                )

        raise


# ==========================================================
# 19. MATERIAL PRICE UTILITIES
# ==========================================================

def normalize_field_name(value):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower()
    )


def find_matching_column(
    columns,
    candidates
):

    normalized = {
        normalize_field_name(col): col
        for col in columns
    }

    for candidate in candidates:

        key = normalize_field_name(
            candidate
        )

        if key in normalized:
            return normalized[key]

    return None


def get_material_columns():

    columns = get_table_columns(
        "material_overview"
    )

    material_col = find_matching_column(
        columns,
        [
            "materialNumber",
            "material_number",
            "materialNo",
            "material",
            "materialCode",
            "materialId",
            "material n°",
            "material n",
            "articleNumber"
        ]
    )

    plant_col = find_matching_column(
        columns,
        [
            "plant",
            "plantCode",
            "plantNumber",
            "plantId",
            "site"
        ]
    )

    return material_col, plant_col


def normalize_material_number(value):

    if value is None:
        return ""

    material = str(value).strip()

    if material.lower() in (
        "none",
        "nan",
        "null"
    ):
        return ""

    return material


def normalize_plant(value):

    if value is None:
        return ""

    return str(value).strip()


# ==========================================================
# 20. MATERIAL PRICE RESPONSE PARSER
# ==========================================================

def extract_price_records(data):

    """
    Supports common SCEF response structures:

    [
        {...},
        {...}
    ]

    {
        "data": [...]
    }

    {
        "items": [...]
    }

    {
        "data": {
            "items": [...]
        }
    }

    Also supports a single price record.
    """

    if isinstance(data, list):

        return [
            item
            for item in data
            if isinstance(item, dict)
        ]

    if isinstance(data, dict):

        for key in [
            "data",
            "items",
            "results",
            "records",
            "content",
            "rows",
            "materialPrices",
            "materialPrice",
            "prices",
            "result"
        ]:

            value = data.get(key)

            if isinstance(value, list):

                return [
                    item
                    for item in value
                    if isinstance(item, dict)
                ]

            if isinstance(value, dict):

                return extract_price_records(
                    value
                )

        return [data]

    return []


def get_record_value(
    record,
    candidates
):

    normalized_record = {
        normalize_field_name(key): value
        for key, value in record.items()
    }

    for candidate in candidates:

        key = normalize_field_name(
            candidate
        )

        if key in normalized_record:

            return normalized_record[key]

    return None


# ==========================================================
# 21. PRICE NUMBER CONVERSION
# ==========================================================

def parse_price(value):

    """
    Converts values such as:

    427.18
    "427.18"
    "427,18"
    "1,427.18"
    "1.427,18"

    into Decimal.
    """

    if value is None:
        return None

    if isinstance(value, bool):
        return None

    if isinstance(value, Decimal):
        return value if value.is_finite() else None

    if isinstance(value, (int, float)):

        try:
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except InvalidOperation:
            return None

    value = str(value).strip()

    if not value:
        return None

    value = re.sub(
        r"[^\d,.\-]",
        "",
        value
    )

    if not value:
        return None

    if "," in value and "." in value:

        if value.rfind(",") > value.rfind("."):

            value = (
                value.replace(".", "")
                .replace(",", ".")
            )

        else:

            value = value.replace(
                ",",
                ""
            )

    elif "," in value:

        value = value.replace(
            ",",
            "."
        )

    try:

        result = Decimal(value)

        return (
            result
            if result.is_finite()
            else None
        )

    except InvalidOperation:

        return None


# ==========================================================
# 22. SELECT MATERIAL UNIT PRICE
# ==========================================================

def select_material_unit_price(
    price_records,
    requested_plant
):

    """
    Selection rules:

    1. Only valuation types starting with
       BLOC- or BLOCK- are accepted.

    2. If BLOC- and BLOCK- both exist,
       BLOC- is preferred.

    3. Matching plant is preferred.

    4. Positive stock quantity is preferred.

    5. If several equally ranked prices remain,
       select only when their prices agree.
       Otherwise return ambiguous.

    No arbitrary price is selected.
    """

    candidates = []

    requested_plant = normalize_plant(
        requested_plant
    ).upper()

    for record in price_records:

        valuation_type = get_record_value(
            record,
            [
                "valuationType",
                "valuation_type",
                "valuationTypeName",
                "valuation",
                "bwtar"
            ]
        )

        if valuation_type is None:
            continue

        valuation_type = str(
            valuation_type
        ).strip().upper()

        matching_prefix = None

        for prefix in PRICE_VALUATION_PREFIXES:

            if valuation_type.startswith(
                prefix
            ):

                matching_prefix = prefix
                break

        if matching_prefix is None:
            continue

        price_value = get_record_value(
            record,
            [
                "price",
                "prices",
                "unitPrice",
                "unit_price",
                "materialPrice",
                "material_price",
                "standardPrice",
                "movingAveragePrice",
                "priceUSD",
                "priceUsd",
                "priceInUsd",
                "priceInUSD",
                "priceValue",
                "priceAmount",
                "unitPriceUSD",
                "unitPriceUsd",
                "verpr",
                "stprs"
            ]
        )

        unit_price = parse_price(
            price_value
        )

        if unit_price is None:
            continue

        plant = get_record_value(
            record,
            [
                "plant",
                "plantCode",
                "plantNumber",
                "werks"
            ]
        )

        plant = normalize_plant(
            plant
        ).upper()

        stock_quantity = get_record_value(
            record,
            [
                "stockQuantity",
                "stockQty",
                "quantity",
                "stock"
            ]
        )

        stock_quantity = parse_price(
            stock_quantity
        )

        currency = get_record_value(
            record,
            [
                "currency",
                "currencyCode",
                "priceCurrency",
                "waers"
            ]
        )

        # The screenshot labels prices in USD.
        # Missing currency is not assumed to
        # be USD for conversion purposes.

        plant_priority = (
            0
            if plant == requested_plant
            else 1
        )

        valuation_priority = (
            PRICE_VALUATION_PRIORITY[
                matching_prefix
            ]
        )

        stock_priority = (
            0
            if (
                stock_quantity is not None
                and stock_quantity > 0
            )
            else 1
        )

        candidates.append({

            "unit_price": unit_price,

            "valuation_type": valuation_type,

            "plant": plant,

            "currency": (
                str(currency).strip()
                if currency is not None
                else ""
            ),

            "priority": (
                plant_priority,
                valuation_priority,
                stock_priority
            )
        })

    if not candidates:

        return {
            "unit_price": None,
            "valuation_type": None,
            "currency": None,
            "status": "No BLOC/BLOCK price"
        }

    # Prefer exact plant matches when the
    # API provides plant information.

    exact_matches = [
        candidate
        for candidate in candidates
        if candidate["plant"] == requested_plant
    ]

    if exact_matches:

        candidates = exact_matches

    else:

        known_plants = {
            candidate["plant"]
            for candidate in candidates
            if candidate["plant"]
        }

        if known_plants:

            return {
                "unit_price": None,
                "valuation_type": None,
                "currency": None,
                "status": "Plant mismatch"
            }

    candidates.sort(
        key=lambda item: item["priority"]
    )

    best_priority = candidates[0][
        "priority"
    ]

    best_candidates = [
        item
        for item in candidates
        if item["priority"] == best_priority
    ]

    unique_prices = {
        item["unit_price"]
        for item in best_candidates
    }

    unique_currencies = {
        item["currency"].upper()
        for item in best_candidates
        if item["currency"]
    }

    if (
        len(unique_prices) > 1
        or len(unique_currencies) > 1
    ):

        return {
            "unit_price": None,
            "valuation_type": None,
            "currency": None,
            "status": "Ambiguous prices"
        }

    selected = best_candidates[0]

    return {

        "unit_price": selected["unit_price"],

        "valuation_type": selected[
            "valuation_type"
        ],

        "currency": selected[
            "currency"
        ],

        "status": "Success"
    }


# ==========================================================
# 23. FETCH PRICE FROM SCEF API
# ==========================================================

def fetch_material_price(
    session,
    material_number,
    plant,
    token
):

    headers = build_headers(
        token=token,
        origin=ORIGIN_URL
    )

    params = {

        "materialNumber": material_number,

        "country": COUNTRY,

        "plantId": plant
    }

    last_error = None

    for attempt in range(
        PRICE_MAX_RETRIES + 1
    ):

        try:

            response = session.get(
                MATERIAL_PRICE_ENDPOINT,
                headers=headers,
                params=params,
                timeout=PRICE_REQUEST_TIMEOUT
            )

            response.raise_for_status()

            data = response.json()

            records = extract_price_records(
                data
            )

            return select_material_unit_price(
                price_records=records,
                requested_plant=plant
            )

        except requests.exceptions.HTTPError as error:

            status_code = (
                error.response.status_code
                if error.response is not None
                else None
            )

            if status_code in (
                401,
                403
            ):
                raise

            if status_code not in (
                408,
                429,
                500,
                502,
                503,
                504
            ):
                raise

            last_error = error

        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError
        ) as error:

            last_error = error

        if attempt < PRICE_MAX_RETRIES:

            time.sleep(
                min(
                    2 ** (attempt + 1),
                    10
                )
            )

    raise RuntimeError(
        "Material price API request failed "
        f"for material {material_number}, "
        f"plant {plant}: {last_error}"
    )


# ==========================================================
# 24. GET UNIQUE MATERIALS FROM DATABASE
# ==========================================================

def get_material_price_targets(
    missing_only=False
):

    if not table_exists(
        "material_overview"
    ):
        return []

    material_col, plant_col = (
        get_material_columns()
    )

    if not material_col:

        raise ValueError(
            "Material number column not found "
            "in Material Overview."
        )

    if not plant_col:

        raise ValueError(
            "Plant column not found "
            "in Material Overview."
        )

    material_identifier = (
        quote_identifier(material_col)
    )

    plant_identifier = (
        quote_identifier(plant_col)
    )

    missing_condition = ""

    if missing_only:

        missing_condition = """
            AND NOT EXISTS (
                SELECT 1
                FROM material_price_cache c
                WHERE c.material_number =
                    TRIM(CAST(
                        m.{material_col} AS TEXT
                    ))
                  AND c.plant =
                    TRIM(CAST(
                        m.{plant_col} AS TEXT
                    ))
                  AND c.price_status = 'Success'
            )
        """.format(
            material_col=material_identifier,
            plant_col=plant_identifier
        )

    query = text(f"""
        SELECT DISTINCT
            TRIM(
                CAST(
                    m.{material_identifier}
                    AS TEXT
                )
            ) AS material_number,

            TRIM(
                CAST(
                    m.{plant_identifier}
                    AS TEXT
                )
            ) AS plant

        FROM material_overview m

        WHERE m.{material_identifier}
              IS NOT NULL

          AND m.{plant_identifier}
              IS NOT NULL

          AND TRIM(
                CAST(
                    m.{material_identifier}
                    AS TEXT
                )
              ) <> ''

          AND TRIM(
                CAST(
                    m.{plant_identifier}
                    AS TEXT
                )
              ) <> ''

          {missing_condition}

        ORDER BY
            material_number,
            plant
    """)

    with engine.connect() as conn:

        rows = conn.execute(
            query
        ).fetchall()

    return [
        (
            str(row[0]),
            str(row[1])
        )
        for row in rows
    ]


# ==========================================================
# 25. SAVE MATERIAL PRICES TO CACHE
# ==========================================================

def save_material_price_batch(
    price_results
):

    if not price_results:
        return

    query = text("""
        INSERT INTO material_price_cache (
            material_number,
            plant,
            unit_price,
            valuation_type,
            currency,
            price_status,
            last_updated
        )
        VALUES (
            :material_number,
            :plant,
            :unit_price,
            :valuation_type,
            :currency,
            :price_status,
            :last_updated
        )

        ON CONFLICT (
            material_number,
            plant
        )

        DO UPDATE SET

            unit_price =
                EXCLUDED.unit_price,

            valuation_type =
                EXCLUDED.valuation_type,

            currency =
                EXCLUDED.currency,

            price_status =
                EXCLUDED.price_status,

            last_updated =
                EXCLUDED.last_updated
    """)

    with engine.begin() as conn:

        conn.execute(
            query,
            price_results
        )


# ==========================================================
# 26. POPULATE UNIT PRICE COLUMN
# ==========================================================

def restore_cached_material_prices():

    if not table_exists(
        "material_overview"
    ):
        return 0

    ensure_material_price_column()

    material_col, plant_col = (
        get_material_columns()
    )

    if not material_col or not plant_col:

        raise ValueError(
            "Material number or plant "
            "column not found."
        )

    material_identifier = (
        quote_identifier(material_col)
    )

    plant_identifier = (
        quote_identifier(plant_col)
    )

    query = text(f"""
        UPDATE material_overview AS m

        SET "Unit price" = (
            SELECT c.unit_price
            FROM material_price_cache c

            WHERE c.material_number =
                TRIM(
                    CAST(
                        m.{material_identifier}
                        AS TEXT
                    )
                )

              AND c.plant =
                TRIM(
                    CAST(
                        m.{plant_identifier}
                        AS TEXT
                    )
                )

              AND c.price_status = 'Success'
        )
    """)

    with engine.begin() as conn:

        result = conn.execute(
            query
        )

    return result.rowcount


# ==========================================================
# 27. REFRESH MATERIAL UNIT PRICES
# ==========================================================

def refresh_material_unit_prices(
    token,
    missing_only=False,
    request_delay=PRICE_REQUEST_DELAY
):

    ensure_material_price_column()

    targets = get_material_price_targets(
        missing_only=missing_only
    )

    total = len(targets)

    if total == 0:

        restore_cached_material_prices()

        st.info(
            "No materials require price refresh."
        )

        return {
            "total": 0,
            "success": 0,
            "missing": 0,
            "failed": 0
        }

    progress = st.progress(0)

    status = st.empty()

    metrics_placeholder = st.empty()

    success_count = 0
    missing_count = 0
    failed_count = 0

    pending_results = []

    start_time = time.monotonic()

    with create_api_session() as session:

        for index, (
            material_number,
            plant
        ) in enumerate(
            targets,
            start=1
        ):

            status.info(
                f"Material {index:,}/{total:,} | "
                f"Material: {material_number} | "
                f"Plant: {plant}"
            )

            try:

                price_result = fetch_material_price(
                    session=session,
                    material_number=material_number,
                    plant=plant,
                    token=token
                )

                if (
                    price_result["status"]
                    == "Success"
                ):

                    success_count += 1

                else:

                    missing_count += 1

                pending_results.append({

                    "material_number": material_number,

                    "plant": plant,

                    "unit_price": price_result[
                        "unit_price"
                    ],

                    "valuation_type": price_result[
                        "valuation_type"
                    ],

                    "currency": price_result[
                        "currency"
                    ],

                    "price_status": price_result[
                        "status"
                    ],

                    "last_updated": datetime.now(
                        timezone.utc
                    )
                })

            except requests.exceptions.HTTPError as error:

                status_code = (
                    error.response.status_code
                    if error.response is not None
                    else None
                )

                if status_code in (
                    401,
                    403
                ):

                    if pending_results:

                        save_material_price_batch(
                            pending_results
                        )

                    restore_cached_material_prices()

                    raise RuntimeError(
                        "Material Price Bearer Token "
                        "is invalid or expired."
                    ) from error

                failed_count += 1

                logging.warning(
                    "Price request failed for "
                    "material %s plant %s: %s",
                    material_number,
                    plant,
                    error
                )

            except Exception as error:

                failed_count += 1

                logging.warning(
                    "Price request failed for "
                    "material %s plant %s: %s",
                    material_number,
                    plant,
                    error
                )

            # ------------------------------------------
            # PERIODIC DATABASE COMMIT
            # ------------------------------------------

            if (
                len(pending_results)
                >= PRICE_COMMIT_BATCH_SIZE
            ):

                save_material_price_batch(
                    pending_results
                )

                pending_results = []

            # ------------------------------------------
            # PROGRESS
            # ------------------------------------------

            progress.progress(
                index / total
            )

            elapsed = max(
                time.monotonic() - start_time,
                0.001
            )

            with metrics_placeholder.container():

                col1, col2, col3, col4 = (
                    st.columns(4)
                )

                col1.metric(
                    "Processed",
                    f"{index:,}/{total:,}"
                )

                col2.metric(
                    "Prices Found",
                    f"{success_count:,}"
                )

                col3.metric(
                    "No Matching Price",
                    f"{missing_count:,}"
                )

                col4.metric(
                    "API Failures",
                    f"{failed_count:,}"
                )

            if request_delay > 0:

                time.sleep(
                    request_delay
                )

    # ----------------------------------------------
    # SAVE REMAINING RESULTS
    # ----------------------------------------------

    if pending_results:

        save_material_price_batch(
            pending_results
        )

    # ----------------------------------------------
    # UPDATE MATERIAL OVERVIEW
    # ----------------------------------------------

    restore_cached_material_prices()

    elapsed = (
        time.monotonic() - start_time
    )

    status.success(
        "Material price refresh completed. "
        f"{success_count:,} prices found "
        f"in {elapsed:,.1f} seconds."
    )

    return {

        "total": total,

        "success": success_count,

        "missing": missing_count,

        "failed": failed_count
    }


# ==========================================================
# 28. MATERIAL PRICE STATISTICS
# ==========================================================

def get_material_price_statistics():

    if not table_exists(
        "material_overview"
    ):

        return {
            "total": 0,
            "priced": 0,
            "missing": 0
        }

    ensure_material_price_column()

    query = text("""
        SELECT
            COUNT(*) AS total,

            COUNT("Unit price") AS priced,

            COUNT(*) - COUNT("Unit price")
                AS missing

        FROM material_overview
    """)

    with engine.connect() as conn:

        row = conn.execute(
            query
        ).fetchone()

    return {

        "total": int(row[0] or 0),

        "priced": int(row[1] or 0),

        "missing": int(row[2] or 0)
    }


# ==========================================================
# 29. MATERIAL PRICE DIAGNOSTICS
# ==========================================================

def get_material_price_cache_overview():

    query = text("""
        SELECT
            price_status,
            COUNT(*) AS total
        FROM material_price_cache
        GROUP BY price_status
        ORDER BY total DESC
    """)

    with engine.connect() as conn:

        return pd.read_sql_query(
            query,
            conn
        )


def get_material_price_cache_sample():

    query = text("""
        SELECT
            material_number AS "Material Number",
            plant AS "Plant",
            unit_price AS "Unit price",
            valuation_type AS "Valuation Type",
            currency AS "Currency",
            price_status AS "Status",
            last_updated AS "Last Updated"

        FROM material_price_cache

        ORDER BY last_updated DESC

        LIMIT 1000
    """)

    with engine.connect() as conn:

        return pd.read_sql_query(
            query,
            conn
        )


# ==========================================================
# 30. CSV EXPORT
# ==========================================================

def export_database_to_csv(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return None

    where_clause, params = (
        build_sql_filter(
            table_name,
            search_term,
            recommendation
        )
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

        query = text(f"""
            SELECT *
            FROM {quote_identifier(table_name)}
            {where_clause}
            ORDER BY _scef_row_id
        """)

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

                writer.writerows(
                    rows
                )

        temp_file.close()

        return temp_path

    except Exception:

        temp_file.close()

        if os.path.exists(temp_path):
            os.remove(temp_path)

        raise


# ==========================================================
# 31. NAVIGATION
# ==========================================================

active_tab = st.segmented_control(
    "Navigation Tabs",
    [
        "Tracking WO",
        "Material Overview",
        "MRP Review"
    ],
    default="Tracking WO"
)

if active_tab is None:
    active_tab = "Tracking WO"

cfg = CONFIG[
    active_tab
]

st.header(
    cfg["title"]
)


# ==========================================================
# 32. ACTIVE API CONFIGURATION
# ==========================================================

api_url = cfg["endpoint"]

origin_url = ORIGIN_URL

country = COUNTRY

table_name = cfg["table"]

auth_token = get_api_token(
    cfg
)

material_price_token = (
    get_material_price_token()
)


# ==========================================================
# 33. SIDEBAR
# ==========================================================

with st.sidebar:

    st.header(
        "Refresh Data"
    )

    st.subheader(
        "API Authentication"
    )

    if auth_token:

        st.success(
            "Bearer Token Configured"
        )

    else:

        st.error(
            "Bearer Token Not Configured"
        )

    st.caption(
        f"Configure {cfg['token_secret']} "
        "in Streamlit Secrets."
    )

    st.divider()

    apply_filter = st.checkbox(
        "Apply Default Filter",
        value=False,
        disabled=(
            cfg["default_filter"] is None
        ),
        key=f"filter_{active_tab}"
    )

    batch_size = st.number_input(
        "Rows per API Call",
        min_value=100,
        max_value=cfg["max_batch_size"],
        value=cfg["default_batch_size"],
        step=100,
        key=f"batch_{active_tab}"
    )

    if active_tab == "Tracking WO":

        st.caption(
            "Tracking WO allows requests "
            "up to 10,000 records. "
            "Batch size is automatically "
            "reduced if the API times out."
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
        max_value=3.0,
        value=0.2,
        step=0.1,
        key=f"delay_{active_tab}"
    )

    refresh_data = st.button(
        cfg["button"],
        type="primary",
        use_container_width=True,
        disabled=not bool(
            auth_token
        ),
        key=f"refresh_{active_tab}"
    )

    # ======================================================
    # MATERIAL PRICE CONTROLS
    # ======================================================

    refresh_prices = False
    missing_prices_only = False

    if active_tab == "Material Overview":

        st.divider()

        st.subheader(
            "💰 Material Unit Prices"
        )

        if material_price_token:

            st.success(
                "Material Price Token Configured"
            )

        else:

            st.error(
                "Material Price Token Missing"
            )

        st.caption(
            "Secret: "
            "SCEF_MATERIAL_PRICE_BEARER_TOKEN"
        )

        st.caption(
            "Endpoint: "
            "/api/v1/material/material-price"
        )

        st.caption(
            "Accepted valuation types: "
            "BLOC-* and BLOCK-*"
        )

        missing_prices_only = st.checkbox(
            "Refresh only materials without "
            "a successful cached price",
            value=True,
            key="missing_prices_only"
        )

        price_delay = st.slider(
            "Delay Between Price Requests (sec)",
            min_value=0.0,
            max_value=2.0,
            value=PRICE_REQUEST_DELAY,
            step=0.05,
            key="price_request_delay"
        )

        refresh_prices = st.button(
            "💰 Refresh Unit Prices",
            type="primary",
            use_container_width=True,
            disabled=(
                not bool(material_price_token)
                or not table_exists(
                    "material_overview"
                )
            ),
            key="refresh_material_prices"
        )

        st.caption(
            "Unit prices are saved permanently "
            "in PostgreSQL and restored after "
            "future Material Overview refreshes."
        )

    st.divider()

    st.subheader(
        "Database Information"
    )

    st.metric(
        "Database Size",
        f"{get_database_size():.2f} MB"
    )

    st.caption(
        "Database: Shared PostgreSQL"
    )

    st.caption(
        "Saved records remain available "
        "without a SCEF Bearer Token."
    )


# ==========================================================
# 34. REFRESH MAIN DATABASE
# ==========================================================

if refresh_data:

    if not auth_token:

        st.error(
            "Bearer Token not configured."
        )

    else:

        filters = []

        if (
            apply_filter
            and cfg["default_filter"]
        ):

            filters = [
                cfg["default_filter"]
            ]

        headers = build_headers(
            token=auth_token,
            origin=origin_url
        )

        try:

            with st.spinner(
                "Extracting SCEF records..."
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
                "successfully saved to PostgreSQL."
            )

        except requests.exceptions.HTTPError as error:

            status_code = (
                error.response.status_code
                if error.response is not None
                else None
            )

            if status_code in (
                401,
                403
            ):

                st.error(
                    "Authentication failed. "
                    "Check the Bearer Token."
                )

            else:

                st.error(
                    "API request failed. "
                    f"HTTP status: {status_code}"
                )

            st.info(
                "Previously saved records "
                "were preserved."
            )

        except Exception as error:

            st.error(
                f"Extraction failed: {error}"
            )

            st.info(
                "Previously saved records "
                "were preserved."
            )


# ==========================================================
# 35. REFRESH MATERIAL PRICES
# ==========================================================

if (
    active_tab == "Material Overview"
    and refresh_prices
):

    if not material_price_token:

        st.error(
            "Material Price Bearer Token "
            "not configured."
        )

    else:

        try:

            with st.spinner(
                "Retrieving material unit prices..."
            ):

                price_summary = (
                    refresh_material_unit_prices(
                        token=material_price_token,
                        missing_only=missing_prices_only,
                        request_delay=price_delay
                    )
                )

            st.success(
                "Material price update completed."
            )

            col1, col2, col3 = (
                st.columns(3)
            )

            col1.metric(
                "Prices Retrieved",
                f"{price_summary['success']:,}"
            )

            col2.metric(
                "No Matching Price",
                f"{price_summary['missing']:,}"
            )

            col3.metric(
                "API Failures",
                f"{price_summary['failed']:,}"
            )

            if price_summary["failed"] > 0:

                st.warning(
                    "Some price requests failed. "
                    "Run the refresh again."
                )

        except Exception as error:

            st.error(
                "Material price refresh failed: "
                f"{error}"
            )

            st.info(
                "Previously saved prices "
                "were preserved."
            )


# ==========================================================
# 36. DATABASE OVERVIEW
# ==========================================================

if table_exists(
    table_name
):

    total_records = count_database_records(
        table_name
    )

    st.success(
        f"{total_records:,} records "
        "available in PostgreSQL."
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
    # 37. MATERIAL PRICE OVERVIEW
    # ======================================================

    if active_tab == "Material Overview":

        st.divider()

        st.subheader(
            "💰 Material Price Overview"
        )

        price_stats = (
            get_material_price_statistics()
        )

        col1, col2, col3 = (
            st.columns(3)
        )

        col1.metric(
            "Total Material Records",
            f"{price_stats['total']:,}"
        )

        col2.metric(
            "Records With Unit Price",
            f"{price_stats['priced']:,}"
        )

        col3.metric(
            "Records Without Unit Price",
            f"{price_stats['missing']:,}"
        )

        if price_stats["total"] > 0:

            completion_rate = (
                price_stats["priced"]
                / price_stats["total"]
            )

            st.progress(
                completion_rate
            )

            st.caption(
                "Material price coverage: "
                f"{completion_rate:.1%}"
            )

        with st.expander(
            "Material Price Cache Details"
        ):

            cache_overview = (
                get_material_price_cache_overview()
            )

            if not cache_overview.empty:

                st.dataframe(
                    cache_overview,
                    use_container_width=True,
                    hide_index=True
                )

            cache_sample = (
                get_material_price_cache_sample()
            )

            if not cache_sample.empty:

                st.dataframe(
                    cache_sample,
                    use_container_width=True,
                    hide_index=True,
                    height=350
                )

    # ======================================================
    # 38. SEARCH AND FILTER
    # ======================================================

    st.divider()

    st.subheader(
        "Search Database"
    )

    col_search, col_filter = (
        st.columns([3, 1])
    )

    with col_search:

        search_term = st.text_input(
            "Search All Columns",
            placeholder=(
                "WO number, material, description, "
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

    # ======================================================
    # 39. FILTERED RECORD COUNT
    # ======================================================

    filtered_count = (
        count_database_records(
            table_name,
            search_term,
            recommendation
        )
    )

    columns = get_table_columns(
        table_name
    )

    # ======================================================
    # 40. KPI METRICS
    # ======================================================

    col1, col2, col3 = (
        st.columns(3)
    )

    col1.metric(
        "Total Records",
        f"{total_records:,}"
    )

    col2.metric(
        "Filtered Records",
        f"{filtered_count:,}"
    )

    col3.metric(
        "Total Columns",
        len(columns)
        - (
            1
            if "_scef_row_id" in columns
            else 0
        )
    )

    st.divider()

    # ======================================================
    # 41. DATABASE PAGINATION
    # ======================================================

    st.subheader(
        "Database Records"
    )

    total_pages = max(
        1,
        math.ceil(
            filtered_count / PAGE_SIZE
        )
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
        st.session_state.get(
            filter_key
        )
        != current_filter
    ):

        st.session_state[
            filter_key
        ] = current_filter

        st.session_state[
            page_key
        ] = 1

    if page_key not in st.session_state:

        st.session_state[
            page_key
        ] = 1

    if (
        st.session_state[page_key]
        > total_pages
    ):

        st.session_state[
            page_key
        ] = total_pages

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

    page_df = page_df.drop(
        columns=["_scef_row_id"],
        errors="ignore"
    )

    # Put Unit price near Material Number
    # in Material Overview.

    if (
        active_tab == "Material Overview"
        and "Unit price" in page_df.columns
    ):

        material_col, plant_col = (
            get_material_columns()
        )

        ordered_columns = list(
            page_df.columns
        )

        ordered_columns.remove(
            "Unit price"
        )

        if (
            material_col
            and material_col in ordered_columns
        ):

            position = (
                ordered_columns.index(
                    material_col
                ) + 1
            )

        else:

            position = 0

        ordered_columns.insert(
            position,
            "Unit price"
        )

        page_df = page_df[
            ordered_columns
        ]

    st.caption(
        f"Page {page_number:,} "
        f"of {total_pages:,} | "
        f"{filtered_count:,} matching records"
    )

    if (
        active_tab == "Material Overview"
        and "Unit price" in page_df.columns
    ):

        st.dataframe(
            page_df,
            use_container_width=True,
            height=650,
            hide_index=True,
            column_config={
                "Unit price": (
                    st.column_config.NumberColumn(
                        "Unit price",
                        help=(
                            "Selected BLOC-/BLOCK- "
                            "valuation price. "
                            "Check source currency "
                            "in the price cache."
                        ),
                        format="%.2f"
                    )
                )
            }
        )

    else:

        st.dataframe(
            page_df,
            use_container_width=True,
            height=650,
            hide_index=True
        )

    # ======================================================
    # 42. CSV EXPORT
    # ======================================================

    st.divider()

    st.subheader(
        "Export Database Records"
    )

    export_key = (
        f"export_path_{active_tab}"
    )

    if st.button(
        "Prepare Filtered CSV",
        key=f"prepare_csv_{active_tab}"
    ):

        try:

            with st.spinner(
                "Preparing CSV export..."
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

                os.remove(
                    old_path
                )

            st.session_state[
                export_key
            ] = csv_path

            st.session_state[
                f"export_filter_{active_tab}"
            ] = (
                search_term,
                recommendation
            )

            st.success(
                "CSV export prepared successfully."
            )

        except Exception as error:

            st.error(
                f"CSV export failed: {error}"
            )

    csv_path = st.session_state.get(
        export_key
    )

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

        csv_size = os.path.getsize(
            csv_path
        )

        st.caption(
            "Prepared CSV size: "
            f"{csv_size / (1024 * 1024):.2f} MB"
        )

        if csv_size <= (
            20 * 1024 * 1024
        ):

            with open(
                csv_path,
                "rb"
            ) as csv_file:

                st.download_button(
                    "📥 Download Filtered CSV",
                    data=csv_file.read(),
                    file_name=(
                        f"{table_name}.csv"
                    ),
                    mime="text/csv",
                    use_container_width=True,
                    key=f"download_csv_{active_tab}"
                )

        else:

            st.warning(
                "CSV exceeds 20 MB. "
                "Use a dedicated authenticated "
                "download service for larger exports."
            )

else:

    st.warning(
        "No saved database records found."
    )

    st.info(
        "Configure the appropriate Bearer Token "
        "in Streamlit Secrets and refresh "
        "the dataset."
    )
