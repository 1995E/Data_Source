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

    copy_sql = (
        f"COPY {quote_identifier(table_name)} "
        f"({quoted_columns}) FROM STDIN"
    )

    raw_connection = engine.raw_connection()

    try:

        cursor = raw_connection.cursor()

        try:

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

            elif hasattr(cursor, "copy_expert"):

                buffer = io.StringIO()

                writer = csv.writer(
                    buffer,
                    quoting=csv.QUOTE_MINIMAL,
                    lineterminator="\n"
                )

                null_marker = "__SCEF_SQL_NULL__"

                for row in df.itertuples(
                    index=False,
                    name=None
                ):

                    writer.writerow([
                        null_marker if value is None else str(value)
                        for value in row
                    ])

                buffer.seek(0)

                copy_csv_sql = (
                    f"COPY {quote_identifier(table_name)} "
                    f"({quoted_columns}) "
                    "FROM STDIN WITH "
                    "(FORMAT CSV, NULL '__SCEF_SQL_NULL__')"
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
# 16. MATERIAL PRICE UTILITIES
# ==========================================================

def normalize_material_number(value):

    """
    Normalize material numbers for reliable matching.

    Examples:
    12345.0 -> 12345
    ' 12345 ' -> 12345

    Leading zeros in text values are preserved.
    """

    if pd.isna(value):
        return None

    value = str(value).strip()

    if not value:
        return None

    if value.lower() in ("nan", "none", "null"):
        return None

    if re.fullmatch(r"\d+\.0+", value):
        value = value.split(".")[0]

    return value


def normalize_column_name(value):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower()
    )


def identify_excel_columns(df):

    """
    Identify required Excel columns even when
    capitalization or spacing differs.
    """

    column_map = {
        normalize_column_name(col): col
        for col in df.columns
    }

    material_candidates = [
        "materialnumber",
        "materialno",
        "materialnum",
        "material"
    ]

    valuation_candidates = [
        "valuationtype",
        "valuation"
    ]

    price_candidates = [
        "itemprice",
        "unitprice"
    ]

    def find_column(candidates):

        for candidate in candidates:

            if candidate in column_map:
                return column_map[candidate]

        return None

    material_col = find_column(material_candidates)

    valuation_col = find_column(valuation_candidates)

    price_col = find_column(price_candidates)

    missing = []

    if material_col is None:
        missing.append("Material Number")

    if valuation_col is None:
        missing.append("Valuation Type")

    if price_col is None:
        missing.append("Item Price")

    if missing:

        raise ValueError(
            "Missing required Excel columns: "
            + ", ".join(missing)
            + ". Available columns: "
            + ", ".join(map(str, df.columns))
        )

    return material_col, valuation_col, price_col


# ==========================================================
# 17. PROCESS MATERIAL PRICE EXCEL
# ==========================================================

