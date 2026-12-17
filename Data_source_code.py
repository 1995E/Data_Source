import os
import io
import csv
import json
import time
import uuid
import math
import re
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

# Required Streamlit Secrets:
#
# DATABASE_URL = "postgresql+psycopg2://..."
#
# SCEF_TRACKING_WO_BEARER_TOKEN = "..."
# SCEF_MATERIAL_BEARER_TOKEN = "..."
# SCEF_MRP_BEARER_TOKEN = "..."
# SCEF_MATERIAL_PRICE_BEARER_TOKEN = "..."
#
# Required packages:
#
# streamlit
# pandas
# requests
# sqlalchemy
# psycopg2-binary
# openpyxl

DATABASE_URL = st.secrets["DATABASE_URL"]

PAGE_SIZE = 1000
CSV_BATCH_SIZE = 5000
DB_INSERT_BATCH_SIZE = 500

API_CONNECT_TIMEOUT = 20
API_READ_TIMEOUT = 180
EXPORT_READ_TIMEOUT = 600

MAX_API_RETRIES = 3
MIN_API_BATCH_SIZE = 100

MAX_TRACKING_WO_BATCH_SIZE = 10000
MAX_STANDARD_BATCH_SIZE = 100000

# Material Price CSV exports are processed in chunks.
MATERIAL_PRICE_CHUNK_SIZE = 5000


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

        "token_secret": "SCEF_TRACKING_WO_BEARER_TOKEN",

        "default_batch_size": 2000,

        "max_batch_size": MAX_TRACKING_WO_BATCH_SIZE,

        "default_filter": None,

        "api_type": "paginated"
    },

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/material/availability-on-stock"
        ),

        "table": "material_overview",

        "button": "Refresh Materials",

        "token_secret": "SCEF_MATERIAL_BEARER_TOKEN",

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
        },

        "api_type": "paginated"
    },

    "MRP Review": {

        "title": "SCEF Planned Orders",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/mrp/list"
        ),

        "table": "planned_orders",

        "button": "Refresh Planned Orders",

        "token_secret": "SCEF_MRP_BEARER_TOKEN",

        "default_batch_size": 1000,

        "max_batch_size": MAX_STANDARD_BATCH_SIZE,

        "default_filter": {
            "name": "Planned Order Status",
            "selected": ["Opened"],
            "currentlyShown": 100
        },

        "api_type": "paginated"
    },

    "Material Price": {

        "title": "SCEF Material Price - BLOC Valuation",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/material/availability-on-stock/export"
        ),

        "table": "material_price",

        "button": "Refresh Material Prices",

        "token_secret": "SCEF_MATERIAL_PRICE_BEARER_TOKEN",

        "default_batch_size": 1000,

        "max_batch_size": MAX_STANDARD_BATCH_SIZE,

        "default_filter": None,

        "api_type": "export"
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
    "planned_orders",
    "material_price"
}


def validate_table_name(table_name):

    if table_name not in ALLOWED_TABLES:
        raise ValueError(
            f"Invalid database table: {table_name}"
        )

    return table_name


def quote_identifier(identifier):

    identifier = str(identifier)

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
                    if pd.isna(value)
                    else str(value)
                )
            )
        )

    return df


