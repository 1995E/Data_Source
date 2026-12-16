import os
import io
import csv
import json
import time
import uuid
import math
import hashlib
import logging
import tempfile
import re
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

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
#
# Optional:
# SCEF_MATERIAL_NUMBER_COLUMN = ""
# SCEF_MATERIAL_PLANT_COLUMN = ""
#
# Install:
# streamlit
# pandas
# requests
# sqlalchemy
# psycopg2-binary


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

PRICE_API_WORKERS = 5
PRICE_DB_BATCH_SIZE = 500
PRICE_MAX_RETRIES = 3
PRICE_REQUEST_DELAY = 0.05

UNIT_PRICE_COLUMN = "Unit price"
PRICE_CURRENCY_COLUMN = "Unit price currency"
PRICE_VALUATION_COLUMN = "Price valuation type"
PRICE_UPDATED_COLUMN = "Price updated at"

PRICE_METADATA_COLUMNS = [
    UNIT_PRICE_COLUMN,
    PRICE_CURRENCY_COLUMN,
    PRICE_VALUATION_COLUMN,
    PRICE_UPDATED_COLUMN
]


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

# NEW MATERIAL PRICE ENDPOINT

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

    token = st.secrets.get(secret_name, "")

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

    return '"' + str(identifier).replace('"', '""') + '"'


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

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS material_price_history (
                id BIGSERIAL PRIMARY KEY,
                refresh_time TIMESTAMPTZ,
                total_materials BIGINT,
                prices_found BIGINT,
                prices_missing BIGINT,
                api_errors BIGINT,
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


def get_last_price_refresh():

    query = text("""
        SELECT
            refresh_time,
            total_materials,
            prices_found,
            prices_missing,
            api_errors
        FROM material_price_history
        WHERE extraction_complete = TRUE
        ORDER BY id DESC
        LIMIT 1
    """)

    with engine.connect() as conn:

        return conn.execute(query).fetchone()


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
        where_clause = (
            " WHERE " + " AND ".join(conditions)
        )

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

        result = conn.execute(
            query,
            params
        ).scalar()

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

    page_size = max(
        1,
        min(int(page_size), 5000)
    )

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
                    if value is None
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

    raw_connection = engine.raw_connection()

    try:

        cursor = raw_connection.cursor()

        try:

            if hasattr(cursor, "copy"):

                copy_sql = (
                    f"COPY {quote_identifier(table_name)} "
                    f"({quoted_columns}) FROM STDIN"
                )

                with cursor.copy(copy_sql) as copy:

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

            elif hasattr(cursor, "copy_expert"):

                buffer = io.StringIO()

                writer = csv.writer(
                    buffer,
                    quoting=csv.QUOTE_MINIMAL,
                    lineterminator="\n"
                )

                # PostgreSQL CSV NULL is an unquoted empty field.
                # csv.writer quotes literal empty strings.

                for row in df.itertuples(
                    index=False,
                    name=None
                ):

                    writer.writerow([
                        None
                        if value is None
                        else str(value)
                        for value in row
                    ])

                buffer.seek(0)

                copy_sql = (
                    f"COPY {quote_identifier(table_name)} "
                    f"({quoted_columns}) "
                    "FROM STDIN WITH "
                    "(FORMAT CSV, NULL '')"
                )

                cursor.copy_expert(
                    copy_sql,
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

            if status_code not in (
                408, 413, 429, 500, 502, 503, 504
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
                f"Last error: {last_error}"
            ) from last_error

        if current_count > min_batch_size:

            current_count = max(
                min_batch_size,
                current_count // 2
            )

        status_placeholder.warning(
            f"Retrying offset {offset:,} "
            f"with {current_count:,} records. "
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
                        "API returned more records than requested."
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
                        "API returned identical consecutive pages. "
                        "Existing database preserved."
                    )

                previous_page_signature = page_signature

                batch_df = normalize_api_batch(items)

                # Avoid conflicts with locally maintained price fields.
                if table_name == "material_overview":

                    batch_df = batch_df.drop(
                        columns=[
                            col
                            for col in PRICE_METADATA_COLUMNS
                            if col in batch_df.columns
                        ],
                        errors="ignore"
                    )

                if not staging_created:

                    all_columns = list(batch_df.columns)

                    if not all_columns:
                        raise ValueError(
                            "API returned records without columns."
                        )

                    if "_scef_row_id" in all_columns:
                        raise ValueError(
                            "Reserved column name conflict."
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
                                {quote_identifier(col)} TEXT
                            """))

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

                if api_total_records is not None:

                    if total_records > api_total_records:
                        raise ValueError(
                            "API returned more records than its total."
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

                # A short page normally indicates the final page.
                if len(items) < actual_request_size:
                    extraction_complete = True
                    break

                del batch_df
                del items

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

        # Add Unit price columns to the staging table
        # before the atomic replacement.
        if table_name == "material_overview":

            ensure_material_price_columns(
                staging_table,
                validate=False
            )

        with engine.begin() as conn:

            conn.execute(
                text("""
                    SELECT pg_advisory_xact_lock(
                        hashtext(:table_name)
                    )
                """),
                {"table_name": table_name}
            )

            # Preserve previously retrieved prices when
            # material number and plant still match.
            if (
                table_name == "material_overview"
                and table_exists("material_overview")
            ):

                preserve_existing_material_prices(
                    conn,
                    staging_table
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
                    "refresh_time": datetime.now(timezone.utc),
                    "total_records": total_records,
                    "pages_fetched": pages
                }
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
# 18. MATERIAL PRICE COLUMN IDENTIFICATION
# ==========================================================

def normalize_column_name(value):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower()
    )


MATERIAL_COLUMN_CANDIDATES = [
    "Material Number",
    "Material number",
    "Material N°",
    "Material No",
    "Material No.",
    "Material",
    "MaterialNumber",
    "materialNumber",
    "material_number",
    "material",
    "MATNR"
]

PLANT_COLUMN_CANDIDATES = [
    "Plant",
    "Plant Code",
    "PlantCode",
    "plant",
    "plantCode",
    "WERKS"
]


def find_matching_column(
    columns,
    candidates,
    configured_name=""
):

    if configured_name:

        for col in columns:

            if col == configured_name:
                return col

        raise ValueError(
            f"Configured column '{configured_name}' "
            "was not found."
        )

    normalized_columns = {
        normalize_column_name(col): col
        for col in columns
    }

    for candidate in candidates:

        normalized = normalize_column_name(candidate)

        if normalized in normalized_columns:
            return normalized_columns[normalized]

    return None


def get_material_identification_columns(
    table_name="material_overview"
):

    columns = get_table_columns(table_name)

    configured_material = st.secrets.get(
        "SCEF_MATERIAL_NUMBER_COLUMN",
        ""
    )

    configured_plant = st.secrets.get(
        "SCEF_MATERIAL_PLANT_COLUMN",
        ""
    )

    material_col = find_matching_column(
        columns,
        MATERIAL_COLUMN_CANDIDATES,
        configured_material
    )

    plant_col = find_matching_column(
        columns,
        PLANT_COLUMN_CANDIDATES,
        configured_plant
    )

    return material_col, plant_col


# ==========================================================
# 19. CREATE MATERIAL PRICE COLUMNS
# ==========================================================

def ensure_material_price_columns(
    table_name="material_overview",
    validate=True
):

    if validate:
        validate_table_name(table_name)

    if not inspect(engine).has_table(table_name):
        return

    with engine.begin() as conn:

        conn.execute(text(f"""
            ALTER TABLE {quote_identifier(table_name)}
            ADD COLUMN IF NOT EXISTS
            {quote_identifier(UNIT_PRICE_COLUMN)}
            NUMERIC(20, 6)
        """))

        conn.execute(text(f"""
            ALTER TABLE {quote_identifier(table_name)}
            ADD COLUMN IF NOT EXISTS
            {quote_identifier(PRICE_CURRENCY_COLUMN)}
            TEXT
        """))

        conn.execute(text(f"""
            ALTER TABLE {quote_identifier(table_name)}
            ADD COLUMN IF NOT EXISTS
            {quote_identifier(PRICE_VALUATION_COLUMN)}
            TEXT
        """))

        conn.execute(text(f"""
            ALTER TABLE {quote_identifier(table_name)}
            ADD COLUMN IF NOT EXISTS
            {quote_identifier(PRICE_UPDATED_COLUMN)}
            TIMESTAMPTZ
        """))


# ==========================================================
# 20. PRESERVE PRICES WHEN REFRESHING MATERIAL OVERVIEW
# ==========================================================

def preserve_existing_material_prices(
    conn,
    staging_table
):

    old_columns = get_table_columns(
        "material_overview"
    )

    new_columns = [
        col["name"]
        for col in inspect(engine).get_columns(
            staging_table
        )
    ]

    old_material = find_matching_column(
        old_columns,
        MATERIAL_COLUMN_CANDIDATES,
        st.secrets.get(
            "SCEF_MATERIAL_NUMBER_COLUMN",
            ""
        )
    )

    new_material = find_matching_column(
        new_columns,
        MATERIAL_COLUMN_CANDIDATES,
        st.secrets.get(
            "SCEF_MATERIAL_NUMBER_COLUMN",
            ""
        )
    )

    old_plant = find_matching_column(
        old_columns,
        PLANT_COLUMN_CANDIDATES,
        st.secrets.get(
            "SCEF_MATERIAL_PLANT_COLUMN",
            ""
        )
    )

    new_plant = find_matching_column(
        new_columns,
        PLANT_COLUMN_CANDIDATES,
        st.secrets.get(
            "SCEF_MATERIAL_PLANT_COLUMN",
            ""
        )
    )

    if not old_material or not new_material:
        return

    if UNIT_PRICE_COLUMN not in old_columns:
        return

    # Preserve only exact material + plant matches.
    # Never copy a plant-specific price to another plant.

    if not old_plant or not new_plant:
        return

    old_material_q = quote_identifier(old_material)
    new_material_q = quote_identifier(new_material)

    old_plant_q = quote_identifier(old_plant)
    new_plant_q = quote_identifier(new_plant)

    common_price_columns = [
        col
        for col in PRICE_METADATA_COLUMNS
        if col in old_columns
        and col in new_columns
    ]

    if not common_price_columns:
        return

    set_clause = ", ".join(
        f"{quote_identifier(col)} = old.{quote_identifier(col)}"
        for col in common_price_columns
    )

    # DISTINCT ON prevents duplicate source matches.
    # Prefer the most recently updated price.

    old_select = ", ".join(
        quote_identifier(col)
        for col in common_price_columns
    )

    query = text(f"""
        UPDATE {quote_identifier(staging_table)} AS new
        SET {set_clause}
        FROM (
            SELECT DISTINCT ON (
                {old_material_q},
                {old_plant_q}
            )
                {old_material_q},
                {old_plant_q},
                {old_select}
            FROM {quote_identifier("material_overview")}
            WHERE {quote_identifier(UNIT_PRICE_COLUMN)}
                  IS NOT NULL
            ORDER BY
                {old_material_q},
                {old_plant_q},
                {quote_identifier("_scef_row_id")} DESC
        ) AS old
        WHERE TRIM(new.{new_material_q}::TEXT)
              = TRIM(old.{old_material_q}::TEXT)
          AND TRIM(new.{new_plant_q}::TEXT)
              = TRIM(old.{old_plant_q}::TEXT)
    """)

    conn.execute(query)


# ==========================================================
# 21. MATERIAL PRICE API RESPONSE PARSER
# ==========================================================

def get_field(record, candidates):

    if not isinstance(record, dict):
        return None

    normalized = {
        normalize_column_name(key): value
        for key, value in record.items()
    }

    for candidate in candidates:

        key = normalize_column_name(candidate)

        if key in normalized:
            return normalized[key]

    return None


def extract_price_records(data):

    """
    Supports common API response structures:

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
            "materialPrices": [...]
        }
    }

    A single price record is also supported.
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
            "valuations",
            "valuationTypes"
        ]:

            value = data.get(key)

            if isinstance(value, list):

                return [
                    item
                    for item in value
                    if isinstance(item, dict)
                ]

            if isinstance(value, dict):

                return extract_price_records(value)

        # Single record
        if get_field(
            data,
            [
                "valuationType",
                "valuation_type",
                "Valuation Type",
                "bwtar"
            ]
        ) is not None:

            return [data]

    raise ValueError(
        "Unsupported material price API response format. "
        "Inspect the Network > Response JSON and update "
        "extract_price_records() if required."
    )