def process_material_price_excel(uploaded_file):

    """
    Reads Excel and keeps only BLOC-* valuation types.

    Returns:
        processed_df
        statistics
    """

    excel_df = pd.read_excel(
        uploaded_file,
        dtype=str,
        engine="openpyxl"
    )

    if excel_df.empty:

        raise ValueError(
            "The uploaded Excel file is empty."
        )

    (
        material_col,
        valuation_col,
        price_col
    ) = identify_excel_columns(excel_df)

    original_count = len(excel_df)

    # ------------------------------------------------------
    # FILTER VALUATION TYPE
    # ------------------------------------------------------

    valuation_series = (
        excel_df[valuation_col]
        .fillna("")
        .astype(str)
        .str.strip()
        .str.upper()
    )

    bloc_mask = valuation_series.str.match(
        r"^BLOC-.*$",
        na=False
    )

    bloc_df = excel_df.loc[bloc_mask].copy()

    if bloc_df.empty:

        raise ValueError(
            "No records found with Valuation Type "
            "starting with BLOC-."
        )

    # ------------------------------------------------------
    # NORMALIZE MATERIAL NUMBER
    # ------------------------------------------------------

    bloc_df["materialNumber"] = (
        bloc_df[material_col]
        .map(normalize_material_number)
    )

    bloc_df = bloc_df[
        bloc_df["materialNumber"].notna()
    ].copy()

    if bloc_df.empty:

        raise ValueError(
            "No valid material numbers found."
        )

    # ------------------------------------------------------
    # NORMALIZE PRICE
    # ------------------------------------------------------

    bloc_df["Item Price"] = (
        bloc_df[price_col]
        .astype("string")
        .str.strip()
    )

    # ------------------------------------------------------
    # STANDARDIZE VALUATION TYPE
    # ------------------------------------------------------

    bloc_df["Valuation Type"] = (
        bloc_df[valuation_col]
        .astype(str)
        .str.strip()
        .str.upper()
    )

    # ------------------------------------------------------
    # REMOVE DUPLICATE MATERIAL NUMBERS
    # ------------------------------------------------------

    duplicate_count = int(
        bloc_df.duplicated(
            subset=["materialNumber"]
        ).sum()
    )

    bloc_df = bloc_df.drop_duplicates(
        subset=["materialNumber"],
        keep="first"
    ).copy()

    # ------------------------------------------------------
    # PREPARE DATABASE COLUMNS
    # ------------------------------------------------------

    result_df = bloc_df[
        [
            "materialNumber",
            "Valuation Type",
            "Item Price"
        ]
    ].copy()

    result_df = result_df.rename(
        columns={
            "Valuation Type": "valuationType",
            "Item Price": "itemPrice"
        }
    )

    result_df = result_df.reset_index(drop=True)

    statistics = {
        "original_records": original_count,
        "bloc_records": int(bloc_mask.sum()),
        "unique_materials": len(result_df),
        "duplicate_materials": duplicate_count
    }

    return result_df, statistics


# ==========================================================
# 18. MATERIAL PRICE DATABASE STORAGE
# ==========================================================

def save_material_prices_to_postgresql(price_df):

    """
    Atomically replace material_price and synchronize
    material_overview in one database transaction.

    The previous tables remain available if the
    operation fails.
    """

    if price_df.empty:

        raise ValueError(
            "No material prices available to save."
        )

    staging_table = (
        "_staging_material_price_"
        + uuid.uuid4().hex[:12]
    )

    staging_created = False

    try:

        with engine.begin() as conn:

            conn.execute(text(f"""
                CREATE TABLE
                {quote_identifier(staging_table)}
                (
                    _scef_row_id BIGINT
                    GENERATED ALWAYS AS IDENTITY
                    PRIMARY KEY,

                    "materialNumber" TEXT,

                    "valuationType" TEXT,

                    "itemPrice" TEXT
                )
            """))

        staging_created = True

        copy_dataframe_to_postgresql(
            price_df,
            staging_table
        )

        with engine.begin() as conn:

            conn.execute(text("""
                SELECT pg_advisory_xact_lock(
                    hashtext('scef_material_price')
                )
            """))

            conn.execute(text("""
                SELECT pg_advisory_xact_lock(
                    hashtext('material_overview')
                )
            """))

            conn.execute(text("""
                DROP TABLE IF EXISTS material_price
            """))

            conn.execute(text(f"""
                ALTER TABLE
                {quote_identifier(staging_table)}
                RENAME TO material_price
            """))

            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS
                idx_material_price_number
                ON material_price ("materialNumber")
            """))

            # Update existing Material Overview immediately.
            synchronize_material_prices(conn)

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
                        'material_price',
                        :refresh_time,
                        :total_records,
                        1,
                        TRUE
                    )
                """),
                {
                    "refresh_time": datetime.now(
                        timezone.utc
                    ),
                    "total_records": len(price_df)
                }
            )

        return len(price_df)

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
                    "Failed to remove material price staging table"
                )

        raise


