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
# 2. CONSTANTS
# ==========================================================

PAGE_SIZE = 1000
CSV_BATCH_SIZE = 5000
DB_INSERT_BATCH_SIZE = 500
MATERIAL_PRICE_CHUNK_SIZE = 5000

API_CONNECT_TIMEOUT = 20
API_READ_TIMEOUT = 180
EXPORT_READ_TIMEOUT = 600

MAX_API_RETRIES = 3
MIN_API_BATCH_SIZE = 100

MAX_TRACKING_WO_BATCH_SIZE = 10000
MAX_STANDARD_BATCH_SIZE = 100000

EXPORT_MAX_ATTEMPTS = 2

ORIGIN_URL = (
    "https://azrpscefappgwst.scef.iasp.tgscloud.net"
)

API_BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

COUNTRY = "Angola"


# ==========================================================
# 3. DATABASE CONFIGURATION
# ==========================================================

# Streamlit Secrets:
#
# DATABASE_URL = "postgresql+psycopg2://..."
#
# SCEF_TRACKING_WO_BEARER_TOKEN = "..."
# SCEF_MATERIAL_BEARER_TOKEN = "..."
# SCEF_MRP_BEARER_TOKEN = "..."
# SCEF_MATERIAL_PRICE_BEARER_TOKEN = "..."
#
# Optional:
#
# SCEF_MATERIAL_PRICE_FALLBACK_TOKEN = "..."
#
# requirements.txt:
#
# streamlit
# pandas
# requests
# sqlalchemy
# psycopg2-binary
# openpyxl
# xlrd


DATABASE_URL = st.secrets["DATABASE_URL"]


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
# 4. API CONFIGURATION
# ==========================================================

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

        "fallback_endpoint": (
            API_BASE_URL
            + "/api/v1/material/availability-on-stock"
        ),

        "table": "material_price",

        "button": "Refresh Material Prices",

        "token_secret": "SCEF_MATERIAL_PRICE_BEARER_TOKEN",

        "default_batch_size": 500,

        "max_batch_size": 5000,

        "default_filter": None,

        "api_type": "material_price"
    }
}


# ==========================================================
# 5. TOKEN UTILITIES
# ==========================================================

def clean_token(token):

    if not token:
        return ""

    token = str(token).strip()

    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    return token


def get_api_token(config):

    return clean_token(
        st.secrets.get(
            config["token_secret"],
            ""
        )
    )


def get_material_price_fallback_token():

    return clean_token(
        st.secrets.get(
            "SCEF_MATERIAL_PRICE_FALLBACK_TOKEN",
            ""
        )
    )


# ==========================================================
# 6. DATABASE UTILITIES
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

    return inspect(engine).has_table(
        table_name
    )


def get_table_columns(table_name):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return []

    return [
        column["name"]
        for column in inspect(engine).get_columns(
            table_name
        )
    ]


def get_database_size():

    with engine.connect() as conn:

        result = conn.execute(
            text("""
                SELECT pg_database_size(
                    current_database()
                )
            """)
        ).scalar()

    return float(result or 0) / (1024 * 1024)


# ==========================================================
# 7. INITIALIZE DATABASE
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
            {"table_name": table_name}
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
                + " OR ".join(search_conditions)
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

            params["recommendation"] = recommendation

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
# 11. DATABASE PAGINATION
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

def get_recommendation_options(table_name):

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
            CAST({rec_col} AS TEXT) AS recommendation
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
# 13. API HEADERS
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
# 14. API SESSION
# ==========================================================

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
# 15. API RESPONSE PARSER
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

            if isinstance(value, (int, float)):
                return int(value)

            if (
                isinstance(value, str)
                and value.isdigit()
            ):
                return int(value)

    return None


# ==========================================================
# 16. NORMALIZE DATA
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
                    or (
                        isinstance(value, float)
                        and math.isnan(value)
                    )
                    else str(value)
                )
            )
        )

    return df