# ==========================================================
# 22. PRICE NUMBER NORMALIZATION
# ==========================================================

def parse_price_value(value):

    """
    Converts examples:

    427.18
    427,18
    1,427.18
    1.427,18

    to Decimal.

    Does not round monetary values.
    """

    if value is None:
        return None

    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float, Decimal)):

        try:
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except InvalidOperation:
            return None

    value = str(value).strip()

    if not value:
        return None

    value = value.replace(" ", "")
    value = value.replace("\u00a0", "")

    value = re.sub(
        r"[^0-9,.\-]",
        "",
        value
    )

    if not value:
        return None

    if "," in value and "." in value:

        if value.rfind(",") > value.rfind("."):

            value = value.replace(".", "")
            value = value.replace(",", ".")

        else:

            value = value.replace(",", "")

    elif "," in value:

        value = value.replace(",", ".")

    try:

        result = Decimal(value)

        if not result.is_finite():
            return None

        return result

    except InvalidOperation:
        return None


# ==========================================================
# 23. SELECT PRICE WITH BLOC- VALUATION
# ==========================================================

def select_bloc_price(
    records,
    requested_plant=None
):

    """
    Business rules:

    1. Valuation Type must start with BLOC-.
    2. Match requested plant when available.
    3. Ignore non-BLOC valuations.
    4. If several BLOC records remain for the
       same plant, use the first valid API record.
    5. Do not select another plant's price.
    """

    valid_records = []

    for record in records:

        valuation_type = get_field(
            record,
            [
                "valuationType",
                "valuation_type",
                "Valuation Type",
                "valuation",
                "bwtar"
            ]
        )

        if valuation_type is None:
            continue

        valuation_type = str(
            valuation_type
        ).strip()

        if not valuation_type.upper().startswith("BLOC-"):
            continue

        plant = get_field(
            record,
            [
                "plant",
                "plantCode",
                "plant_code",
                "Plant",
                "werks"
            ]
        )

        price_value = get_field(
            record,
            [
                "prices",
                "price",
                "unitPrice",
                "unit_price",
                "materialPrice",
                "material_price",
                "priceValue",
                "amount",
                "standardPrice",
                "stprs"
            ]
        )

        parsed_price = parse_price_value(
            price_value
        )

        if parsed_price is None:
            continue

        currency = get_field(
            record,
            [
                "currency",
                "currencyCode",
                "priceCurrency",
                "waers"
            ]
        )

        valid_records.append({
            "price": parsed_price,
            "valuation_type": valuation_type,
            "plant": (
                str(plant).strip()
                if plant is not None
                else None
            ),
            "currency": (
                str(currency).strip()
                if currency is not None
                else "USD"
            )
        })

    if not valid_records:
        return None

    if requested_plant:

        requested_plant = str(
            requested_plant
        ).strip().upper()

        matching_plant = [
            record
            for record in valid_records
            if record["plant"] is not None
            and record["plant"].upper()
            == requested_plant
        ]

        if matching_plant:
            return matching_plant[0]

        # If API omits plant information,
        # allow a BLOC record without plant.
        without_plant = [
            record
            for record in valid_records
            if record["plant"] is None
        ]

        if without_plant:
            return without_plant[0]

        return None

    # If no plant was requested, avoid
    # choosing arbitrarily between plants.
    distinct_plants = {
        record["plant"]
        for record in valid_records
        if record["plant"] is not None
    }

    if len(distinct_plants) > 1:
        return None

    return valid_records[0]