# ==========================================================
# 15. POSTGRESQL INSERT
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

    copy_sql = (
        f"COPY {quote_identifier(table_name)} "
        f"({quoted_columns}) FROM STDIN"
    )

    raw_connection = engine.raw_connection()

    fallback_required = False

    try:

        cursor = raw_connection.cursor()

        try:

            # ----------------------------------------------
            # PSYCOPG 3
            # ----------------------------------------------

            if hasattr(cursor, "copy"):

                with cursor.copy(copy_sql) as copy:

                    for row in df.itertuples(
                        index=False,
                        name=None
                    ):

                        copy.write_row(
                            tuple(
                                None if pd.isna(value) else str(value)
                                for value in row
                            )
                        )

                raw_connection.commit()
                return

            # ----------------------------------------------
            # PSYCOPG2
            # ----------------------------------------------

            elif hasattr(cursor, "copy_expert"):

                buffer = io.StringIO()

                writer = csv.writer(
                    buffer,
                    quoting=csv.QUOTE_MINIMAL,
                    lineterminator="\n"
                )

                # PostgreSQL CSV treats an unquoted empty
                # field as NULL. An explicitly quoted empty
                # string remains a literal empty string.

                for row in df.itertuples(
                    index=False,
                    name=None
                ):

                    values = []

                    for value in row:

                        if pd.isna(value):
                            values.append(None)
                        else:
                            values.append(str(value))

                    writer.writerow(values)

                buffer.seek(0)

                copy_csv_sql = (
                    f"COPY {quote_identifier(table_name)} "
                    f"({quoted_columns}) "
                    "FROM STDIN WITH "
                    "(FORMAT CSV, NULL '')"
                )

                cursor.copy_expert(
                    copy_csv_sql,
                    buffer
                )

                raw_connection.commit()

                buffer.close()
                return

            else:

                fallback_required = True
                raw_connection.rollback()

        finally:

            cursor.close()

    except Exception:

        raw_connection.rollback()
        raise

    finally:

        raw_connection.close()

    # ----------------------------------------------
    # SQLALCHEMY FALLBACK
    # ----------------------------------------------

    if fallback_required:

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

            if status_code in (401, 403):
                raise

            retryable = status_code in (
                408,
                413,
                429,
                500,
                502,
                503,
                504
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
# 17. SHARED STAGING TABLE UTILITIES
# ==========================================================

def create_staging_table(
    staging_table,
    columns
):

    if not columns:
        raise ValueError(
            "Cannot create a staging table without columns."
        )

    if "_scef_row_id" in columns:
        raise ValueError(
            "Reserved column name conflict."
        )

    column_definitions = ", ".join(
        f"{quote_identifier(col)} TEXT"
        for col in columns
    )

    with engine.begin() as conn:

        conn.execute(text(f"""
            CREATE TABLE {quote_identifier(staging_table)}
            (
                _scef_row_id BIGINT
                GENERATED ALWAYS AS IDENTITY
                PRIMARY KEY,
                {column_definitions}
            )
        """))


def add_staging_columns(
    staging_table,
    new_columns
):

    if not new_columns:
        return

    with engine.begin() as conn:

        for col in new_columns:

            conn.execute(text(f"""
                ALTER TABLE
                {quote_identifier(staging_table)}
                ADD COLUMN
                {quote_identifier(col)} TEXT
            """))


def finalize_staging_table(
    staging_table,
    table_name,
    total_records,
    pages_fetched
):

    validate_table_name(table_name)

    with engine.begin() as conn:

        conn.execute(
            text("""
                SELECT pg_advisory_xact_lock(
                    hashtext(:table_name)
                )
            """),
            {"table_name": table_name}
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
                "pages_fetched": pages_fetched
            }
        )


def remove_staging_table(staging_table):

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