# ==========================================================
# 17. POSTGRESQL COPY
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

            # ------------------------------------------
            # PSYCOPG 3
            # ------------------------------------------

            if hasattr(cursor, "copy"):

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
                                if value is None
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

    if fallback_required:

        with engine.begin() as conn:

            df.to_sql(
                table_name,
                conn,
                if_exists="append",
                index=False,
                chunksize=DB_INSERT_BATCH_SIZE
            )


# ==========================================================
# 18. STAGING TABLE UTILITIES
# ==========================================================

def create_staging_table(
    staging_table,
    columns
):

    if not columns:

        raise ValueError(
            "Cannot create staging table without columns."
        )

    if "_scef_row_id" in columns:

        raise ValueError(
            "Reserved column name conflict."
        )

    if len(columns) != len(set(columns)):

        raise ValueError(
            "Duplicate column names detected."
        )

    definitions = ", ".join(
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
                {definitions}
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


def remove_staging_table(
    staging_table
):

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
# 19. ADAPTIVE PAGINATED API REQUEST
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
            "API request failed or timed out. "
            f"Retrying offset {offset:,} "
            f"with {current_count:,} records. "
            f"Attempt {retry_number}/{MAX_API_RETRIES}."
        )

        time.sleep(
            min(2 ** retry_number, 8)
        )


# ==========================================================
# 20. STANDARD PAGINATED EXTRACTION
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

                    api_total_records = (
                        reported_total
                    )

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
                        "requested."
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
                    and page_signature
                    == previous_page_signature
                ):

                    raise ValueError(
                        "Repeated API page detected. "
                        "Pagination may not be working."
                    )

                previous_page_signature = (
                    page_signature
                )

                batch_df = normalize_api_batch(
                    items
                )

                if not staging_created:

                    all_columns = list(
                        batch_df.columns
                    )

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

                    all_columns.extend(
                        new_columns
                    )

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

                status.info(
                    f"Page {pages:,} completed | "
                    f"{total_records:,} records saved."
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

        finalize_staging_table(
            staging_table,
            table_name,
            total_records,
            pages
        )

        progress.progress(1.0)

        elapsed = time.monotonic() - start_time

        status.success(
            f"Extraction completed. "
            f"{total_records:,} records saved "
            f"in {elapsed:,.1f} seconds."
        )

        return total_records

    except Exception:

        if staging_created:

            remove_staging_table(
                staging_table
            )

        raise


# ==========================================================
# 21. MATERIAL PRICE COLUMN DETECTION
# ==========================================================

def normalize_column_name(column):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(column).lower()
    )


def find_valuation_column(df):

    candidates = {
        "valuationtype",
        "valuationtyp",
        "bwtar"
    }

    for col in df.columns:

        if normalize_column_name(col) in candidates:

            return col

    raise ValueError(
        "Valuation Type column not found. "
        "The SCEF response may not contain "
        "material valuation details. "
        f"Available columns: {list(df.columns)}"
    )


def find_price_columns(df):

    """
    Identify price-related columns.

    This prevents the Material Price table
    from being populated with material
    availability records that contain no
    price information.
    """

    candidates = {
        "price",
        "materialprice",
        "standardprice",
        "movingaverageprice",
        "movingprice",
        "unitprice",
        "averageprice",
        "valuationprice",
        "stprs",
        "verpr"
    }

    price_columns = []

    for col in df.columns:

        normalized = normalize_column_name(
            col
        )

        if (
            normalized in candidates
            or normalized.endswith("price")
        ):

            price_columns.append(
                col
            )

    return price_columns


def validate_material_price_columns(df):

    valuation_column = find_valuation_column(
        df
    )

    price_columns = find_price_columns(
        df
    )

    if not price_columns:

        raise ValueError(
            "The API response contains no recognized "
            "material price column. "
            "Material Price extraction was stopped "
            "to prevent saving incomplete data. "
            f"Available columns: {list(df.columns)}"
        )

    return (
        valuation_column,
        price_columns
    )


# ==========================================================
# 22. MATERIAL PRICE BLOC FILTER
# ==========================================================

def filter_bloc_materials(df):

    if df.empty:
        return df

    valuation_column = find_valuation_column(
        df
    )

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

    return df.loc[
        mask
    ].copy()