# ==========================================================
# 19. SYNCHRONIZE MATERIAL PRICES
# ==========================================================

def synchronize_material_prices(conn):

    """
    Add and populate 'Unit price' in Material Overview.

    This function uses the same SQL transaction
    supplied by the caller.
    """

    material_exists = conn.execute(
        text("""
            SELECT to_regclass(
                'public.material_overview'
            )
        """)
    ).scalar()

    price_exists = conn.execute(
        text("""
            SELECT to_regclass(
                'public.material_price'
            )
        """)
    ).scalar()

    if not material_exists or not price_exists:
        return 0

    material_columns = [
        col["name"]
        for col in inspect(conn).get_columns(
            "material_overview"
        )
    ]

    if "materialNumber" not in material_columns:

        logging.warning(
            "materialNumber column not found "
            "in Material Overview."
        )

        return 0

    # ------------------------------------------------------
    # CREATE UNIT PRICE COLUMN
    # ------------------------------------------------------

    conn.execute(text("""
        ALTER TABLE material_overview
        ADD COLUMN IF NOT EXISTS "Unit price" TEXT
    """))

    # ------------------------------------------------------
    # RESET OLD PRICES
    # ------------------------------------------------------

    conn.execute(text("""
        UPDATE material_overview
        SET "Unit price" = NULL
        WHERE "Unit price" IS NOT NULL
    """))

    # ------------------------------------------------------
    # UPDATE PRICES USING MATERIAL NUMBER
    # ------------------------------------------------------

    query = text("""
        UPDATE material_overview AS m

        SET "Unit price" = p."itemPrice"

        FROM material_price AS p

        WHERE
            TRIM(
                REGEXP_REPLACE(
                    CAST(m."materialNumber" AS TEXT),
                    '\\.0+$',
                    ''
                )
            )
            =
            p."materialNumber"
    """)

    result = conn.execute(query)

    return result.rowcount