# ==========================================================
# 18. PAGINATED API EXTRACTION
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

                current_batch_size = actual_request_size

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
                        "API returned more records than "
                        "the requested page size."
                    )

                # ------------------------------------------
                # DETECT REPEATED PAGES
                # ------------------------------------------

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
                    and page_signature == previous_page_signature
                ):

                    raise ValueError(
                        "API returned an identical consecutive "
                        "page. Pagination may not be working. "
                        "Existing database preserved."
                    )

                previous_page_signature = page_signature

                # ------------------------------------------
                # NORMALIZE RECORDS
                # ------------------------------------------

                batch_df = normalize_api_batch(items)

                # ------------------------------------------
                # CREATE STAGING TABLE
                # ------------------------------------------

                if not staging_created:

                    all_columns = list(batch_df.columns)

                    create_staging_table(
                        staging_table,
                        all_columns
                    )

                    staging_created = True

                # ------------------------------------------
                # ADD NEW COLUMNS
                # ------------------------------------------

                new_columns = [
                    col
                    for col in batch_df.columns
                    if col not in all_columns
                ]

                if new_columns:

                    add_staging_columns(
                        staging_table,
                        new_columns
                    )

                    all_columns.extend(new_columns)

                # ------------------------------------------
                # INSERT DATA
                # ------------------------------------------

                batch_df = batch_df.reindex(
                    columns=all_columns
                )

                copy_dataframe_to_postgresql(
                    batch_df,
                    staging_table
                )

                batch_count = len(batch_df)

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

                # ------------------------------------------
                # PROGRESS METRICS
                # ------------------------------------------

                with metrics_placeholder.container():

                    col1, col2, col3, col4 = st.columns(4)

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

                status.info(
                    f"Page {pages:,} completed | "
                    f"{total_records:,} records saved | "
                    f"Offset {offset:,}"
                )

                # ------------------------------------------
                # UPDATE PROGRESS
                # ------------------------------------------

                if api_total_records is not None:

                    if total_records > api_total_records:

                        raise ValueError(
                            "API returned more records than "
                            "its reported total."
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

                progress.progress(progress_value)

                # ------------------------------------------
                # CHECK COMPLETION
                # ------------------------------------------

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
                f"Extraction stopped after {pages:,} pages. "
                "Existing database preserved. "
                "Set Max Pages to 0 for a complete refresh."
            )

        # ----------------------------------------------
        # ATOMIC TABLE REPLACEMENT
        # ----------------------------------------------

        finalize_staging_table(
            staging_table=staging_table,
            table_name=table_name,
            total_records=total_records,
            pages_fetched=pages
        )

        progress.progress(1.0)

        elapsed = time.monotonic() - start_time

        status.success(
            f"Extraction completed successfully. "
            f"{total_records:,} records saved "
            f"in {elapsed:,.1f} seconds."
        )

        return total_records

    except Exception:

        if staging_created:
            remove_staging_table(staging_table)

        raise


# ==========================================================
# 19. MATERIAL PRICE COLUMN IDENTIFICATION
# ==========================================================

def find_valuation_column(df):

    """
    Detect common names for the valuation type field.

    Examples:
        Valuation Type
        ValuationType
        valuation_type
        BWTAR
    """

    normalized_columns = {}

    for col in df.columns:

        normalized = re.sub(
            r"[^a-z0-9]",
            "",
            str(col).lower()
        )

        normalized_columns[normalized] = col

    candidates = [
        "valuationtype",
        "valuationtyp",
        "bwtar"
    ]

    for candidate in candidates:

        if candidate in normalized_columns:
            return normalized_columns[candidate]

    raise ValueError(
        "Valuation Type column not found. "
        f"Available columns: {list(df.columns)}"
    )


# ==========================================================
# 20. MATERIAL PRICE BLOC FILTER
# ==========================================================

def filter_bloc_materials(df):

    """
    Retain only records where valuation type
    starts with BLOC-.

    Examples:
        BLOC-17
        BLOC-18
        BLOC-20
    """

    if df.empty:
        return df

    valuation_column = find_valuation_column(df)

    valuation_values = (
        df[valuation_column]
        .astype("string")
        .str.strip()
        .str.upper()
    )

    mask = valuation_values.str.match(
        r"^BLOC-",
        na=False
    )

    return df.loc[mask].copy()


# ==========================================================
# 21. MATERIAL PRICE EXPORT DOWNLOAD
# ==========================================================