# ==========================================================
# 23. MATERIAL PRICE EXPORT DOWNLOAD
# ==========================================================

def download_material_price_export(
    url,
    token,
    country,
    status_placeholder
):

    """
    Attempt the SCEF export endpoint.

    HTTP 500, 502, 503, and 504 are retried
    a limited number of times.

    If the export continues to fail, the
    caller can switch to the paginated API.
    """

    headers = build_headers(
        token,
        ORIGIN_URL
    )

    headers["Accept"] = (
        "text/csv, "
        "application/vnd.openxmlformats-"
        "officedocument.spreadsheetml.sheet, "
        "application/vnd.ms-excel, "
        "application/json, */*"
    )

    last_error = None

    for attempt in range(
        1,
        EXPORT_MAX_ATTEMPTS + 1
    ):

        temp_path = None

        try:

            status_placeholder.info(
                "Downloading Material Price export. "
                f"Attempt {attempt}/"
                f"{EXPORT_MAX_ATTEMPTS}."
            )

            with tempfile.NamedTemporaryFile(
                mode="wb",
                suffix=".download",
                delete=False
            ) as temp:

                temp_path = temp.name

            with create_api_session() as session:

                with session.get(
                    url,
                    headers=headers,
                    params={
                        "country": country
                    },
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

                    with open(
                        temp_path,
                        "wb"
                    ) as output:

                        for chunk in response.iter_content(
                            chunk_size=1024 * 1024
                        ):

                            if chunk:
                                output.write(chunk)

            if os.path.getsize(temp_path) == 0:

                raise ValueError(
                    "Export returned an empty file."
                )

            with open(
                temp_path,
                "rb"
            ) as file:

                signature = file.read(8)

            if signature.startswith(
                b"PK\x03\x04"
            ):

                return (
                    temp_path,
                    "xlsx",
                    content_type
                )

            if signature.startswith(
                b"\xd0\xcf\x11\xe0"
            ):

                return (
                    temp_path,
                    "xls",
                    content_type
                )

            if (
                "json" in content_type
                or signature.lstrip().startswith(
                    (b"{", b"[")
                )
            ):

                return (
                    temp_path,
                    "json",
                    content_type
                )

            return (
                temp_path,
                "csv",
                content_type
            )

        except requests.exceptions.HTTPError as error:

            last_error = error

            status_code = (
                error.response.status_code
                if error.response is not None
                else None
            )

            if status_code in (401, 403):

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

            status_placeholder.warning(
                f"Export endpoint returned HTTP "
                f"{status_code}. "
                "A fallback will be attempted "
                "if the export remains unavailable."
            )

        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError
        ) as error:

            last_error = error

            status_placeholder.warning(
                "Export request timed out or "
                "the connection failed."
            )

        finally:

            if (
                temp_path
                and os.path.exists(temp_path)
                and last_error is not None
            ):

                try:
                    os.remove(temp_path)
                except OSError:
                    pass

        if attempt < EXPORT_MAX_ATTEMPTS:

            time.sleep(
                min(2 ** attempt, 8)
            )

    raise RuntimeError(
        "SCEF export endpoint unavailable "
        "after retries."
    ) from last_error


# ==========================================================
# 24. MATERIAL PRICE FILE READER
# ==========================================================

def read_material_price_export(
    temp_path,
    export_format
):

    if export_format == "xlsx":

        df = pd.read_excel(
            temp_path,
            engine="openpyxl",
            dtype=str
        )

        return [df]

    if export_format == "xls":

        df = pd.read_excel(
            temp_path,
            dtype=str
        )

        return [df]

    if export_format == "json":

        with open(
            temp_path,
            "r",
            encoding="utf-8-sig"
        ) as file:

            payload = json.load(file)

        items = extract_api_items(
            payload
        )

        df = pd.DataFrame(
            items
        )

        return [
            df.iloc[
                start:start + MATERIAL_PRICE_CHUNK_SIZE
            ]
            for start in range(
                0,
                len(df),
                MATERIAL_PRICE_CHUNK_SIZE
            )
        ]

    # ----------------------------------------------
    # CSV
    # ----------------------------------------------

    with open(
        temp_path,
        "r",
        encoding="utf-8-sig",
        errors="replace"
    ) as sample_file:

        sample = sample_file.read(
            65536
        )

    try:

        dialect = csv.Sniffer().sniff(
            sample,
            delimiters=",;\t|"
        )

        separator = dialect.delimiter

    except csv.Error:

        separator = ","

    return pd.read_csv(
        temp_path,
        encoding="utf-8-sig",
        sep=separator,
        dtype=str,
        chunksize=MATERIAL_PRICE_CHUNK_SIZE,
        keep_default_na=False,
        on_bad_lines="error"
    )