# ==========================================================
# 24. FETCH MATERIAL PRICE FROM API
# ==========================================================

def fetch_material_price(
    material_number,
    plant,
    token
):

    """
    Endpoint from browser screenshot:

    GET /api/v1/material/material-price

    Query parameters:

    materialNumber
    country
    plantId
    """

    headers = build_headers(
        token=token,
        origin=ORIGIN_URL
    )

    params = {
        "materialNumber": str(material_number),
        "country": COUNTRY
    }

    if plant:
        params["plantId"] = str(plant)

    last_error = None

    with create_api_session() as session:

        for attempt in range(
            PRICE_MAX_RETRIES + 1
        ):

            try:

                response = session.get(
                    MATERIAL_PRICE_ENDPOINT,
                    headers=headers,
                    params=params,
                    timeout=(
                        API_CONNECT_TIMEOUT,
                        API_READ_TIMEOUT
                    )
                )

                response.raise_for_status()

                data = response.json()

                records = extract_price_records(data)

                selected = select_bloc_price(
                    records,
                    requested_plant=plant
                )

                if selected is None:

                    return {
                        "material": str(material_number),
                        "plant": str(plant or ""),
                        "price": None,
                        "currency": None,
                        "valuation_type": None,
                        "status": "No BLOC price"
                    }

                return {
                    "material": str(material_number),
                    "plant": str(plant or ""),
                    "price": selected["price"],
                    "currency": selected["currency"],
                    "valuation_type": selected["valuation_type"],
                    "status": "Found"
                }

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

                last_error = error

            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError
            ) as error:

                last_error = error

            if attempt < PRICE_MAX_RETRIES:

                time.sleep(
                    min(2 ** attempt, 8)
                )

    raise RuntimeError(
        f"Price API failed for material "
        f"{material_number}, plant {plant}: "
        f"{last_error}"
    )