def download_material_price_export(
    url,
    token,
    country
):

    """
    Download the SCEF Material Price export.

    Supported response formats:
        CSV
        XLSX
        XLS
        JSON

    The response is first downloaded to a temporary
    file to avoid buffering the entire HTTP response
    in memory.
    """

    headers = build_headers(
        token=token,
        origin=ORIGIN_URL
    )

    headers["Accept"] = (
        "text/csv, "
        "application/vnd.openxmlformats-"
        "officedocument.spreadsheetml.sheet, "
        "application/vnd.ms-excel, "
        "application/json, */*"
    )

    temp_file = tempfile.NamedTemporaryFile(
        mode="wb",
        suffix=".download",
        delete=False
    )

    temp_path = temp_file.name
    temp_file.close()

    try:

        with create_api_session() as session:

            with session.get(
                url,
                headers=headers,
                params={"country": country},
                timeout=(
                    API_CONNECT_TIMEOUT,
                    EXPORT_READ_TIMEOUT
                ),
                stream=True
            ) as response:

                response.raise_for_status()

                content_type = (
                    response.headers.get(
                        "Content-Type",
                        ""
                    ).lower()
                )

                with open(temp_path, "wb") as output:

                    for chunk in response.iter_content(
                        chunk_size=1024 * 1024
                    ):

                        if chunk:
                            output.write(chunk)

        if os.path.getsize(temp_path) == 0:

            raise ValueError(
                "Material Price export returned an empty file."
            )

        with open(temp_path, "rb") as file:

            signature = file.read(8)

        # ----------------------------------------------
        # XLSX
        # ----------------------------------------------

        if signature.startswith(b"PK\x03\x04"):

            df = pd.read_excel(
                temp_path,
                engine="openpyxl",
                dtype=str
            )

            return df, temp_path, "excel"

        # ----------------------------------------------
        # LEGACY XLS
        # ----------------------------------------------

        if signature.startswith(b"\xd0\xcf\x11\xe0"):

            df = pd.read_excel(
                temp_path,
                dtype=str
            )

            return df, temp_path, "excel"

        # ----------------------------------------------
        # JSON
        # ----------------------------------------------

        if (
            "json" in content_type
            or signature.lstrip().startswith((b"{", b"["))
        ):

            with open(
                temp_path,
                "r",
                encoding="utf-8-sig"
            ) as file:

                payload = json.load(file)

            items = extract_api_items(payload)

            df = pd.DataFrame(items)

            return df, temp_path, "json"

        # ----------------------------------------------
        # CSV
        # ----------------------------------------------

        return None, temp_path, "csv"

    except Exception:

        if os.path.exists(temp_path):
            os.remove(temp_path)

        raise


# ==========================================================
# 22. MATERIAL PRICE EXTRACTION TO POSTGRESQL
# ==========================================================