# ==========================================================
# 25. MATERIAL PRICE EXTRACTION ENGINE
# ==========================================================

def save_material_price_batches(
    data_iterator,
    source_name
):

    """
    Save only valid BLOC-* valuation records.

    Requires both valuation type and at least
    one recognized price column.

    Uses a staging table and atomic replacement.
    """

    table_name = "material_price"

    staging_table = (
        f"_staging_material_price_"
        f"{uuid.uuid4().hex[:12]}"
    )

    staging_created = False

    total_source_records = 0
    total_bloc_records = 0
    batches_processed = 0

    all_columns = []

    progress = st.progress(0)
    status = st.empty()
    metrics_placeholder = st.empty()

    start_time = time.monotonic()

    try:

        for source_df in data_iterator:

            if source_df.empty:
                continue

            total_source_records += len(
                source_df
            )

            # ------------------------------------------
            # VALIDATE REQUIRED FIELDS
            # ------------------------------------------

            validate_material_price_columns(
                source_df
            )

            # ------------------------------------------
            # FILTER BLOC VALUATION TYPES
            # ------------------------------------------

            bloc_df = filter_bloc_materials(
                source_df
            )

            batches_processed += 1

            if bloc_df.empty:
                continue

            bloc_df = normalize_api_batch(
                bloc_df.to_dict("records")
            )

            if not staging_created:

                all_columns = list(
                    bloc_df.columns
                )

                create_staging_table(
                    staging_table,
                    all_columns
                )

                staging_created = True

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

            with metrics_placeholder.container():

                col1, col2, col3, col4 = (
                    st.columns(4)
                )

                col1.metric(
                    "Source Records",
                    f"{total_source_records:,}"
                )

                col2.metric(
                    "BLOC Records",
                    f"{total_bloc_records:,}"
                )

                col3.metric(
                    "Batches",
                    f"{batches_processed:,}"
                )

                col4.metric(
                    "Records / Second",
                    f"{total_source_records / elapsed:,.1f}"
                )

            status.info(
                f"Source: {source_name} | "
                f"Processed {total_source_records:,} | "
                f"BLOC records {total_bloc_records:,}"
            )

            progress.progress(
                min(
                    batches_processed
                    / (batches_processed + 1),
                    0.95
                )
            )

        if total_source_records == 0:

            raise ValueError(
                "No material price records returned."
            )

        if total_bloc_records == 0:

            raise ValueError(
                "No BLOC-* valuation records found."
            )

        finalize_staging_table(
            staging_table,
            table_name,
            total_bloc_records,
            batches_processed
        )

        progress.progress(1.0)

        status.success(
            f"Material Price completed using "
            f"{source_name}. "
            f"{total_bloc_records:,} BLOC-* "
            "records saved."
        )

        return total_bloc_records

    except Exception:

        if staging_created:

            remove_staging_table(
                staging_table
            )

        raise


# ==========================================================
# 26. MATERIAL PRICE PAGINATED FALLBACK
# ==========================================================