# ==========================================================
# 25. GET UNIQUE MATERIALS FROM POSTGRESQL
# ==========================================================

def get_unique_materials():

    table_name = "material_overview"

    if not table_exists(table_name):
        return pd.DataFrame()

    material_col, plant_col = (
        get_material_identification_columns()
    )

    if material_col is None:

        raise ValueError(
            "Material number column not found. "
            "Configure SCEF_MATERIAL_NUMBER_COLUMN "
            "in Streamlit Secrets."
        )

    if plant_col is None:

        raise ValueError(
            "Plant column not found. "
            "Configure SCEF_MATERIAL_PLANT_COLUMN "
            "in Streamlit Secrets."
        )

    material_q = quote_identifier(
        material_col
    )

    plant_q = quote_identifier(
        plant_col
    )

    query = text(f"""
        SELECT DISTINCT
            TRIM({material_q}::TEXT) AS material_number,
            TRIM({plant_q}::TEXT) AS plant
        FROM {quote_identifier(table_name)}
        WHERE {material_q} IS NOT NULL
          AND TRIM({material_q}::TEXT) <> ''
          AND {plant_q} IS NOT NULL
          AND TRIM({plant_q}::TEXT) <> ''
        ORDER BY material_number, plant
    """)

    with engine.connect() as conn:

        return pd.read_sql_query(
            query,
            conn
        )


