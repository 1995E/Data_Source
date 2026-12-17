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

# Required Streamlit Secrets:
#
# DATABASE_URL = "postgresql+psycopg2://..."
#
# SCEF_TRACKING_WO_BEARER_TOKEN = "..."
# SCEF_MATERIAL_BEARER_TOKEN = "..."
# SCEF_MRP_BEARER_TOKEN = "..."
# SCEF_COMPLETE_MATERIAL_BEARER_TOKEN = "..."

DATABASE_URL = st.secrets["DATABASE_URL"]

PAGE_SIZE = 1000
CSV_BATCH_SIZE = 5000
DB_INSERT_BATCH_SIZE = 500

EXCEL_BATCH_SIZE = 2000

API_CONNECT_TIMEOUT = 20
API_READ_TIMEOUT = 180
EXPORT_READ_TIMEOUT = 600

MAX_API_RETRIES = 3
MIN_API_BATCH_SIZE = 100

MAX_TRACKING_WO_BATCH_SIZE = 10000
MAX_STANDARD_BATCH_SIZE = 100000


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

        "default_filter": None,

        "response_type": "json"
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
        },

        "response_type": "json"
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
        },

        "response_type": "json"
    },

    # ======================================================
    # NEW TAB: COMPLETE MATERIAL OVERVIEW
    # ======================================================

    "Complete Material Overview": {

        "title": "SCEF Complete Material Overview",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/material/"
            "availability-on-stock/export"
        ),

        "table": "complete_material_overview",

        "button": "Refresh Complete Material Overview",

        "token_secret": (
            "SCEF_COMPLETE_MATERIAL_BEARER_TOKEN"
        ),

        "default_batch_size": 2000,

        "max_batch_size": 10000,

        "default_filter": None,

        "response_type": "excel"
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
    "complete_material_overview"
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

    try:

        cursor = raw_connection.cursor()

        try:

            # PSYCOPG 3

            if hasattr(cursor, "copy"):

                with cursor.copy(copy_sql) as copy:

                    for row in df.itertuples(
                        index=False,
                        name=None
                    ):

                        copy.write_row(
                            tuple(
                                None if value is None else str(value)
                                for value in row
                            )
                        )

                raw_connection.commit()
                return

            # PSYCOPG2

            elif hasattr(cursor, "copy_expert"):

                buffer = io.StringIO()

                writer = csv.writer(
                    buffer,
                    quoting=csv.QUOTE_MINIMAL,
                    lineterminator="\n"
                )

                # Empty unquoted fields represent SQL NULL.
                # Literal empty strings are quoted.

                for row in df.itertuples(
                    index=False,
                    name=None
                ):

                    writer.writerow([
                        None if value is None else str(value)
                        for value in row
                    ])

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

                raw_connection.rollback()

        finally:
            cursor.close()

    except Exception:
        raw_connection.rollback()
        raise

    finally:
        raw_connection.close()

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
# 16. SHARED STAGING TABLE UTILITIES
# ==========================================================

def create_staging_table(
    staging_table,
    columns
):

    if not columns:
        raise ValueError(
            "Cannot create table without columns."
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
            CREATE TABLE
            {quote_identifier(staging_table)}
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


def replace_database_table(
    staging_table,
    table_name,
    total_records,
    pages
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
                "pages_fetched": pages
            }
        )