def material_price_fallback_generator(
    token,
    batch_size,
    country,
    delay,
    status_placeholder
):

    """
    Retrieve material records through the
    standard paginated Material Overview API.

    The caller validates valuation and price
    columns before saving.
    """

    url = CONFIG[
        "Material Price"
    ]["fallback_endpoint"]

    headers = build_headers(
        token,
        ORIGIN_URL
    )

    offset = 0
    pages = 0
    total_records = 0

    previous_signature = None

    api_total = None

    current_batch_size = int(
        batch_size
    )

    with create_api_session() as session:

        while True:

            status_placeholder.info(
                "Material Price fallback | "
                f"Page {pages + 1:,} | "
                f"Offset {offset:,} | "
                f"Batch {current_batch_size:,}"
            )

            (
                items,
                actual_batch_size,
                reported_total
            ) = fetch_api_page(
                session=session,
                url=url,
                headers=headers,
                country=country,
                filters=[],
                offset=offset,
                requested_count=current_batch_size,
                min_batch_size=MIN_API_BATCH_SIZE,
                status_placeholder=status_placeholder
            )

            current_batch_size = (
                actual_batch_size
            )

            if reported_total is not None:

                api_total = reported_total

            if not items:
                break

            if not all(
                isinstance(item, dict)
                for item in items
            ):

                raise ValueError(
                    "Fallback API returned invalid records."
                )

            if len(items) > actual_batch_size:

                raise ValueError(
                    "Fallback API returned more records "
                    "than requested."
                )

            signature = hashlib.sha256(
                json.dumps(
                    items,
                    sort_keys=True,
                    default=str
                ).encode("utf-8")
            ).hexdigest()

            if (
                previous_signature is not None
                and signature == previous_signature
            ):

                raise ValueError(
                    "Fallback API repeated the previous page."
                )

            previous_signature = signature

            batch_df = pd.DataFrame(
                items
            )

            # Validate before continuing through
            # the entire material dataset.

            validate_material_price_columns(
                batch_df
            )

            yield batch_df

            count = len(items)

            total_records += count
            offset += count
            pages += 1

            if (
                api_total is not None
                and total_records >= api_total
            ):
                break

            if delay > 0:
                time.sleep(delay)


# ==========================================================
# 27. MATERIAL PRICE MAIN REFRESH
# ==========================================================

def refresh_material_price(
    token,
    batch_size,
    delay,
    enable_fallback=True
):

    """
    Strategy:

    1. Try SCEF export endpoint.
    2. Retry temporary server errors.
    3. If unavailable, use paginated fallback.
    4. Validate valuation and price columns.
    5. Keep only BLOC-* records.
    6. Atomically replace PostgreSQL table.
    """

    status = st.empty()

    temp_path = None

    export_error = None

    try:

        # ----------------------------------------------
        # PRIMARY: EXPORT ENDPOINT
        # ----------------------------------------------

        try:

            (
                temp_path,
                export_format,
                content_type
            ) = download_material_price_export(
                url=CONFIG[
                    "Material Price"
                ]["endpoint"],
                token=token,
                country=COUNTRY,
                status_placeholder=status
            )

            status.success(
                "Material Price export downloaded. "
                f"Format: {export_format.upper()}."
            )

            data_iterator = read_material_price_export(
                temp_path,
                export_format
            )

            return save_material_price_batches(
                data_iterator,
                source_name="SCEF Export API"
            )

        except requests.exceptions.HTTPError as error:

            status_code = (
                error.response.status_code
                if error.response is not None
                else None
            )

            if status_code in (401, 403):
                raise

            export_error = error

        except Exception as error:

            export_error = error

        # ----------------------------------------------
        # FALLBACK CONTROL
        # ----------------------------------------------

        if not enable_fallback:

            raise RuntimeError(
                "Material Price export failed. "
                f"Reason: {export_error}"
            ) from export_error

        status.warning(
            "Material Price export unavailable. "
            "Switching to paginated Material Overview API."
        )

        # Optional dedicated fallback token.
        # Otherwise use the Material Price token.

        fallback_token = (
            get_material_price_fallback_token()
            or token
        )

        fallback_iterator = (
            material_price_fallback_generator(
                token=fallback_token,
                batch_size=batch_size,
                country=COUNTRY,
                delay=delay,
                status_placeholder=status
            )
        )

        try:

            return save_material_price_batches(
                fallback_iterator,
                source_name="Paginated Material API"
            )

        except Exception as fallback_error:

            raise RuntimeError(
                "Material Price extraction failed. "
                f"Export error: {export_error}. "
                f"Fallback error: {fallback_error}. "
                "Existing PostgreSQL data preserved."
            ) from fallback_error

    finally:

        if (
            temp_path
            and os.path.exists(temp_path)
        ):

            try:
                os.remove(temp_path)
            except OSError:
                logging.exception(
                    "Unable to remove temporary export."
                )