# ==========================================================
# 26. UPDATE MATERIAL PRICES IN POSTGRESQL
# ==========================================================

def update_material_prices_in_database(
    price_results,
    clear_missing=False
):

    if not price_results:
        return 0

    ensure_material_price_columns()

    material_col, plant_col = (
        get_material_identification_columns()
    )

    material_q = quote_identifier(material_col)
    plant_q = quote_identifier(plant_col)

    table_q = quote_identifier(
        "material_overview"
    )

    price_q = quote_identifier(
        UNIT_PRICE_COLUMN
    )

    currency_q = quote_identifier(
        PRICE_CURRENCY_COLUMN
    )

    valuation_q = quote_identifier(
        PRICE_VALUATION_COLUMN
    )

    updated_q = quote_identifier(
        PRICE_UPDATED_COLUMN
    )

    update_query = text(f"""
        UPDATE {table_q}
        SET
            {price_q} = :unit_price,
            {currency_q} = :currency,
            {valuation_q} = :valuation_type,
            {updated_q} = :updated_at
        WHERE TRIM({material_q}::TEXT)
              = :material_number
          AND TRIM({plant_q}::TEXT)
              = :plant
    """)

    parameters = []

    updated_at = datetime.now(
        timezone.utc
    )

    for result in price_results:

        if result["status"] == "Found":

            parameters.append({
                "unit_price": result["price"],
                "currency": result["currency"],
                "valuation_type": result["valuation_type"],
                "updated_at": updated_at,
                "material_number": result["material"],
                "plant": result["plant"]
            })

        elif (
            clear_missing
            and result["status"] == "No BLOC price"
        ):

            parameters.append({
                "unit_price": None,
                "currency": None,
                "valuation_type": None,
                "updated_at": updated_at,
                "material_number": result["material"],
                "plant": result["plant"]
            })

    if not parameters:
        return 0

    updated_count = 0

    for start in range(
        0,
        len(parameters),
        PRICE_DB_BATCH_SIZE
    ):

        batch = parameters[
            start:start + PRICE_DB_BATCH_SIZE
        ]

        with engine.begin() as conn:

            result = conn.execute(
                update_query,
                batch
            )

            if result.rowcount > 0:
                updated_count += result.rowcount

    return updated_count


