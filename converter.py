import os
import re
import csv
import json
import time
import math
import uuid
import tempfile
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

DATABASE_URL = st.secrets["DATABASE_URL"]

PAGE_SIZE = 1000
DB_BATCH_SIZE = 2000
CSV_BATCH_SIZE = 5000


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

API_BASE = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

COUNTRY = "Angola"

# IMPORTANT:
# Confirm this URL in browser DevTools.
# The screenshot shows an export endpoint, but does not
# confirm that it returns the price/valuation report.
#
# Configure the verified endpoint in Streamlit Secrets:
#
# PRICE_EXPORT_URL = "https://.../verified-export-url"
#
# If not configured, the URL below is only a candidate.

PRICE_EXPORT_URL = st.secrets.get(
    "PRICE_EXPORT_URL",
    (
        API_BASE
        + "/api/v1/material/availability-on-stock/export?country=Angola"
    )
)

CONFIG = {

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            API_BASE
            + "/api/v1/material/availability-on-stock"
        ),

        "table": "material_overview",

        "button": "Refresh Materials",

        "mode": "api",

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
            API_BASE
            + "/api/v1/mrp/list"
        ),

        "table": "planned_orders",

        "button": "Refresh Planned Orders",

        "mode": "api",

        "default_filter": {
            "name": "Planned Order Status",
            "selected": ["Opened"],
            "currentlyShown": 100
        }
    },

    "Material Price & Valuation": {

        "title": "SCEF Material Price & Stock Valuation",

        "endpoint": PRICE_EXPORT_URL,

        "table": "material_stock_valuation",

        "source_table": "material_price_valuation",

        "button": "Refresh Price & Valuation",

        "mode": "valuation",

        "default_filter": None
    }
}


# ==========================================================
# 4. SESSION STATE
# ==========================================================

if "auth_token" not in st.session_state:
    st.session_state.auth_token = ""


# ==========================================================
# 5. ALLOWED DATABASE TABLES
# ==========================================================

ALLOWED_TABLES = {

    "material_overview",

    "planned_orders",

    "material_price_valuation",

    "material_stock_valuation"
}


def validate_table_name(table_name):

    if table_name not in ALLOWED_TABLES:

        raise ValueError(
            f"Invalid database table: {table_name}"
        )

    return table_name


def quote_identifier(identifier):

    return '"' + identifier.replace('"', '""') + '"'


# ==========================================================
# 6. DATABASE UTILITIES
# ==========================================================

def table_exists(table_name):

    validate_table_name(table_name)

    return inspect(engine).has_table(table_name)


def get_table_columns(table_name):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return []

    inspector = inspect(engine)

    return [
        col["name"]
        for col in inspector.get_columns(table_name)
    ]


def get_database_size():

    query = text("""
        SELECT pg_database_size(current_database())
    """)

    with engine.connect() as conn:

        size_bytes = conn.execute(query).scalar()

    return float(size_bytes or 0) / (1024 * 1024)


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

def save_refresh_history(
    conn,
    table_name,
    total_records,
    pages_fetched=1
):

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
# 12. RECOMMENDATION OPTIONS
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
# 13. API AUTHENTICATION
# ==========================================================