def refresh_material_price(
    token,
    country=COUNTRY
):

    """
    Download Material Price data.

    Keep only BLOC-* valuation types.

    Save results to PostgreSQL using a staging table.

    Previously saved data is preserved if the
    extraction or database insertion fails.
    """

    table_name = "material_price"

    staging_table = (
        f"_staging_material_price_"
        f"{uuid.uuid4().hex[:12]}"
    )

    staging_created = False
    temp_path = None

    total_source_records = 0
    total_bloc_records = 0
    batches_processed = 0

    all_columns = []

    progress = st.progress(0)

    status = st.empty()

    metrics_placeholder = st.empty()

    start_time = time.monotonic()

    try:

        status.info(
            "Downloading Material Price export from SCEF..."
        )

        (
            export_df,
            temp_path,
            export_format
        ) = download_material_price_export(
            url=CONFIG["Material Price"]["endpoint"],
            token=token,
            country=country
        )

        status.info(
            f"Export downloaded successfully. "
            f"Detected format: {export_format.upper()}."
        )

        # ----------------------------------------------
        # BUILD DATA ITERATOR
        # ----------------------------------------------

        if export_format == "csv":

            # Determine separator using a sample.
            with open(
                temp_path,
                "r",
                encoding="utf-8-sig",
                errors="replace"
            ) as sample_file:

                sample = sample_file.read(65536)

            try:

                dialect = csv.Sniffer().sniff(
                    sample,
                    delimiters=",;\t|"
                )

                separator = dialect.delimiter

            except csv.Error:

                separator = ","

            data_iterator = pd.read_csv(
                temp_path,
                encoding="utf-8-sig",
                sep=separator,
                dtype=str,
                chunksize=MATERIAL_PRICE_CHUNK_SIZE,
                keep_default_na=False,
                on_bad_lines="error"
            )

        else:

            # Excel and JSON are already loaded into
            # a DataFrame by the export parser.

            data_iterator = (
                export_df.iloc[
                    start:start + MATERIAL_PRICE_CHUNK_SIZE
                ]
                for start in range(
                    0,
                    len(export_df),
                    MATERIAL_PRICE_CHUNK_SIZE
                )
            )

        # ----------------------------------------------
        # PROCESS EXPORT BATCHES
        # ----------------------------------------------

        for source_df in data_iterator:

            if source_df.empty:
                continue

            total_source_records += len(source_df)

            # ------------------------------------------
            # FILTER VALUATION TYPE
            # ------------------------------------------

            bloc_df = filter_bloc_materials(
                source_df
            )

            batches_processed += 1

            if bloc_df.empty:
                continue

            # ------------------------------------------
            # NORMALIZE DATA
            # ------------------------------------------

            bloc_df = normalize_api_batch(
                bloc_df.to_dict("records")
            )

            if bloc_df.empty:
                continue

            # ------------------------------------------
            # CREATE STAGING TABLE
            # ------------------------------------------

            if not staging_created:

                all_columns = list(
                    bloc_df.columns
                )

                create_staging_table(
                    staging_table,
                    all_columns
                )

                staging_created = True

            # ------------------------------------------
            # HANDLE NEW COLUMNS
            # ------------------------------------------

            new_columns = [
                col
                for col in bloc_df.columns
                if col not in all_columns
            ]

            if new_columns:

                add_staging_columns(
                    staging_table,
                    new_columns
                )

                all_columns.extend(
                    new_columns
                )

            bloc_df = bloc_df.reindex(
                columns=all_columns
            )

            # ------------------------------------------
            # INSERT BLOC RECORDS
            # ------------------------------------------

            for start in range(
                0,
                len(bloc_df),
                DB_INSERT_BATCH_SIZE
            ):

                insert_batch = bloc_df.iloc[
                    start:start + DB_INSERT_BATCH_SIZE
                ]

                copy_dataframe_to_postgresql(
                    insert_batch,
                    staging_table
                )

            total_bloc_records += len(
                bloc_df
            )

            elapsed = max(
                time.monotonic() - start_time,
                0.001
            )

            records_per_second = (
                total_source_records / elapsed
            )

            # ------------------------------------------
            # METRICS
            # ------------------------------------------

            with metrics_placeholder.container():

                col1, col2, col3, col4 = st.columns(4)

                col1.metric(
                    "Source Records",
                    f"{total_source_records:,}"
                )

                col2.metric(
                    "BLOC Records",
                    f"{total_bloc_records:,}"
                )

                col3.metric(
                    "Batches Processed",
                    f"{batches_processed:,}"
                )

                col4.metric(
                    "Records / Second",
                    f"{records_per_second:,.1f}"
                )

            status.info(
                f"Processed {total_source_records:,} "
                f"source records | "
                f"{total_bloc_records:,} BLOC-* "
                "records retained."
            )

            # Export total may not be provided.
            # Keep progress below 100% until
            # database replacement is complete.

            progress.progress(
                min(
                    batches_processed / (
                        batches_processed + 1
                    ),
                    0.95
                )
            )

        # ----------------------------------------------
        # VALIDATE RESULTS
        # ----------------------------------------------

        if total_source_records == 0:

            raise ValueError(
                "Material Price export contained no records. "
                "Existing database preserved."
            )

        if total_bloc_records == 0:

            raise ValueError(
                "No records with valuation type BLOC-* "
                "were found. Existing database preserved."
            )

        # ----------------------------------------------
        # ATOMIC DATABASE REPLACEMENT
        # ----------------------------------------------

        finalize_staging_table(
            staging_table=staging_table,
            table_name=table_name,
            total_records=total_bloc_records,
            pages_fetched=batches_processed
        )

        progress.progress(1.0)

        elapsed = time.monotonic() - start_time

        status.success(
            "Material Price extraction completed. "
            f"{total_bloc_records:,} BLOC-* records "
            f"saved from {total_source_records:,} "
            f"source records in {elapsed:,.1f} seconds."
        )

        return total_bloc_records

    except Exception:

        if staging_created:

            remove_staging_table(
                staging_table
            )

        raise

    finally:

        if (
            temp_path
            and os.path.exists(temp_path)
        ):

            try:
                os.remove(temp_path)

            except OSError:
                logging.exception(
                    "Unable to remove temporary export file."
                )