# ==========================================================
# 27. REFRESH ALL MATERIAL PRICES
# ==========================================================

def refresh_material_prices(
    token,
    workers=PRICE_API_WORKERS,
    clear_missing=False
):

    materials_df = get_unique_materials()

    if materials_df.empty:

        raise ValueError(
            "No materials found in Material Overview."
        )

    total_materials = len(materials_df)

    progress = st.progress(0)
    status = st.empty()

    metrics = st.empty()

    start_time = time.monotonic()

    results = []

    prices_found = 0
    prices_missing = 0
    api_errors = 0

    completed = 0
    pending_updates = []

    material_records = materials_df.to_dict(
        orient="records"
    )

    with ThreadPoolExecutor(
        max_workers=int(workers)
    ) as executor:

        futures = {
            executor.submit(
                fetch_material_price,
                row["material_number"],
                row["plant"],
                token
            ): row
            for row in material_records
        }

        for future in as_completed(futures):

            row = futures[future]

            try:

                result = future.result()

            except Exception as error:

                result = {
                    "material": row["material_number"],
                    "plant": row["plant"],
                    "price": None,
                    "currency": None,
                    "valuation_type": None,
                    "status": "API Error",
                    "error": str(error)
                }

            results.append(result)

            if result["status"] == "Found":

                prices_found += 1
                pending_updates.append(result)

            elif result["status"] == "No BLOC price":

                prices_missing += 1

                if clear_missing:
                    pending_updates.append(result)

            else:

                api_errors += 1

            completed += 1

            # Save incrementally to avoid holding
            # all database updates until the end.
            if len(pending_updates) >= PRICE_DB_BATCH_SIZE:

                update_material_prices_in_database(
                    pending_updates,
                    clear_missing=clear_missing
                )

                pending_updates = []

            progress.progress(
                min(
                    completed / total_materials,
                    1.0
                )
            )

            elapsed = max(
                time.monotonic() - start_time,
                0.001
            )

            with metrics.container():

                col1, col2, col3, col4 = st.columns(4)

                col1.metric(
                    "Materials Processed",
                    f"{completed:,} / {total_materials:,}"
                )

                col2.metric(
                    "BLOC Prices Found",
                    f"{prices_found:,}"
                )

                col3.metric(
                    "Without BLOC Price",
                    f"{prices_missing:,}"
                )

                col4.metric(
                    "API Errors",
                    f"{api_errors:,}"
                )

            status.info(
                f"Price extraction: {completed:,} "
                f"of {total_materials:,} materials | "
                f"{completed / elapsed:,.1f} requests/sec"
            )

    if pending_updates:

        update_material_prices_in_database(
            pending_updates,
            clear_missing=clear_missing
        )

    extraction_complete = (
        api_errors == 0
    )

    with engine.begin() as conn:

        conn.execute(
            text("""
                INSERT INTO material_price_history (
                    refresh_time,
                    total_materials,
                    prices_found,
                    prices_missing,
                    api_errors,
                    extraction_complete
                )
                VALUES (
                    :refresh_time,
                    :total_materials,
                    :prices_found,
                    :prices_missing,
                    :api_errors,
                    :extraction_complete
                )
            """),
            {
                "refresh_time": datetime.now(
                    timezone.utc
                ),
                "total_materials": total_materials,
                "prices_found": prices_found,
                "prices_missing": prices_missing,
                "api_errors": api_errors,
                "extraction_complete": extraction_complete
            }
        )

    elapsed = time.monotonic() - start_time

    if api_errors:

        status.warning(
            f"Price refresh completed with "
            f"{api_errors:,} API errors. "
            "Previously saved prices for failed "
            "requests were preserved."
        )

    else:

        status.success(
            f"Price refresh completed in "
            f"{elapsed:,.1f} seconds."
        )

    return {
        "total": total_materials,
        "found": prices_found,
        "missing": prices_missing,
        "errors": api_errors,
        "results": results
    }