# ==========================================================
# 28. CSV EXPORT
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

            result_columns = list(
                result.keys()
            )

            included_indexes = [
                index
                for index, col in enumerate(
                    result_columns
                )
                if col != "_scef_row_id"
            ]

            writer = csv.writer(
                temp_file
            )

            writer.writerow([
                result_columns[index]
                for index in included_indexes
            ])

            while True:

                rows = result.fetchmany(
                    CSV_BATCH_SIZE
                )

                if not rows:
                    break

                for row in rows:

                    writer.writerow([
                        row[index]
                        for index in included_indexes
                    ])

        temp_file.close()

        return temp_path

    except Exception:

        temp_file.close()

        if os.path.exists(temp_path):
            os.remove(temp_path)

        raise


# ==========================================================
# 29. NAVIGATION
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

cfg = CONFIG[
    active_tab
]

st.header(
    cfg["title"]
)


# ==========================================================
# 30. ACTIVE CONFIGURATION
# ==========================================================

api_url = cfg["endpoint"]

table_name = cfg["table"]

auth_token = get_api_token(
    cfg
)

is_material_price = (
    active_tab == "Material Price"
)


# ==========================================================
# 31. SIDEBAR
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

    # ----------------------------------------------
    # MATERIAL PRICE SETTINGS
    # ----------------------------------------------

    if is_material_price:

        st.subheader(
            "Material Price Settings"
        )

        st.info(
            "Only valuation types starting "
            "with BLOC- will be retained."
        )

        enable_fallback = st.checkbox(
            "Enable Paginated API Fallback",
            value=True,
            key="material_price_fallback"
        )

        batch_size = st.number_input(
            "Fallback Rows per API Call",
            min_value=100,
            max_value=5000,
            value=500,
            step=100,
            key="material_price_batch"
        )

        delay_sec = st.slider(
            "Fallback Delay Between Calls (sec)",
            min_value=0.0,
            max_value=3.0,
            value=0.2,
            step=0.1,
            key="material_price_delay"
        )

        apply_filter = False
        max_pages = 0

        st.caption(
            "The application first attempts the "
            "SCEF export endpoint. If it fails, "
            "the paginated API is used."
        )

        st.caption(
            "The fallback must contain both "
            "valuation type and price columns."
        )

    # ----------------------------------------------
    # STANDARD API SETTINGS
    # ----------------------------------------------

    else:

        enable_fallback = False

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
                "Tracking WO supports requests up "
                "to 10,000 records. The application "
                "automatically reduces the batch "
                "size if the API times out."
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
        "Saved records remain available "
        "without a Bearer Token."
    )


# ==========================================================
# 32. REFRESH DATABASE
# ==========================================================

if refresh_data:

    if not auth_token:

        st.error(
            "Bearer Token not configured."
        )

    else:

        try:

            with st.spinner(
                "Extracting SCEF records..."
            ):

                # --------------------------------------
                # MATERIAL PRICE
                # --------------------------------------

                if is_material_price:

                    total_saved = refresh_material_price(
                        token=auth_token,
                        batch_size=int(batch_size),
                        delay=delay_sec,
                        enable_fallback=enable_fallback
                    )

                # --------------------------------------
                # STANDARD APIS
                # --------------------------------------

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
                        origin=ORIGIN_URL
                    )

                    total_saved = fetch_and_save_to_postgresql(
                        url=api_url,
                        headers=headers,
                        country=COUNTRY,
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
# 33. DATABASE OVERVIEW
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
    # 34. SEARCH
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

        elif is_material_price:

            st.info(
                "Valuation Type: BLOC-*"
            )

    # ======================================================
    # 35. FILTERED COUNT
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
    # 36. KPI METRICS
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
    # 37. DATABASE PAGINATION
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
    # 38. CSV EXPORT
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