# ==========================================================
# 23. CSV EXPORT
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

            writer = csv.writer(temp_file)

            writer.writerow(
                [
                    col
                    for col in result.keys()
                    if col != "_scef_row_id"
                ]
            )

            result_columns = list(
                result.keys()
            )

            included_indexes = [
                index
                for index, col in enumerate(result_columns)
                if col != "_scef_row_id"
            ]

            while True:

                rows = result.fetchmany(
                    CSV_BATCH_SIZE
                )

                if not rows:
                    break

                for row in rows:

                    writer.writerow(
                        [
                            row[index]
                            for index in included_indexes
                        ]
                    )

        temp_file.close()

        return temp_path

    except Exception:

        temp_file.close()

        if os.path.exists(temp_path):
            os.remove(temp_path)

        raise


# ==========================================================
# 24. NAVIGATION
# ==========================================================

active_tab = st.segmented_control(
    "Navigation Tabs",
    [
        "Tracking WO",
        "Material Overview",
        "MRP Review",
        "Material Price"
    ],
    default="Tracking WO"
)

if active_tab is None:
    active_tab = "Tracking WO"

cfg = CONFIG[active_tab]

st.header(
    cfg["title"]
)


# ==========================================================
# 25. ACTIVE API CONFIGURATION
# ==========================================================

api_url = cfg["endpoint"]

origin_url = ORIGIN_URL

country = COUNTRY

table_name = cfg["table"]

auth_token = get_api_token(cfg)

is_export_api = (
    cfg["api_type"] == "export"
)


# ==========================================================
# 26. SIDEBAR
# ==========================================================

