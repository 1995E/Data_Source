import os
import re
import csv
import json
import time
import tempfile
import uuid
import math
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import pandas as pd
import requests
import streamlit as st

from sqlalchemy import (
    create_engine,
    text,
    inspect
)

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

API_BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

COUNTRY = "Angola"

# Confirm the complete request URL in Chrome DevTools.
# Override through Streamlit Secrets if necessary.
#
# MATERIAL_PRICE_ENDPOINT = "https://.../material-price"

MATERIAL_PRICE_ENDPOINT = st.secrets.get(
    "MATERIAL_PRICE_ENDPOINT",
    API_BASE_URL + "/api/v1/material/material-price"
)

CONFIG = {

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/material/availability-on-stock"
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
            API_BASE_URL
            + "/api/v1/mrp/list"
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

    return '"' + identifier.replace('"', '""') + '"'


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


def find_column(columns, candidates):

    normalized = {
        re.sub(r"[^a-z0-9]", "", c.lower()): c
        for c in columns
    }

    for candidate in candidates:

        key = re.sub(
            r"[^a-z0-9]",
            "",
            candidate.lower()
        )

        if key in normalized:
            return normalized[key]

    return None


def normalize_identifier(value):

    if value is None:
        return None

    value = str(value).strip()

    if not value or value.lower() in ("none", "nan"):
        return None

    return value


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

        # Separate price cache.
        #
        # This prevents losing previously collected prices
        # when Material Overview is refreshed.

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS material_price_cache (
                material_number TEXT NOT NULL,
                plant TEXT NOT NULL DEFAULT '',
                valuation_type TEXT NOT NULL DEFAULT '',
                price NUMERIC(20, 6),
                updated_at TIMESTAMPTZ,
                PRIMARY KEY (
                    material_number,
                    plant,
                    valuation_type
                )
            )
        """))

initialize_database()

# ==========================================================
# 7. ENSURE PRICE COLUMN
# ==========================================================

def ensure_price_column():

    if not table_exists("material_overview"):
        return

    columns = get_table_columns("material_overview")

    if "Price" not in columns:

        with engine.begin() as conn:

            conn.execute(text("""
                ALTER TABLE material_overview
                ADD COLUMN IF NOT EXISTS "Price"
                NUMERIC(20, 6)
            """))


ensure_price_column()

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


def save_refresh_history(
    table_name,
    total_records,
    pages_fetched
):

    with engine.begin() as conn:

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

        search_conditions = []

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
                "ILIKE :search ESCAPE '\\'"
            )

        if search_conditions:

            conditions.append(
                "(" + " OR ".join(search_conditions) + ")"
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

        df = pd.read_sql_query(
            query,
            conn,
            params=params
        )

    return df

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
        "Accept": "application/json, text/plain, */*",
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

                    nested = value.get(nested_key)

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

    for col in df.columns:

        df[col] = df[col].map(
            lambda value: json.dumps(value)
            if isinstance(value, (dict, list))
            else value
        )

    for col in df.columns:

        df[col] = df[col].map(
            lambda value: (
                None
                if value is None
                else str(value)
            )
        )

    return df

# ==========================================================
# 16. MATERIAL PRICE UTILITIES
# ==========================================================

MATERIAL_COLUMN_CANDIDATES = [
    "Material Number",
    "Material number",
    "Material Nº",
    "Material No",
    "Material",
    "materialNumber",
    "material_number",
    "materialNo",
    "material"
]

PLANT_COLUMN_CANDIDATES = [
    "Plant",
    "plant",
    "Plant Code",
    "plantCode",
    "plant_code"
]

VALUATION_COLUMN_CANDIDATES = [
    "Valuation Type",
    "valuationType",
    "valuation_type",
    "Valuation"
]


def parse_price(value):

    """
    Converts price values to Decimal.

    Examples:
        864,17 -> 864.17
        864.17 -> 864.17
        1.234,56 -> 1234.56
        1,234.56 -> 1234.56
    """

    if value is None:
        return None

    if isinstance(value, (dict, list)):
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


def normalized_key(key):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(key).lower()
    )


def get_value_by_alias(record, aliases):

    if not isinstance(record, dict):
        return None

    normalized_record = {
        normalized_key(k): v
        for k, v in record.items()
    }

    for alias in aliases:

        key = normalized_key(alias)

        if key in normalized_record:

            value = normalized_record[key]

            if value is not None:
                return value

    return None


def extract_price_records(data):

    """
    Flexible parser for common API response formats.

    The exact SCEF response must be verified
    using Chrome Developer Tools.

    Does not invent prices if the expected
    field is missing.
    """

    if isinstance(data, list):

        records = data

    elif isinstance(data, dict):

        records = None

        for key in [
            "items",
            "data",
            "results",
            "records",
            "materialPrices",
            "prices"
        ]:

            value = data.get(key)

            if isinstance(value, list):

                records = value
                break

            if isinstance(value, dict):

                records = extract_price_records(value)
                break

        if records is None:

            records = [data]

    else:

        return []

    output = []

    for record in records:

        if not isinstance(record, dict):
            continue

        price_value = get_value_by_alias(
            record,
            [
                "price",
                "prices",
                "unitPrice",
                "unit_price",
                "materialPrice",
                "material_price",
                "priceUSD",
                "priceUsd",
                "Prices [USD]"
            ]
        )

        price = parse_price(price_value)

        if price is None:
            continue

        plant = get_value_by_alias(
            record,
            PLANT_COLUMN_CANDIDATES
        )

        valuation = get_value_by_alias(
            record,
            VALUATION_COLUMN_CANDIDATES
        )

        output.append({
            "plant": normalize_identifier(plant) or "",
            "valuation_type": (
                normalize_identifier(valuation) or ""
            ),
            "price": price
        })

    return output

# ==========================================================
# 17. MATERIAL PRICE API REQUEST
# ==========================================================

def fetch_material_price(
    session,
    headers,
    material_number,
    timeout=60
):

    params = {
        "materialNumber": material_number,
        "country": COUNTRY
    }

    response = session.get(
        MATERIAL_PRICE_ENDPOINT,
        headers=headers,
        params=params,
        timeout=timeout
    )

    response.raise_for_status()

    data = response.json()

    return extract_price_records(data)

# ==========================================================
# 18. MATERIAL OVERVIEW IDENTIFIERS
# ==========================================================

def get_material_columns():

    columns = get_table_columns(
        "material_overview"
    )

    material_col = find_column(
        columns,
        MATERIAL_COLUMN_CANDIDATES
    )

    plant_col = find_column(
        columns,
        PLANT_COLUMN_CANDIDATES
    )

    valuation_col = find_column(
        columns,
        VALUATION_COLUMN_CANDIDATES
    )

    return (
        material_col,
        plant_col,
        valuation_col
    )


def get_unique_material_numbers():

    if not table_exists("material_overview"):
        return []

    material_col, _, _ = get_material_columns()

    if not material_col:

        raise ValueError(
            "Material Number column was not found "
            "in Material Overview."
        )

    quoted_col = quote_identifier(material_col)

    query = text(f"""
        SELECT DISTINCT
            CAST({quoted_col} AS TEXT)
        FROM material_overview
        WHERE {quoted_col} IS NOT NULL
          AND TRIM(CAST({quoted_col} AS TEXT)) <> ''
        ORDER BY 1
    """)

    with engine.connect() as conn:

        rows = conn.execute(query).fetchall()

    return [
        str(row[0]).strip()
        for row in rows
    ]

# ==========================================================
# 19. SAVE MATERIAL PRICES TO CACHE
# ==========================================================

def save_material_prices(
    material_number,
    price_records
):

    if not price_records:
        return 0

    saved = 0

    query = text("""
        INSERT INTO material_price_cache (
            material_number,
            plant,
            valuation_type,
            price,
            updated_at
        )
        VALUES (
            :material_number,
            :plant,
            :valuation_type,
            :price,
            :updated_at
        )
        ON CONFLICT (
            material_number,
            plant,
            valuation_type
        )
        DO UPDATE SET
            price = EXCLUDED.price,
            updated_at = EXCLUDED.updated_at
    """)

    with engine.begin() as conn:

        for record in price_records:

            conn.execute(
                query,
                {
                    "material_number": material_number,
                    "plant": record["plant"],
                    "valuation_type": (
                        record["valuation_type"]
                    ),
                    "price": record["price"],
                    "updated_at": datetime.now(
                        timezone.utc
                    )
                }
            )

            saved += 1

    return saved

# ==========================================================
# 20. UPDATE MATERIAL OVERVIEW PRICE COLUMN
# ==========================================================

def update_material_overview_prices():

    if not table_exists("material_overview"):
        return 0

    ensure_price_column()

    material_col, plant_col, valuation_col = (
        get_material_columns()
    )

    if not material_col:

        raise ValueError(
            "Material Number column not found."
        )

    material_expr = (
        f"TRIM(CAST(m."
        f"{quote_identifier(material_col)} AS TEXT))"
    )

    if plant_col:

        plant_expr = (
            f"COALESCE(TRIM(CAST(m."
            f"{quote_identifier(plant_col)} "
            "AS TEXT)), '')"
        )

    else:

        plant_expr = "''"

    if valuation_col:

        valuation_expr = (
            f"COALESCE(TRIM(CAST(m."
            f"{quote_identifier(valuation_col)} "
            "AS TEXT)), '')"
        )

    else:

        valuation_expr = "''"

    # Match material + plant + valuation type.
    #
    # Less-specific cached prices are only used
    # when the matching value is unambiguous.
    #
    # No arbitrary price is assigned when a
    # material has several different prices.

    query = text(f"""
        WITH candidate_prices AS (

            SELECT
                m._scef_row_id,
                p.price,

                CASE

                    WHEN
                        p.plant = {plant_expr}
                        AND p.valuation_type = {valuation_expr}
                    THEN 3

                    WHEN
                        p.plant = {plant_expr}
                        AND p.valuation_type = ''
                    THEN 2

                    WHEN
                        p.plant = ''
                        AND p.valuation_type = ''
                    THEN 1

                    ELSE 0

                END AS match_rank

            FROM material_overview m

            JOIN material_price_cache p

              ON p.material_number = {material_expr}

            WHERE p.price IS NOT NULL

        ),

        best_rank AS (

            SELECT
                _scef_row_id,
                MAX(match_rank) AS rank

            FROM candidate_prices

            WHERE match_rank > 0

            GROUP BY _scef_row_id

        ),

        unambiguous_prices AS (

            SELECT
                c._scef_row_id,
                MIN(c.price) AS price

            FROM candidate_prices c

            JOIN best_rank b

              ON c._scef_row_id = b._scef_row_id

             AND c.match_rank = b.rank

            GROUP BY c._scef_row_id

            HAVING COUNT(DISTINCT c.price) = 1

        )

        UPDATE material_overview m

        SET "Price" = u.price

        FROM unambiguous_prices u

        WHERE m._scef_row_id = u._scef_row_id

          AND m."Price" IS DISTINCT FROM u.price
    """)

    with engine.begin() as conn:

        result = conn.execute(query)

        return result.rowcount

# ==========================================================
# 21. COLLECT ALL MATERIAL PRICES
# ==========================================================

def refresh_material_prices(
    headers,
    delay=0.2,
    limit=0
):

    materials = get_unique_material_numbers()

    if limit > 0:
        materials = materials[:limit]

    total_materials = len(materials)

    if total_materials == 0:

        raise ValueError(
            "No Material Numbers found."
        )

    progress = st.progress(0)

    status = st.empty()

    success_count = 0
    no_price_count = 0
    error_count = 0
    saved_prices = 0

    errors = []

    with requests.Session() as session:

        for index, material in enumerate(
            materials,
            start=1
        ):

            try:

                price_records = fetch_material_price(
                    session=session,
                    headers=headers,
                    material_number=material
                )

                if price_records:

                    saved = save_material_prices(
                        material,
                        price_records
                    )

                    saved_prices += saved
                    success_count += 1

                else:

                    no_price_count += 1

            except requests.exceptions.HTTPError as e:

                error_count += 1

                status_code = (
                    e.response.status_code
                    if e.response is not None
                    else None
                )

                errors.append({
                    "Material Number": material,
                    "Error": str(e)
                })

                if status_code in (401, 403):

                    st.error(
                        "Authentication failed or access denied. "
                        "Check the Bearer Token and API permissions."
                    )

                    break

                if status_code == 429:

                    st.warning(
                        "API rate limit reached. "
                        "Stopping extraction to avoid "
                        "additional requests."
                    )

                    break

            except Exception as e:

                error_count += 1

                errors.append({
                    "Material Number": material,
                    "Error": str(e)
                })

            progress.progress(
                index / total_materials
            )

            status.text(
                f"Processed {index:,}/{total_materials:,} "
                f"materials | "
                f"Prices saved: {saved_prices:,} | "
                f"Errors: {error_count:,}"
            )

            if delay > 0:
                time.sleep(delay)

    updated_rows = update_material_overview_prices()

    return {
        "materials": total_materials,
        "successful": success_count,
        "without_price": no_price_count,
        "errors": error_count,
        "prices_saved": saved_prices,
        "rows_updated": updated_rows,
        "error_details": errors
    }

# ==========================================================
# 22. NORMAL DATA EXTRACTION TO POSTGRESQL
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
                            "API returned records "
                            "without columns."
                        )

                    if "_scef_row_id" in all_columns:

                        raise ValueError(
                            "Reserved column conflict."
                        )

                    # Price is managed separately.
                    if (
                        table_name == "material_overview"
                        and "Price" in all_columns
                    ):

                        batch_df = batch_df.drop(
                            columns=["Price"]
                        )

                        all_columns.remove("Price")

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
                    and not (
                        table_name == "material_overview"
                        and col == "Price"
                    )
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
                "API returned zero records. "
                "Existing database preserved."
            )

        if not extraction_complete:

            raise ValueError(
                "Extraction stopped before completion. "
                "Set Max Pages to 0."
            )

        # Add Price to staging table before replacement.

        if table_name == "material_overview":

            with engine.begin() as conn:

                conn.execute(text(f"""
                    ALTER TABLE
                    {quote_identifier(staging_table)}
                    ADD COLUMN "Price"
                    NUMERIC(20, 6)
                """))

        # Atomic replacement.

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

        # Restore cached prices after Material Overview refresh.

        if table_name == "material_overview":

            update_material_overview_prices()

        progress.progress(1.0)

        status.success(
            f"Completed! {total_records:,} records saved."
        )

        return total_records

    except Exception:

        if staging_created:

            with engine.begin() as conn:

                conn.execute(text(f"""
                    DROP TABLE IF EXISTS
                    {quote_identifier(staging_table)}
                """))

        raise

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
# 24. STREAMLIT NAVIGATION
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
# 25. INTERNAL API PARAMETERS
# ==========================================================

api_url = cfg["endpoint"]
origin_url = ORIGIN_URL
country = COUNTRY
table_name = cfg["table"]

# ==========================================================
# 26. SIDEBAR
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

    # ------------------------------------------------------
    # MATERIAL PRICE CONTROLS
    # ------------------------------------------------------

    refresh_prices = False

    if active_tab == "Material Overview":

        st.divider()

        st.subheader("Material Prices")

        st.caption(
            "Retrieve unit prices from the SCEF "
            "Material Price API and save them "
            "to PostgreSQL."
        )

        price_delay = st.slider(
            "Price API Delay (sec)",
            min_value=0.0,
            max_value=3.0,
            value=0.3,
            step=0.1
        )

        price_limit = st.number_input(
            "Maximum Materials (0 = All)",
            min_value=0,
            max_value=1000000,
            value=0,
            step=100
        )

        refresh_prices = st.button(
            "💲 Refresh Material Prices",
            type="primary",
            use_container_width=True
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
        "Saved records are accessible by "
        "authorized Streamlit applications."
    )

    st.caption(
        "Material prices are stored persistently "
        "in PostgreSQL."
    )

# ==========================================================
# 27. REFRESH NORMAL DATABASE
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
                    "Authentication or authorization failed."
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
# 28. REFRESH MATERIAL PRICES
# ==========================================================

if (
    active_tab == "Material Overview"
    and refresh_prices
):

    if not auth_token.strip():

        st.error(
            "Please provide a valid Bearer Token."
        )

    elif not table_exists("material_overview"):

        st.error(
            "Material Overview database does not exist. "
            "Refresh Materials first."
        )

    else:

        headers = build_headers(
            token=auth_token,
            origin=origin_url
        )

        try:

            with st.spinner(
                "Collecting material prices..."
            ):

                result = refresh_material_prices(
                    headers=headers,
                    delay=price_delay,
                    limit=int(price_limit)
                )

            st.success(
                "Material price extraction finished."
            )

            col1, col2, col3, col4 = st.columns(4)

            with col1:

                st.metric(
                    "Materials with Prices",
                    f"{result['successful']:,}"
                )

            with col2:

                st.metric(
                    "Price Records Saved",
                    f"{result['prices_saved']:,}"
                )

            with col3:

                st.metric(
                    "Overview Rows Updated",
                    f"{result['rows_updated']:,}"
                )

            with col4:

                st.metric(
                    "API Errors",
                    f"{result['errors']:,}"
                )

            if result["without_price"] > 0:

                st.warning(
                    f"{result['without_price']:,} materials "
                    "returned no recognizable price."
                )

            if result["error_details"]:

                with st.expander(
                    "View Material Price Errors"
                ):

                    error_df = pd.DataFrame(
                        result["error_details"]
                    )

                    st.dataframe(
                        error_df,
                        use_container_width=True
                    )

                    st.download_button(
                        "Download Price Errors",
                        data=error_df.to_csv(
                            index=False
                        ).encode("utf-8-sig"),
                        file_name="material_price_errors.csv",
                        mime="text/csv"
                    )

        except Exception as e:

            st.error(
                f"Material price extraction failed: {e}"
            )

# ==========================================================
# 29. DATABASE RECORD COUNT
# ==========================================================

if table_exists(table_name):

    total_records = count_database_records(
        table_name
    )

    st.success(
        f"{total_records:,} records available "
        "in the shared PostgreSQL database."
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
    # 30. SEARCH AND FILTER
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
    # 31. FILTERED RECORD COUNT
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
    # 32. KPI METRICS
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

    # ======================================================
    # 33. MATERIAL PRICE KPIs
    # ======================================================

    if active_tab == "Material Overview":

        if "Price" in columns:

            query = text("""
                SELECT
                    COUNT("Price") AS priced_rows,
                    COUNT(*) AS total_rows,
                    AVG("Price") AS average_price
                FROM material_overview
            """)

            with engine.connect() as conn:

                price_stats = conn.execute(
                    query
                ).fetchone()

            priced_rows = int(
                price_stats[0] or 0
            )

            total_rows = int(
                price_stats[1] or 0
            )

            average_price = float(
                price_stats[2] or 0
            )

            coverage = (
                priced_rows / total_rows * 100
                if total_rows > 0
                else 0
            )

            st.subheader("Material Price Overview")

            p1, p2, p3 = st.columns(3)

            with p1:

                st.metric(
                    "Materials with Price",
                    f"{priced_rows:,}"
                )

            with p2:

                st.metric(
                    "Price Coverage",
                    f"{coverage:.1f}%"
                )

            with p3:

                st.metric(
                    "Average Unit Price (USD)",
                    f"${average_price:,.2f}"
                )

            st.caption(
                "Price coverage is calculated by "
                "Material Overview rows."
            )

    st.divider()

    # ======================================================
    # 34. SQL PAGINATION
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

    # Display Price as a numeric column.

    if (
        active_tab == "Material Overview"
        and "Price" in page_df.columns
    ):

        page_df["Price"] = pd.to_numeric(
            page_df["Price"],
            errors="coerce"
        )

    st.caption(
        f"Page {page_number:,} of {total_pages:,} | "
        f"{filtered_count:,} matching records"
    )

    if (
        active_tab == "Material Overview"
        and "Price" in page_df.columns
    ):

        st.dataframe(
            page_df,
            use_container_width=True,
            height=650,
            hide_index=True,
            column_config={
                "Price": st.column_config.NumberColumn(
                    "Price [USD]",
                    help="Material unit price from SCEF",
                    format="%.2f"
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
    # 35. CSV EXPORT
    # ======================================================

    st.divider()

    st.subheader("Export Database Records")

    st.caption(
        "CSV export processes database records "
        "in batches without loading the entire "
        "database into memory."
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
                "CSV exceeds the 20 MB download threshold. "
                "Use a dedicated authenticated download "
                "service for large exports."
            )

else:

    st.warning(
        "No saved database records found."
    )

    st.info(
        "Enter your Bearer Token in the sidebar "
        "and refresh the dataset."
    )