def build_headers(token, origin):

    origin = origin.strip().rstrip("/")

    return {

        "Authorization": f"Bearer {token.strip()}",

        "Accept": (
            "application/json, text/plain, "
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet, */*"
        ),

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
            "records"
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
# 15. NORMALIZE RECORDS
# ==========================================================

def normalize_api_batch(items):

    df = pd.DataFrame(items)

    if df.empty:
        return df

    for col in df.columns:

        df[col] = df[col].map(
            lambda value: (
                json.dumps(value)
                if isinstance(value, (dict, list))
                else value
            )
        )

        df[col] = df[col].map(
            lambda value: (
                None
                if value is None or pd.isna(value)
                else str(value)
            )
        )

    return df


# ==========================================================
# 16. ATOMIC DATABASE REPLACEMENT
# ==========================================================

def replace_table_from_dataframe(
    df,
    table_name,
    pages_fetched=1
):

    validate_table_name(table_name)

    if df.empty:

        raise ValueError(
            "Empty dataset. Existing table preserved."
        )

    staging_table = (
        f"_staging_{table_name}_"
        f"{uuid.uuid4().hex[:12]}"
    )

    try:

        with engine.begin() as conn:

            df.to_sql(
                staging_table,
                conn,
                if_exists="replace",
                index=False,
                chunksize=DB_BATCH_SIZE,
                method="multi"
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

            save_refresh_history(
                conn,
                table_name,
                len(df),
                pages_fetched
            )

        return len(df)

    finally:

        with engine.begin() as conn:

            conn.execute(text(f"""
                DROP TABLE IF EXISTS
                {quote_identifier(staging_table)}
            """))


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

                batch_df = normalize_api_batch(items)

                if not staging_created:

                    all_columns = list(batch_df.columns)

                    if not all_columns:

                        raise ValueError(
                            "API returned no columns."
                        )

                    if "_scef_row_id" in all_columns:

                        raise ValueError(
                            "Reserved column conflict."
                        )

                    definitions = ", ".join(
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

                                {definitions}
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

                with engine.begin() as conn:

                    batch_df.to_sql(
                        staging_table,
                        conn,
                        if_exists="append",
                        index=False,
                        chunksize=DB_BATCH_SIZE,
                        method="multi"
                    )

                batch_count = len(batch_df)

                total_records += batch_count
                pages += 1

                status.text(
                    f"Page {pages:,} | "
                    f"Saved {total_records:,} records"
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

                if delay > 0:
                    time.sleep(delay)

        if total_records == 0:

            raise ValueError(
                "API returned zero records."
            )

        if not extraction_complete:

            raise ValueError(
                "Extraction incomplete. "
                "Set Max Pages to 0."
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

            save_refresh_history(
                conn,
                table_name,
                total_records,
                pages
            )

        progress.progress(1.0)

        return total_records

    finally:

        if staging_created:

            with engine.begin() as conn:

                conn.execute(text(f"""
                    DROP TABLE IF EXISTS
                    {quote_identifier(staging_table)}
                """))


# ==========================================================
# 18. PRICE EXPORT EXTRACTION
# ==========================================================

def fetch_price_export(
    url,
    headers,
    country
):

    # This is a configurable candidate request.
    # Replace method/parameters with the exact
    # successful browser Network request if needed.

    params = {
        "country": country
    }

    with requests.Session() as session:

        response = session.get(
            url,
            headers=headers,
            params=params,
            timeout=180
        )

        response.raise_for_status()

        content_type = response.headers.get(
            "Content-Type",
            ""
        ).lower()

        content = response.content

    if not content:

        raise ValueError(
            "Price export returned an empty response."
        )

    # Excel XLSX

    if content.startswith(b"PK\x03\x04"):

        from io import BytesIO

        df = pd.read_excel(
            BytesIO(content),
            dtype=str,
            engine="openpyxl"
        )

    # JSON

    elif (
        "json" in content_type
        or content.lstrip().startswith((b"{", b"["))
    ):

        data = response.json()

        items = extract_api_items(data)

        df = pd.DataFrame(items)

    # CSV

    else:

        from io import BytesIO

        df = pd.read_csv(
            BytesIO(content),
            dtype=str,
            sep=None,
            engine="python",
            encoding="utf-8-sig"
        )

    if df.empty:

        raise ValueError(
            "Price export contains no records."
        )

    df.columns = [
        str(col).strip()
        for col in df.columns
    ]

    if df.columns.duplicated().any():

        raise ValueError(
            "Price export contains duplicate column names."
        )

    df = normalize_api_batch(
        df.to_dict(orient="records")
    )

    return df


# ==========================================================
# 19. COLUMN IDENTIFICATION
# ==========================================================

def normalize_column_name(value):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower()
    )


def find_column(
    columns,
    candidates,
    required=True
):

    lookup = {
        normalize_column_name(col): col
        for col in columns
    }

    for candidate in candidates:

        normalized = normalize_column_name(
            candidate
        )

        if normalized in lookup:

            return lookup[normalized]

    if required:

        raise ValueError(
            "Required column not found. "
            f"Expected one of: {candidates}. "
            f"Available columns: {list(columns)}"
        )

    return None


# ==========================================================
# 20. MATERIAL MATCHING CONFIGURATION
# ==========================================================

MATERIAL_COLUMNS = [
    "Material N°",
    "Material No",
    "Material Number",
    "Material",
    "materialNumber",
    "materialCode",
    "materialNo"
]

DESCRIPTION_COLUMNS = [
    "Material Description",
    "Material description",
    "Description",
    "materialDescription"
]

PLANT_CODE_COLUMNS = [
    "Plant Code",
    "Plant code",
    "plantCode",
    "PlantCode"
]

PLANT_COLUMNS = [
    "Plant",
    "Plant Name",
    "plantName"
]

PRICE_COLUMNS = [
    "Item price",
    "Item Price",
    "ItemPrice",
    "Unit Price",
    "UnitPrice"
]

STOCK_VALUE_COLUMNS = [
    "Stock value",
    "Stock Value",
    "StockValue",
    "Total Stock Value",
    "TotalStockValue"
]

VALUATION_COLUMNS = [
    "Valuation Type",
    "Valuation type",
    "ValuationType",
    "valuationType"
]

CURRENCY_COLUMNS = [
    "Currency",
    "Currency Code",
    "CurrencyCode"
]


# ==========================================================
# 21. BUILD MATERIAL STOCK VALUATION DATABASE
# ==========================================================

def build_material_stock_valuation():

    if not table_exists("material_overview"):

        raise ValueError(
            "Material Overview database not found."
        )

    if not table_exists("material_price_valuation"):

        raise ValueError(
            "Price & Valuation database not found."
        )

    overview_columns = get_table_columns(
        "material_overview"
    )

    price_columns = get_table_columns(
        "material_price_valuation"
    )

    material_col = find_column(
        overview_columns,
        MATERIAL_COLUMNS
    )

    price_material_col = find_column(
        price_columns,
        MATERIAL_COLUMNS
    )

    plant_col = find_column(
        overview_columns,
        PLANT_CODE_COLUMNS
    )

    price_plant_col = find_column(
        price_columns,
        PLANT_CODE_COLUMNS
    )

    description_col = find_column(
        overview_columns,
        DESCRIPTION_COLUMNS,
        required=False
    )

    plant_name_col = find_column(
        overview_columns,
        PLANT_COLUMNS,
        required=False
    )

    item_price_col = find_column(
        price_columns,
        PRICE_COLUMNS
    )

    stock_value_col = find_column(
        price_columns,
        STOCK_VALUE_COLUMNS
    )

    valuation_col = find_column(
        price_columns,
        VALUATION_COLUMNS,
        required=False
    )

    currency_col = find_column(
        price_columns,
        CURRENCY_COLUMNS,
        required=False
    )

    def q(col):
        return quote_identifier(col)

    def optional_expression(alias, col):

        if col is None:
            return "NULL::TEXT"

        return f"{alias}.{q(col)}"

    # Material Overview may have several records per
    # material/plant due to storage bins or other fields.
    # Deduplicate to prevent multiplying price rows.

    # Price export may have several valuation types.
    # Preserve those rows rather than aggregating them.

    description_expr = optional_expression(
        "m",
        description_col
    )

    plant_name_expr = optional_expression(
        "m",
        plant_name_col
    )

    valuation_expr = optional_expression(
        "p",
        valuation_col
    )

    currency_expr = optional_expression(
        "p",
        currency_col
    )

    query = f"""
        WITH material_base AS (

            SELECT DISTINCT ON (
                TRIM({q(material_col)}),
                TRIM({q(plant_col)})
            )

                TRIM({q(material_col)})
                    AS material_number,

                TRIM({q(plant_col)})
                    AS plant_code,

                {optional_expression('m', description_col)}
                    AS material_description,

                {optional_expression('m', plant_name_col)}
                    AS plant

            FROM material_overview m

            WHERE NULLIF(
                TRIM({q(material_col)}),
                ''
            ) IS NOT NULL

            AND NULLIF(
                TRIM({q(plant_col)}),
                ''
            ) IS NOT NULL

            ORDER BY
                TRIM({q(material_col)}),
                TRIM({q(plant_col)}),
                _scef_row_id

        )

        SELECT

            ROW_NUMBER() OVER (
                ORDER BY
                    m.material_number,
                    m.plant_code,
                    p._scef_row_id
            ) AS _scef_row_id,

            m.material_number AS "Material Number",

            m.material_description
                AS "Material Description",

            m.plant_code AS "Plant Code",

            m.plant AS "Plant",

            {valuation_expr} AS "Valuation Type",

            p.{q(item_price_col)} AS "Item Price",

            p.{q(stock_value_col)} AS "Stock Value",

            {currency_expr} AS "Currency"

        FROM material_base m

        INNER JOIN material_price_valuation p

            ON TRIM(p.{q(price_material_col)})
                = m.material_number

            AND TRIM(p.{q(price_plant_col)})
                = m.plant_code
    """

    staging_table = (
        "_staging_material_stock_valuation_"
        + uuid.uuid4().hex[:12]
    )

    try:

        with engine.begin() as conn:

            conn.execute(text(f"""
                CREATE TABLE
                {quote_identifier(staging_table)}
                AS
                {query}
            """))

            total = conn.execute(text(f"""
                SELECT COUNT(*)
                FROM {quote_identifier(staging_table)}
            """)).scalar()

        if not total:

            raise ValueError(
                "No matching material/plant records found. "
                "Existing valuation database preserved. "
                "Check material and plant identifiers."
            )

        with engine.begin() as conn:

            conn.execute(text("""
                SELECT pg_advisory_xact_lock(
                    hashtext('material_stock_valuation')
                )
            """))

            conn.execute(text("""
                DROP TABLE IF EXISTS
                material_stock_valuation
            """))

            conn.execute(text(f"""
                ALTER TABLE
                {quote_identifier(staging_table)}

                RENAME TO
                material_stock_valuation
            """))

            save_refresh_history(
                conn,
                "material_stock_valuation",
                total
            )

        return int(total)

    finally:

        with engine.begin() as conn:

            conn.execute(text(f"""
                DROP TABLE IF EXISTS
                {quote_identifier(staging_table)}
            """))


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
# 23. STREAMLIT NAVIGATION
# ==========================================================

active_tab = st.segmented_control(

    "Navigation Tabs",

    [
        "Material Overview",
        "MRP Review",
        "Material Price & Valuation"
    ],

    default="Material Overview"
)

if active_tab is None:
    active_tab = "Material Overview"

cfg = CONFIG[active_tab]

st.title(cfg["title"])

table_name = cfg["table"]

is_valuation = (
    cfg["mode"] == "valuation"
)


# ==========================================================
# 24. SIDEBAR
# ==========================================================

with st.sidebar:

    st.header("Refresh Data")

    auth_token = st.text_input(
        "Bearer Token",
        type="password",
        key="auth_token",
        help=(
            "Required only for SCEF extraction. "
            "Saved PostgreSQL records do not require it."
        )
    )

    if not is_valuation:

        apply_filter = st.checkbox(
            "Apply Default Filter",
            value=False,
            key=f"filter_{active_tab}"
        )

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
        "Database: Shared PostgreSQL"
    )

    st.caption(
        "Saved records are available to authorized "
        "applications using the same database."
    )


# ==========================================================
# 25. REFRESH DATABASE
# ==========================================================

if refresh_data:

    if not auth_token.strip():

        st.error(
            "Please provide a valid Bearer Token."
        )

    else:

        headers = build_headers(
            auth_token,
            ORIGIN_URL
        )

        try:

            if is_valuation:

                with st.spinner(
                    "Extracting Material Price & Valuation..."
                ):

                    price_df = fetch_price_export(
                        cfg["endpoint"],
                        headers,
                        COUNTRY
                    )

                    # Validate required price columns
                    # before replacing the source table.

                    find_column(
                        price_df.columns,
                        MATERIAL_COLUMNS
                    )

                    find_column(
                        price_df.columns,
                        PLANT_CODE_COLUMNS
                    )

                    find_column(
                        price_df.columns,
                        PRICE_COLUMNS
                    )

                    find_column(
                        price_df.columns,
                        STOCK_VALUE_COLUMNS
                    )

                    total_source = (
                        replace_table_from_dataframe(
                            price_df,
                            cfg["source_table"]
                        )
                    )

                    st.success(
                        f"{total_source:,} price records "
                        "saved to PostgreSQL."
                    )

                    total_merged = (
                        build_material_stock_valuation()
                    )

                    st.success(
                        f"{total_merged:,} material valuation "
                        "records created successfully."
                    )

            else:

                filters = []

                if apply_filter:

                    filters = [
                        cfg["default_filter"]
                    ]

                with st.spinner(
                    "Extracting SCEF records..."
                ):

                    total_saved = (
                        fetch_and_save_to_postgresql(
                            url=cfg["endpoint"],
                            headers=headers,
                            country=COUNTRY,
                            filters=filters,
                            page_size=int(batch_size),
                            page_limit=int(max_pages),
                            delay=delay_sec,
                            table_name=table_name
                        )
                    )

                st.success(
                    f"{total_saved:,} records saved."
                )

        except requests.exceptions.HTTPError as e:

            status_code = (
                e.response.status_code
                if e.response is not None
                else None
            )

            if status_code in (401, 403):

                st.error(
                    "Authentication failed. "
                    "Check your Bearer Token."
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
                "Previously saved tables remain available "
                "unless a source refresh completed before "
                "a subsequent merge failure."
            )


# ==========================================================
# 26. MANUAL REBUILD OF VALUATION DATABASE
# ==========================================================

if is_valuation:

    st.subheader("Material Valuation Database Builder")

    st.info(
        "The valuation database combines Material Overview "
        "with Material Price & Valuation using Material "
        "Number and Plant Code."
    )

    col_a, col_b = st.columns(2)

    with col_a:

        overview_count = count_database_records(
            "material_overview"
        )

        st.metric(
            "Material Overview Records",
            f"{overview_count:,}"
        )

    with col_b:

        price_count = count_database_records(
            "material_price_valuation"
        )

        st.metric(
            "Price & Valuation Records",
            f"{price_count:,}"
        )

    if st.button(
        "🔄 Rebuild Material Stock Valuation",
        use_container_width=True
    ):

        try:

            with st.spinner(
                "Matching material and valuation records..."
            ):

                total = build_material_stock_valuation()

            st.success(
                f"{total:,} valuation records created."
            )

        except Exception as e:

            st.error(
                f"Database build failed: {e}"
            )

    st.divider()


# ==========================================================
# 27. DATABASE RECORD COUNT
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
    # 28. SEARCH AND FILTER
    # ======================================================

    st.subheader("Search Database")

    col_search, col_filter = st.columns([3, 1])

    with col_search:

        search_term = st.text_input(
            "Search All Columns",
            placeholder=(
                "Material number, description, "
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

    # ======================================================
    # 29. FILTERED RECORD COUNT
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
    # 30. KPI METRICS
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
            len(columns) - (
                1
                if "_scef_row_id" in columns
                else 0
            )
        )

    st.divider()

    # ======================================================
    # 31. SQL PAGINATION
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
    # 32. CSV EXPORT
    # ======================================================

    st.divider()

    st.subheader("Export Database Records")

    st.caption(
        "CSV export processes database records in batches."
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

        except Exception as e:

            st.error(
                f"CSV export failed: {e}"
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
                "CSV exceeds the 20 MB download threshold."
            )

else:

    st.warning(
        "No saved database records found."
    )

    if is_valuation:

        st.info(
            "Refresh Material Overview, then extract "
            "Material Price & Valuation to build "
            "the combined database."
        )

    else:

        st.info(
            "Enter your Bearer Token and refresh "
            "the dataset."
        )