def cleanup_staging_table(staging_table):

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
                408, 413, 429, 500, 502, 503, 504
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
# 18. JSON API EXTRACTION TO POSTGRESQL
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
                        "page. Existing database preserved."
                    )

                previous_page_signature = page_signature

                batch_df = normalize_api_batch(items)

                if not staging_created:

                    all_columns = list(batch_df.columns)

                    create_staging_table(
                        staging_table,
                        all_columns
                    )

                    staging_created = True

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
                    f"{total_records:,} records saved"
                )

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

                if (
                    api_total_records is not None
                    and total_records >= api_total_records
                ):
                    extraction_complete = True
                    break

                if delay > 0:
                    time.sleep(delay)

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

        replace_database_table(
            staging_table,
            table_name,
            total_records,
            pages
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
            cleanup_staging_table(staging_table)

        raise


# ==========================================================
# 19. NEW: COMPLETE MATERIAL EXPORT PAYLOAD
# ==========================================================

def build_complete_material_payload():

    """
    Payload based on the SCEF browser request.

    The export endpoint returns an Excel workbook.

    materialPrice=True requests material price
    information in the export.
    """

    filter_names = [
        "Material number",
        "FLOC",
        "Material description",
        "Manufacturer name",
        "Manufacturer part number",
        "Material group",
        "Material discipline",
        "Unit",
        "Criticality",
        "Plant Code",
        "Plant",
        "Critical Part",
        "Storage bin",
        "FASD",
        "Availability status",
        "Blocking status",
        "Gest",
        "MRPType",
        "MRP GRP",
        "Reserved Stock",
        "Stock qty",
        "Blocked Stock Qty",
        "Safety",
        "Min",
        "Max",
        "Deletion status",
        "Material Regime"
    ]

    predefined_filters = {
        "Material number",
        "FLOC",
        "Material description",
        "Manufacturer name",
        "Manufacturer part number",
        "Plant Code",
        "Availability status",
        "Deletion status"
    }

    current_filters = []

    for name in filter_names:

        current_filters.append({
            "name": name,
            "selected": [],
            "currentlyShown": 100,
            "label": name,
            "isPredefined": name in predefined_filters,
            "selectedNot": [],
            "values": None,
            "filtered": None
        })

    # The browser request applies these availability
    # statuses to the exported material dataset.

    for item in current_filters:

        if item["name"] == "Availability status":

            item["selected"] = [
                "At stock mini",
                "Missing",
                "OK"
            ]

    columns_to_export = [
        "Material n°",
        "Material description",
        "Manufacturer name",
        "Manufacturer P/N",
        "Material group",
        "Material discipline",
        "Unit",
        "Material Regime",
        "Criticality",
        "Plant code",
        "Plant",
        "Critical part",
        "Storage bin",
        "FASD",
        "Availability status",
        "Blocking status",
        "Gest",
        "MRP Type",
        "MRP GRP",
        "Blocked Stock Qty",
        "Safety",
        "Min",
        "Max",
        "Stock Quantity",
        "Item Price",
        "Stock Value",
        "Valuation Type",
        "Price Controller"
    ]

    return {
        "currentFilters": current_filters,
        "columnTitlesToExport": columns_to_export,
        "materialPrice": True
    }


# ==========================================================
# 20. NEW: DOWNLOAD COMPLETE MATERIAL EXCEL
# ==========================================================

def download_complete_material_excel(
    url,
    headers,
    country,
    status_placeholder
):

    payload = build_complete_material_payload()

    request_headers = headers.copy()

    request_headers["Accept"] = (
        "application/vnd.openxmlformats-"
        "officedocument.spreadsheetml.sheet,"
        "application/octet-stream,*/*"
    )

    params = {
        "country": country
    }

    temp_file = tempfile.NamedTemporaryFile(
        suffix=".xlsx",
        delete=False
    )

    temp_path = temp_file.name
    temp_file.close()

    try:

        status_placeholder.info(
            "Requesting complete material Excel "
            "export from SCEF..."
        )

        with create_api_session() as session:

            for attempt in range(
                1,
                MAX_API_RETRIES + 2
            ):

                try:

                    with session.post(
                        url,
                        headers=request_headers,
                        params=params,
                        json=payload,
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

                        if (
                            "json" in content_type
                            or "text/html" in content_type
                        ):

                            raise ValueError(
                                "SCEF did not return an Excel "
                                "file. Check the token, "
                                "endpoint and export payload."
                            )

                        downloaded_bytes = 0

                        with open(temp_path, "wb") as file:

                            for chunk in response.iter_content(
                                chunk_size=1024 * 1024
                            ):

                                if chunk:

                                    file.write(chunk)

                                    downloaded_bytes += len(
                                        chunk
                                    )

                        if downloaded_bytes == 0:
                            raise ValueError(
                                "SCEF returned an empty file."
                            )

                    # XLSX files are ZIP containers.
                    # Validate the file signature.

                    with open(temp_path, "rb") as file:
                        signature = file.read(4)

                    if signature != b"PK\x03\x04":

                        raise ValueError(
                            "Downloaded response is not "
                            "a valid XLSX file."
                        )

                    status_placeholder.success(
                        "Excel downloaded successfully | "
                        f"{downloaded_bytes / (1024 * 1024):.2f} MB"
                    )

                    return temp_path

                except requests.exceptions.HTTPError as error:

                    status_code = (
                        error.response.status_code
                        if error.response is not None
                        else None
                    )

                    if status_code in (401, 403):
                        raise

                    if status_code not in (
                        408, 429, 500, 502, 503, 504
                    ):
                        raise

                    if attempt > MAX_API_RETRIES:
                        raise

                except (
                    requests.exceptions.Timeout,
                    requests.exceptions.ConnectionError
                ):

                    if attempt > MAX_API_RETRIES:
                        raise

                status_placeholder.warning(
                    f"Retrying Excel download: "
                    f"{attempt}/{MAX_API_RETRIES}"
                )

                time.sleep(
                    min(2 ** attempt, 8)
                )

    except Exception:

        if os.path.exists(temp_path):
            os.remove(temp_path)

        raise


# ==========================================================
# 21. NEW: IMPORT COMPLETE MATERIAL EXCEL TO POSTGRESQL
# ==========================================================

def import_complete_material_excel(
    excel_path,
    table_name,
    batch_size=2000
):

    """
    Reads the Excel workbook in batches using openpyxl.

    The complete workbook is not loaded into a
    single pandas DataFrame.

    All records are inserted into a staging table.

    The existing database table is replaced only
    after successful processing.
    """

    from openpyxl import load_workbook

    validate_table_name(table_name)

    staging_table = (
        f"_staging_{table_name}_"
        f"{uuid.uuid4().hex[:12]}"
    )

    staging_created = False

    total_records = 0
    batches = 0

    progress = st.progress(0)
    status = st.empty()
    metrics_placeholder = st.empty()

    start_time = time.monotonic()

    workbook = None

    try:

        workbook = load_workbook(
            excel_path,
            read_only=True,
            data_only=True
        )

        if not workbook.sheetnames:

            raise ValueError(
                "Excel workbook contains no worksheets."
            )

        worksheet = workbook.worksheets[0]

        rows_iterator = worksheet.iter_rows(
            values_only=True
        )

        header_row = next(
            rows_iterator,
            None
        )

        if header_row is None:

            raise ValueError(
                "Excel workbook is empty."
            )

        # Normalize column names while preserving
        # the original SCEF column labels.

        columns = []

        used_names = set()

        for index, value in enumerate(header_row):

            column_name = (
                str(value).strip()
                if value is not None
                else ""
            )

            if not column_name:

                column_name = (
                    f"Unnamed_Column_{index + 1}"
                )

            if column_name == "_scef_row_id":

                column_name = (
                    "source_scef_row_id"
                )

            original_name = column_name
            suffix = 2

            while column_name in used_names:

                column_name = (
                    f"{original_name}_{suffix}"
                )

                suffix += 1

            used_names.add(column_name)
            columns.append(column_name)

        create_staging_table(
            staging_table,
            columns
        )

        staging_created = True

        batch_rows = []

        estimated_rows = max(
            (worksheet.max_row or 1) - 1,
            1
        )

        status.info(
            "Importing complete material records "
            "into PostgreSQL..."
        )

        for row in rows_iterator:

            if row is None:
                continue

            if all(
                value is None
                for value in row
            ):
                continue

            normalized_row = []

            for value in row[:len(columns)]:

                if value is None:

                    normalized_row.append(None)

                elif isinstance(value, datetime):

                    normalized_row.append(
                        value.isoformat()
                    )

                elif isinstance(value, (dict, list)):

                    normalized_row.append(
                        json.dumps(
                            value,
                            ensure_ascii=False,
                            default=str
                        )
                    )

                else:

                    normalized_row.append(
                        str(value)
                    )

            if len(normalized_row) < len(columns):

                normalized_row.extend(
                    [None] * (
                        len(columns) - len(normalized_row)
                    )
                )

            batch_rows.append(normalized_row)

            if len(batch_rows) >= batch_size:

                batch_df = pd.DataFrame(
                    batch_rows,
                    columns=columns
                )

                copy_dataframe_to_postgresql(
                    batch_df,
                    staging_table
                )

                total_records += len(batch_df)
                batches += 1

                batch_rows = []

                elapsed = max(
                    time.monotonic() - start_time,
                    0.001
                )

                records_per_second = (
                    total_records / elapsed
                )

                with metrics_placeholder.container():

                    col1, col2, col3, col4 = st.columns(4)

                    col1.metric(
                        "Records Imported",
                        f"{total_records:,}"
                    )

                    col2.metric(
                        "Batches Completed",
                        f"{batches:,}"
                    )

                    col3.metric(
                        "Import Batch Size",
                        f"{batch_size:,}"
                    )

                    col4.metric(
                        "Records / Second",
                        f"{records_per_second:,.1f}"
                    )

                progress_value = min(
                    total_records / estimated_rows,
                    0.99
                )

                progress.progress(progress_value)

                status.info(
                    f"{total_records:,} material records "
                    "imported into staging table."
                )

        # Insert remaining records.

        if batch_rows:

            batch_df = pd.DataFrame(
                batch_rows,
                columns=columns
            )

            copy_dataframe_to_postgresql(
                batch_df,
                staging_table
            )

            total_records += len(batch_df)
            batches += 1

        if total_records == 0:

            raise ValueError(
                "Excel contains no material records. "
                "Existing database preserved."
            )

        # Validate staging table record count.

        with engine.connect() as conn:

            staging_count = conn.execute(
                text(f"""
                    SELECT COUNT(*)
                    FROM {quote_identifier(staging_table)}
                """)
            ).scalar()

        if int(staging_count) != total_records:

            raise ValueError(
                "Database record count mismatch. "
                "Existing database preserved."
            )

        # Replace existing data atomically.

        replace_database_table(
            staging_table=staging_table,
            table_name=table_name,
            total_records=total_records,
            pages=batches
        )

        progress.progress(1.0)

        elapsed = time.monotonic() - start_time

        status.success(
            "Complete Material Overview successfully "
            "imported into PostgreSQL. "
            f"{total_records:,} records | "
            f"{elapsed:,.1f} seconds."
        )

        return total_records

    except Exception:

        if staging_created:

            cleanup_staging_table(
                staging_table
            )

        raise

    finally:

        if workbook is not None:
            workbook.close()


# ==========================================================
# 22. NEW: COMPLETE MATERIAL REFRESH WORKFLOW
# ==========================================================

def refresh_complete_material_overview(
    url,
    headers,
    country,
    table_name,
    batch_size
):

    """
    Complete workflow:

    1. POST export request.
    2. Download XLSX file.
    3. Read Excel in batches.
    4. Insert into PostgreSQL staging table.
    5. Validate records.
    6. Atomically replace existing table.
    7. Remove temporary Excel file.
    """

    status = st.empty()

    excel_path = None

    try:

        excel_path = download_complete_material_excel(
            url=url,
            headers=headers,
            country=country,
            status_placeholder=status
        )

        total_records = import_complete_material_excel(
            excel_path=excel_path,
            table_name=table_name,
            batch_size=batch_size
        )

        return total_records

    finally:

        if (
            excel_path
            and os.path.exists(excel_path)
        ):

            os.remove(excel_path)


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

            writer.writerow(result.keys())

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
# 24. NAVIGATION
# ==========================================================

active_tab = st.segmented_control(
    "Navigation Tabs",
    [
        "Tracking WO",
        "Material Overview",
        "MRP Review",
        "Complete Material Overview"
    ],
    default="Tracking WO"
)

if active_tab is None:
    active_tab = "Tracking WO"

cfg = CONFIG[active_tab]

st.header(cfg["title"])


# ==========================================================
# 25. ACTIVE API CONFIGURATION
# ==========================================================

api_url = cfg["endpoint"]

origin_url = ORIGIN_URL

country = COUNTRY

table_name = cfg["table"]

auth_token = get_api_token(cfg)

is_excel_export = (
    cfg["response_type"] == "excel"
)


# ==========================================================
# 26. SIDEBAR
# ==========================================================

with st.sidebar:

    st.header("Refresh Data")

    st.subheader("API Authentication")

    if auth_token:

        st.success("Bearer Token Configured")

    else:

        st.error("Bearer Token Not Configured")

        st.caption(
            f"Configure {cfg['token_secret']} "
            "in Streamlit Secrets."
        )

    st.divider()

    # ------------------------------------------------------
    # EXCEL EXPORT CONFIGURATION
    # ------------------------------------------------------

    if is_excel_export:

        st.info(
            "This tab uses the SCEF Excel export API. "
            "The complete workbook is downloaded "
            "and imported into PostgreSQL."
        )

        st.caption(
            "Endpoint: Material Availability "
            "on Stock Export"
        )

        st.caption(
            "Request: POST | Response: XLSX"
        )

        batch_size = st.number_input(
            "Excel Import Batch Size",
            min_value=100,
            max_value=cfg["max_batch_size"],
            value=cfg["default_batch_size"],
            step=100,
            key=f"batch_{active_tab}"
        )

        apply_filter = False
        max_pages = 0
        delay_sec = 0.0

    # ------------------------------------------------------
    # JSON API CONFIGURATION
    # ------------------------------------------------------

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

    refresh_data = st.button(
        cfg["button"],
        type="primary",
        use_container_width=True,
        disabled=not bool(auth_token),
        key=f"refresh_{active_tab}"
    )

    st.divider()

    st.subheader("Database Information")

    st.metric(
        "Database Size",
        f"{get_database_size():.2f} MB"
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

        headers = build_headers(
            token=auth_token,
            origin=origin_url
        )

        try:

            with st.spinner(
                "Extracting SCEF records..."
            ):

                # ------------------------------------------
                # COMPLETE MATERIAL EXCEL EXPORT
                # ------------------------------------------

                if is_excel_export:

                    total_saved = (
                        refresh_complete_material_overview(
                            url=api_url,
                            headers=headers,
                            country=country,
                            table_name=table_name,
                            batch_size=int(batch_size)
                        )
                    )

                # ------------------------------------------
                # EXISTING JSON API EXTRACTION
                # ------------------------------------------

                else:

                    filters = []

                    if (
                        apply_filter
                        and cfg["default_filter"]
                    ):

                        filters = [
                            cfg["default_filter"]
                        ]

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

    st.subheader("Search Database")

    col_search, col_filter = st.columns([3, 1])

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

            options = get_recommendation_options(
                table_name
            )

            recommendation = st.selectbox(
                "Recommendation",
                options,
                key=f"recommendation_{active_tab}"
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

    st.subheader("Database Records")

    total_pages = max(
        1,
        math.ceil(filtered_count / PAGE_SIZE)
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