# ==========================================================
# 20. API REQUEST WITH ADAPTIVE BATCH SIZE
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
# 21. API EXTRACTION TO POSTGRESQL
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

                    if not all_columns:

                        raise ValueError(
                            "API returned records without columns."
                        )

                    if "_scef_row_id" in all_columns:

                        raise ValueError(
                            "Reserved column name conflict."
                        )

                    # Unit price is derived from Material Price.
                    # It must not be taken from the API response.
                    if table_name == "material_overview":

                        if "Unit price" in all_columns:

                            batch_df = batch_df.drop(
                                columns=["Unit price"]
                            )

                            all_columns = list(batch_df.columns)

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

                # ------------------------------------------
                # ADD NEW COLUMNS
                # ------------------------------------------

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
                                {quote_identifier(col)} TEXT
                            """))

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

                del batch_df
                del items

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
                f"Extraction stopped after {pages:,} pages. "
                "Existing database preserved. "
                "Set Max Pages to 0 for a complete refresh."
            )

        # --------------------------------------------------
        # ATOMIC TABLE REPLACEMENT
        # --------------------------------------------------

        with engine.begin() as conn:

            conn.execute(
                text("""
                    SELECT pg_advisory_xact_lock(
                        hashtext(:table_name)
                    )
                """),
                {"table_name": table_name}
            )

            if table_name == "material_overview":

                conn.execute(text("""
                    SELECT pg_advisory_xact_lock(
                        hashtext('scef_material_price')
                    )
                """))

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

            # ----------------------------------------------
            # AUTOMATIC MATERIAL PRICE SYNCHRONIZATION
            # ----------------------------------------------

            if table_name == "material_overview":

                synchronize_material_prices(conn)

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
# 22. CSV EXPORT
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
# 23. NAVIGATION
# ==========================================================

NAVIGATION_TABS = [
    "Tracking WO",
    "Material Overview",
    "Material Price",
    "MRP Review"
]

active_tab = st.segmented_control(
    "Navigation Tabs",
    NAVIGATION_TABS,
    default="Tracking WO"
)

if active_tab is None:
    active_tab = "Tracking WO"


# ==========================================================
# 24. MATERIAL PRICE TAB
# ==========================================================

if active_tab == "Material Price":

    st.header("💰 Material Price Management")

    st.info(
        "Upload an Excel file containing Material Number, "
        "Valuation Type and Item Price. "
        "Only BLOC-* valuation types will be imported."
    )

    # ------------------------------------------------------
    # UPLOAD EXCEL
    # ------------------------------------------------------

    st.subheader("Import Material Prices")

    uploaded_price_file = st.file_uploader(
        "Upload Material Price Excel File",
        type=["xlsx"],
        key="material_price_upload"
    )

    if uploaded_price_file is not None:

        try:

            with st.spinner(
                "Reading and filtering material prices..."
            ):

                price_df, price_stats = (
                    process_material_price_excel(
                        uploaded_price_file
                    )
                )

            st.success(
                "Excel file processed successfully."
            )

            # ------------------------------------------------
            # IMPORT STATISTICS
            # ------------------------------------------------

            col1, col2, col3, col4 = st.columns(4)

            col1.metric(
                "Original Records",
                f"{price_stats['original_records']:,}"
            )

            col2.metric(
                "BLOC Records",
                f"{price_stats['bloc_records']:,}"
            )

            col3.metric(
                "Unique Materials",
                f"{price_stats['unique_materials']:,}"
            )

            col4.metric(
                "Duplicate Materials",
                f"{price_stats['duplicate_materials']:,}"
            )

            if price_stats["duplicate_materials"] > 0:

                st.warning(
                    "Some materials have multiple BLOC "
                    "valuation types. The first occurrence "
                    "in the Excel file will be used."
                )

            # ------------------------------------------------
            # PREVIEW IMPORT DATA
            # ------------------------------------------------

            st.subheader("Filtered Material Prices Preview")

            st.dataframe(
                price_df.head(1000),
                use_container_width=True,
                hide_index=True,
                height=450
            )

            st.caption(
                "Showing up to 1,000 records. "
                "All filtered records will be imported."
            )

            # ------------------------------------------------
            # SAVE TO POSTGRESQL
            # ------------------------------------------------

            if st.button(
                "💾 Save Material Prices to PostgreSQL",
                type="primary",
                use_container_width=True
            ):

                try:

                    with st.spinner(
                        "Saving prices and updating "
                        "Material Overview..."
                    ):

                        saved_count = (
                            save_material_prices_to_postgresql(
                                price_df
                            )
                        )

                    st.success(
                        f"{saved_count:,} material prices "
                        "saved successfully."
                    )

                    st.success(
                        "Material Overview price "
                        "synchronization completed."
                    )

                except Exception as error:

                    st.error(
                        f"Material price import failed: {error}"
                    )

                    st.info(
                        "Previously saved database records "
                        "were preserved."
                    )

        except Exception as error:

            st.error(
                f"Unable to process Excel file: {error}"
            )

    st.divider()

    # ------------------------------------------------------
    # MATERIAL PRICE DATABASE INFORMATION
    # ------------------------------------------------------

    st.subheader("Saved Material Prices")

    if table_exists("material_price"):

        saved_prices = count_database_records(
            "material_price"
        )

        st.metric(
            "Materials with BLOC Prices",
            f"{saved_prices:,}"
        )

        last_price_refresh = get_last_refresh(
            "material_price"
        )

        if last_price_refresh:

            st.caption(
                "Last successful price import (UTC): "
                f"{last_price_refresh[0]}"
            )

    else:

        st.warning(
            "No material price database found. "
            "Upload an Excel file to initialize it."
        )


# ==========================================================
# 25. STANDARD API TABS
# ==========================================================

else:

    cfg = CONFIG[active_tab]

    st.header(cfg["title"])

    api_url = cfg["endpoint"]
    origin_url = ORIGIN_URL
    country = COUNTRY
    table_name = cfg["table"]

    auth_token = get_api_token(cfg)

    # ======================================================
    # 26. SIDEBAR
    # ======================================================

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
                "Tracking WO allows requests up to 10,000 "
                "records. The application automatically "
                "reduces batch size if the API times out."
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

        st.caption("Database: Shared PostgreSQL")

        st.caption(
            "Saved records remain available without "
            "a SCEF Bearer Token."
        )

        if active_tab == "Material Overview":

            st.divider()

            st.subheader("Material Price Integration")

            if table_exists("material_price"):

                price_count = count_database_records(
                    "material_price"
                )

                st.success(
                    f"{price_count:,} BLOC material prices "
                    "available."
                )

            else:

                st.warning(
                    "No material prices imported."
                )

    # ======================================================
    # 27. REFRESH DATABASE
    # ======================================================

    if refresh_data:

        if not auth_token:

            st.error("Bearer Token not configured.")

        else:

            filters = []

            if apply_filter and cfg["default_filter"]:
                filters = [cfg["default_filter"]]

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

                    if table_exists("material_price"):

                        st.success(
                            "Material prices automatically "
                            "synchronized."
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

if active_tab == "Material Price":

    table_name = "material_price"

else:

    table_name = CONFIG[active_tab]["table"]


if table_exists(table_name):

    total_records = count_database_records(table_name)

    st.success(
        f"{total_records:,} records available "
        "in PostgreSQL."
    )

    last_refresh = get_last_refresh(table_name)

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

    columns = get_table_columns(table_name)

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

    # ======================================================
    # 32. MATERIAL PRICE COVERAGE
    # ======================================================

    if active_tab == "Material Overview":

        if "Unit price" in columns:

            with engine.connect() as conn:

                matched_prices = conn.execute(
                    text("""
                        SELECT COUNT(*)
                        FROM material_overview
                        WHERE "Unit price" IS NOT NULL
                          AND TRIM("Unit price") <> ''
                    """)
                ).scalar()

            coverage = (
                matched_prices / total_records * 100
                if total_records > 0
                else 0
            )

            col1, col2, col3 = st.columns(3)

            col1.metric(
                "Materials with Price",
                f"{matched_prices:,}"
            )

            col2.metric(
                "Materials without Price",
                f"{total_records - matched_prices:,}"
            )

            col3.metric(
                "Price Coverage",
                f"{coverage:.1f}%"
            )

        else:

            st.info(
                "Unit price information is not yet "
                "available. Import the Material Price "
                "Excel file to populate prices."
            )

    st.divider()

    # ======================================================
    # 33. DATABASE PAGINATION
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

    if st.session_state.get(filter_key) != current_filter:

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

    # ------------------------------------------------------
    # DISPLAY UNIT PRICE NEAR MATERIAL NUMBER
    # ------------------------------------------------------

    if active_tab == "Material Overview":

        if (
            "materialNumber" in page_df.columns
            and "Unit price" in page_df.columns
        ):

            ordered_columns = list(page_df.columns)

            ordered_columns.remove("Unit price")

            material_index = ordered_columns.index(
                "materialNumber"
            )

            ordered_columns.insert(
                material_index + 1,
                "Unit price"
            )

            page_df = page_df[
                ordered_columns
            ]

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
    # 34. CSV EXPORT
    # ======================================================

    st.divider()

    st.subheader("Export Database Records")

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

                old_path = st.session_state.get(
                    export_key
                )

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

        except Exception as error:

            st.error(
                f"CSV export failed: {error}"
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

        csv_size = os.path.getsize(csv_path)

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

    if active_tab == "Material Price":

        st.info(
            "Upload a Material Price Excel file "
            "and save it to PostgreSQL."
        )

    else:

        st.info(
            "Configure the appropriate Bearer Token "
            "in Streamlit Secrets and refresh the dataset."
        )