with st.sidebar:

    st.header("Refresh Data")

    st.subheader("API Authentication")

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

    # ----------------------------------------------
    # MATERIAL PRICE SETTINGS
    # ----------------------------------------------

    if is_export_api:

        st.subheader(
            "Material Price Extraction"
        )

        st.info(
            "The Material Price tab uses the "
            "SCEF export endpoint."
        )

        st.caption(
            "Only records with Valuation Type "
            "starting with BLOC- will be saved."
        )

        st.caption(
            "Examples: BLOC-17, BLOC-18, BLOC-20."
        )

        st.caption(
            "The export is downloaded using GET. "
            "CSV files are processed in chunks."
        )

        apply_filter = False
        batch_size = 0
        max_pages = 0
        delay_sec = 0

    # ----------------------------------------------
    # PAGINATED API SETTINGS
    # ----------------------------------------------

    else:

        apply_filter = st.checkbox(
            "Apply Default Filter",
            value=False,
            disabled=cfg["default_filter"] is None,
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
                "Tracking WO allows requests up to "
                "10,000 records. The application "
                "automatically reduces batch size "
                "if the API times out."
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

    # ----------------------------------------------
    # REFRESH BUTTON
    # ----------------------------------------------

    refresh_data = st.button(
        cfg["button"],
        type="primary",
        use_container_width=True,
        disabled=not bool(auth_token),
        key=f"refresh_{active_tab}"
    )

    st.divider()

    # ----------------------------------------------
    # DATABASE INFORMATION
    # ----------------------------------------------

    st.subheader(
        "Database Information"
    )

    try:

        st.metric(
            "Database Size",
            f"{get_database_size():.2f} MB"
        )

    except Exception as error:

        st.warning(
            f"Database size unavailable: {error}"
        )

    st.caption(
        "Database: Shared PostgreSQL"
    )

    st.caption(
        "Saved records remain available without "
        "a SCEF Bearer Token."
    )


# ==========================================================
# 27. REFRESH DATABASE
# ==========================================================

if refresh_data:

    if not auth_token:

        st.error(
            "Bearer Token not configured."
        )

    else:

        filters = []

        if (
            not is_export_api
            and apply_filter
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

                # --------------------------------------
                # MATERIAL PRICE EXPORT
                # --------------------------------------

                if is_export_api:

                    total_saved = refresh_material_price(
                        token=auth_token,
                        country=country
                    )

                # --------------------------------------
                # STANDARD PAGINATED APIS
                # --------------------------------------

                else:

                    total_saved = fetch_and_save_to_postgresql(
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
                "saved to PostgreSQL."
            )

        except requests.exceptions.HTTPError as error:

            status_code = (
                error.response.status_code
                if error.response is not None
                else None
            )

            if status_code in (401, 403):

                st.error(
                    "Authentication failed. "
                    "Check the Bearer Token."
                )

            else:

                st.error(
                    f"API request failed. "
                    f"HTTP status: {status_code}"
                )

            st.info(
                "Previously saved records were preserved."
            )

        except Exception as error:

            st.error(
                f"Extraction failed: {error}"
            )

            st.info(
                "Previously saved records were preserved."
            )


# ==========================================================
# 28. DATABASE OVERVIEW
# ==========================================================

if table_exists(table_name):

    total_records = count_database_records(
        table_name
    )

    st.success(
        f"{total_records:,} records available "
        "in PostgreSQL."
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
    # 29. SEARCH AND FILTER
    # ======================================================

    st.subheader(
        "Search Database"
    )

    col_search, col_filter = st.columns(
        [3, 1]
    )

    with col_search:

        search_term = st.text_input(
            "Search All Columns",
            placeholder=(
                "WO number, material, description, "
                "plant, valuation type..."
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

        elif active_tab == "Material Price":

            st.info(
                "Valuation Type: BLOC-*"
            )

    # ======================================================
    # 30. FILTERED RECORD COUNT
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
    # 31. KPI METRICS
    # ======================================================

    col1, col2, col3 = st.columns(3)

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
        len(columns) - (
            1 if "_scef_row_id" in columns else 0
        )
    )

    st.divider()

    # ======================================================
    # 32. DATABASE PAGINATION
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

    page_key = f"page_{active_tab}"

    filter_key = f"last_filter_{active_tab}"

    current_filter = (
        search_term,
        recommendation
    )

    if (
        st.session_state.get(filter_key)
        != current_filter
    ):

        st.session_state[filter_key] = current_filter

        st.session_state[page_key] = 1

    if page_key not in st.session_state:

        st.session_state[page_key] = 1

    if st.session_state[page_key] > total_pages:

        st.session_state[page_key] = total_pages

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
    # 33. CSV EXPORT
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

                csv_path = export_database_to_csv(
                    table_name=table_name,
                    search_term=search_term,
                    recommendation=recommendation
                )

                old_path = st.session_state.get(
                    export_key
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
            f"Prepared CSV size: "
            f"{csv_size / (1024 * 1024):.2f} MB"
        )

        if csv_size <= 20 * 1024 * 1024:

            with open(
                csv_path,
                "rb"
            ) as csv_file:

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
        "in Streamlit Secrets and refresh the dataset."
    )