# ==========================================================
# 28. MATERIAL PRICE DATABASE STATISTICS
# ==========================================================

def get_material_price_statistics():

    if not table_exists("material_overview"):

        return {
            "total": 0,
            "priced": 0,
            "missing": 0,
            "bloc": 0
        }

    ensure_material_price_columns()

    query = text(f"""
        SELECT
            COUNT(*) AS total,
            COUNT({quote_identifier(UNIT_PRICE_COLUMN)})
                AS priced,
            COUNT(*) -
            COUNT({quote_identifier(UNIT_PRICE_COLUMN)})
                AS missing,
            COUNT(*) FILTER (
                WHERE UPPER(
                    {quote_identifier(PRICE_VALUATION_COLUMN)}
                ) LIKE 'BLOC-%'
            ) AS bloc
        FROM {quote_identifier("material_overview")}
    """)

    with engine.connect() as conn:

        row = conn.execute(query).fetchone()

    return {
        "total": int(row[0] or 0),
        "priced": int(row[1] or 0),
        "missing": int(row[2] or 0),
        "bloc": int(row[3] or 0)
    }


# ==========================================================
# 29. CSV EXPORT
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
# 30. NAVIGATION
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

cfg = CONFIG[active_tab]

st.header(cfg["title"])


# ==========================================================
# 31. ACTIVE API CONFIGURATION
# ==========================================================

api_url = cfg["endpoint"]
origin_url = ORIGIN_URL
country = COUNTRY
table_name = cfg["table"]

auth_token = get_api_token(cfg)

material_price_token = get_material_price_token()


# ==========================================================
# 32. SIDEBAR
# ==========================================================

with st.sidebar:

    st.header("Refresh Data")

    st.subheader("API Authentication")

    if auth_token:

        st.success(
            "Main API Bearer Token Configured"
        )

    else:

        st.error(
            "Main API Bearer Token Not Configured"
        )

        st.caption(
            f"Configure {cfg['token_secret']} "
            "in Streamlit Secrets."
        )

    if active_tab == "Material Overview":

        st.divider()

        st.subheader("Material Price API")

        if material_price_token:

            st.success(
                "Material Price Bearer Token Configured"
            )

        else:

            st.error(
                "Material Price Bearer Token Not Configured"
            )

            st.caption(
                "Configure "
                "SCEF_MATERIAL_PRICE_BEARER_TOKEN "
                "in Streamlit Secrets."
            )

    st.divider()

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
        "Saved records remain available "
        "without a SCEF Bearer Token."
    )


# ==========================================================
# 33. REFRESH DATABASE
# ==========================================================

if refresh_data:

    if not auth_token:

        st.error(
            "Bearer Token not configured."
        )

    else:

        filters = []

        if apply_filter and cfg["default_filter"]:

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
                f"{total_saved:,} records successfully "
                "saved to PostgreSQL."
            )

            if active_tab == "Material Overview":

                st.info(
                    "Material Overview refreshed. "
                    "Existing matching material prices "
                    "were preserved. Use Refresh Unit "
                    "Prices to retrieve current prices."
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
# 34. MATERIAL PRICE REFRESH SECTION
# ==========================================================

if (
    active_tab == "Material Overview"
    and table_exists("material_overview")
):

    ensure_material_price_columns()

    st.divider()

    st.subheader(
        "💰 Material Unit Price Integration"
    )

    st.caption(
        "Retrieve material prices from the SCEF "
        "Material Price API. Only valuation types "
        "starting with BLOC- are considered."
    )

    price_stats = (
        get_material_price_statistics()
    )

    col1, col2, col3, col4 = st.columns(4)

    col1.metric(
        "Total Material Records",
        f"{price_stats['total']:,}"
    )

    col2.metric(
        "Records With Unit Price",
        f"{price_stats['priced']:,}"
    )

    col3.metric(
        "Records Without Price",
        f"{price_stats['missing']:,}"
    )

    col4.metric(
        "BLOC Valuation Records",
        f"{price_stats['bloc']:,}"
    )

    last_price_refresh = (
        get_last_price_refresh()
    )

    if last_price_refresh:

        st.caption(
            "Last successful price refresh (UTC): "
            f"{last_price_refresh[0]}"
        )

    st.divider()

    col_settings1, col_settings2 = st.columns(2)

    with col_settings1:

        price_workers = st.slider(
            "Parallel Price API Requests",
            min_value=1,
            max_value=10,
            value=PRICE_API_WORKERS,
            step=1,
            help=(
                "Lower this value if the SCEF "
                "API becomes slow or returns HTTP 429."
            )
        )

    with col_settings2:

        clear_missing_prices = st.checkbox(
            "Clear prices when no BLOC valuation exists",
            value=False,
            help=(
                "When disabled, previously saved prices "
                "are preserved if the API does not return "
                "a BLOC valuation."
            )
        )

    refresh_prices = st.button(
        "💰 Refresh Unit Prices",
        type="primary",
        use_container_width=True,
        disabled=not bool(material_price_token)
    )

    if refresh_prices:

        try:

            with st.spinner(
                "Retrieving BLOC material prices..."
            ):

                price_summary = refresh_material_prices(
                    token=material_price_token,
                    workers=price_workers,
                    clear_missing=clear_missing_prices
                )

            st.success(
                f"{price_summary['found']:,} material "
                "prices retrieved successfully."
            )

            if price_summary["missing"]:

                st.warning(
                    f"{price_summary['missing']:,} "
                    "materials have no matching "
                    "BLOC valuation price."
                )

            if price_summary["errors"]:

                st.error(
                    f"{price_summary['errors']:,} "
                    "material price requests failed."
                )

            # Store errors for review.
            error_results = [
                result
                for result in price_summary["results"]
                if result["status"] == "API Error"
            ]

            if error_results:

                st.subheader(
                    "Material Price API Errors"
                )

                st.dataframe(
                    pd.DataFrame(error_results),
                    use_container_width=True,
                    hide_index=True
                )

            # Show a small preview of retrieved prices.
            found_results = [
                result
                for result in price_summary["results"]
                if result["status"] == "Found"
            ]

            if found_results:

                st.subheader(
                    "Retrieved BLOC Prices"
                )

                preview_df = pd.DataFrame(
                    found_results[:1000]
                )

                st.dataframe(
                    preview_df,
                    use_container_width=True,
                    hide_index=True
                )

        except requests.exceptions.HTTPError as error:

            status_code = (
                error.response.status_code
                if error.response is not None
                else None
            )

            if status_code in (401, 403):

                st.error(
                    "Material Price API authentication failed. "
                    "Check SCEF_MATERIAL_PRICE_BEARER_TOKEN."
                )

            else:

                st.error(
                    f"Material Price API failed: "
                    f"HTTP {status_code}"
                )

        except Exception as error:

            st.error(
                f"Material price extraction failed: "
                f"{error}"
            )


# ==========================================================
# 35. DATABASE OVERVIEW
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
    # 36. SEARCH AND FILTER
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
    # 37. FILTERED RECORD COUNT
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
    # 38. KPI METRICS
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
            1
            if "_scef_row_id" in columns
            else 0
        )
    )

    st.divider()

    # ======================================================
    # 39. DATABASE PAGINATION
    # ======================================================

    st.subheader("Database Records")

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

        st.session_state[filter_key] = (
            current_filter
        )

        st.session_state[page_key] = 1

    if page_key not in st.session_state:

        st.session_state[page_key] = 1

    if st.session_state[page_key] > total_pages:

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

    page_df = page_df.drop(
        columns=["_scef_row_id"],
        errors="ignore"
    )

    # ======================================================
    # 40. UNIT PRICE DISPLAY FORMATTING
    # ======================================================

    column_config = {}

    if (
        active_tab == "Material Overview"
        and UNIT_PRICE_COLUMN in page_df.columns
    ):

        column_config[UNIT_PRICE_COLUMN] = (
            st.column_config.NumberColumn(
                "Unit price",
                help=(
                    "Material unit price from BLOC- "
                    "valuation type."
                ),
                format="%.2f"
            )
        )

    st.caption(
        f"Page {page_number:,} "
        f"of {total_pages:,} | "
        f"{filtered_count:,} matching records"
    )

    st.dataframe(
        page_df,
        use_container_width=True,
        height=650,
        hide_index=True,
        column_config=column_config
    )

    # ======================================================
    # 41. CSV EXPORT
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
