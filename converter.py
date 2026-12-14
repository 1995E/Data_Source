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

API_BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

COUNTRY = "Angola"

# IMPORTANT:
# Confirm the full Request URL in Chrome DevTools.
#
# The screenshot shows a request named:
# material-price?materialNumber=1300018&country=Angola...
#
# The following endpoint is an assumption based on
# the existing API URL structure.

MATERIAL_PRICE_ENDPOINT = st.secrets.get(
    "MATERIAL_PRICE_ENDPOINT",
    f"{API_BASE_URL}/api/v1/material/material-price"
)

# Optional:
# Set this to the exact query parameter name seen
# in DevTools if additional parameters are required.

MATERIAL_PRICE_EXTRA_PARAMS = {}


CONFIG = {

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            f"{API_BASE_URL}"
            "/api/v1/material/availability-on-stock"
        ),

        "table": "material_overview",

        "button": "Refresh Materials + Prices",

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
            f"{API_BASE_URL}"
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
# 4. SESSION STATE
# ==========================================================

if "auth_token" not in st.session_state:
    st.session_state.auth_token = ""


# ==========================================================
# 5. DATABASE UTILITIES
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
# 9. COUNT DATABASE RECORDS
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

        df = pd.read_sql_query(
            query,
            conn,
            params=params
        )

    return df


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
# 12. API AUTHENTICATION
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
# 14. NORMALIZE API RECORDS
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
# 15. MATERIAL PRICE FIELD MAPPING
# ==========================================================

# These aliases accommodate common API naming patterns.
#
# Confirm against the actual JSON response from
# the material-price endpoint.
#
# Unknown field names are not silently invented.

PRICE_FIELD_ALIASES = {

    "material_number": [
        "materialNumber",
        "material_number",
        "material",
        "materialNo",
        "materialNum",
        "Material Number",
        "Material"
    ],

    "company_code": [
        "companyCode",
        "company_code",
        "Company Code"
    ],

    "plant": [
        "plant",
        "plantCode",
        "plant_code",
        "Plant"
    ],

    "valuation_type": [
        "valuationType",
        "valuation_type",
        "Valuation Type"
    ],

    "stock_quantity": [
        "stockQuantity",
        "stock_quantity",
        "Stock Quantity",
        "quantity"
    ],

    "material_price": [
        "price",
        "materialPrice",
        "material_price",
        "unitPrice",
        "unit_price",
        "standardPrice",
        "Prices [USD]",
        "Price",
        "Material Price"
    ],

    "price_currency": [
        "currency",
        "currencyCode",
        "priceCurrency",
        "price_currency",
        "Currency"
    ],

    "price_controller": [
        "priceController",
        "priceControl",
        "price_controller",
        "Price Controller"
    ],

    "stock_value": [
        "stockValue",
        "stock_value",
        "Stock Value",
        "stockValueUsd",
        "stockValueUSD",
        "Stock Value [USD]"
    ]
}


PRICE_OUTPUT_COLUMNS = [
    "Material Price",
    "Price Currency",
    "Price Controller",
    "Stock Value",
    "Stock Quantity",
    "Company Code",
    "Valuation Type"
]


# ==========================================================
# 16. FIELD EXTRACTION HELPERS
# ==========================================================

def normalize_field_name(value):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower()
    )


def get_field(record, aliases, default=None):

    if not isinstance(record, dict):
        return default

    normalized_record = {
        normalize_field_name(key): value
        for key, value in record.items()
    }

    for alias in aliases:

        key = normalize_field_name(alias)

        if key in normalized_record:

            value = normalized_record[key]

            if value is not None:
                return value

    return default


def parse_decimal(value):

    if value is None:
        return None

    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float, Decimal)):

        try:
            return Decimal(str(value))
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

    # Handle decimal formats:
    # 864,17
    # 864.17
    # 1.728,33
    # 1,728.33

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
        return Decimal(value)

    except InvalidOperation:
        return None


def is_nonzero(value):

    number = parse_decimal(value)

    return (
        number is not None
        and number != 0
    )


def to_text(value):

    if value is None:
        return None

    if isinstance(value, (dict, list)):
        return json.dumps(value)

    return str(value)


def normalize_material_number(value):

    if value is None:
        return None

    value = str(value).strip()

    if not value:
        return None

    # Preserve leading zeros where applicable.

    return value


# ==========================================================
# 17. MATERIAL PRICE API RESPONSE PARSER
# ==========================================================

def extract_price_items(data):

    if isinstance(data, list):
        return data

    if isinstance(data, dict):

        for key in [
            "items",
            "data",
            "results",
            "records",
            "materialPrices",
            "prices",
            "valuations"
        ]:

            value = data.get(key)

            if isinstance(value, list):
                return value

            if isinstance(value, dict):

                try:
                    return extract_price_items(value)

                except ValueError:
                    pass

        # Accept a single price record.

        known_fields = []

        for aliases in PRICE_FIELD_ALIASES.values():
            known_fields.extend(aliases)

        normalized_keys = {
            normalize_field_name(key)
            for key in data.keys()
        }

        if any(
            normalize_field_name(alias) in normalized_keys
            for alias in known_fields
        ):
            return [data]

    raise ValueError(
        "Material Price API response structure "
        "is not recognized. Inspect the actual "
        "JSON response and update field mapping."
    )


# ==========================================================
# 18. MATERIAL PRICE API REQUEST
# ==========================================================

def fetch_material_price(
    session,
    headers,
    material_number,
    country,
    timeout=60
):

    params = {
        "materialNumber": material_number,
        "country": country
    }

    params.update(
        MATERIAL_PRICE_EXTRA_PARAMS
    )

    response = session.get(
        MATERIAL_PRICE_ENDPOINT,
        headers=headers,
        params=params,
        timeout=timeout
    )

    response.raise_for_status()

    return extract_price_items(
        response.json()
    )


# ==========================================================
# 19. SELECT MATERIAL PRICE RECORD
# ==========================================================

def select_material_price_record(
    price_items,
    material_number,
    plant=None
):

    candidates = []

    for record in price_items:

        if not isinstance(record, dict):
            continue

        quantity = get_field(
            record,
            PRICE_FIELD_ALIASES["stock_quantity"]
        )

        stock_value = get_field(
            record,
            PRICE_FIELD_ALIASES["stock_value"]
        )

        # Only consider records with nonzero
        # stock quantity OR nonzero stock value.

        if not (
            is_nonzero(quantity)
            or is_nonzero(stock_value)
        ):
            continue

        record_plant = get_field(
            record,
            PRICE_FIELD_ALIASES["plant"]
        )

        record_material = get_field(
            record,
            PRICE_FIELD_ALIASES["material_number"]
        )

        if record_material is not None:

            if (
                normalize_material_number(record_material)
                != normalize_material_number(material_number)
            ):
                continue

        candidates.append(record)

    if not candidates:
        return None

    # Prefer an exact plant match.
    # Never assign a price from another explicitly
    # identified plant.

    if plant is not None:

        plant_text = str(plant).strip().lower()

        exact_matches = [
            record
            for record in candidates
            if str(
                get_field(
                    record,
                    PRICE_FIELD_ALIASES["plant"],
                    ""
                )
            ).strip().lower() == plant_text
        ]

        if exact_matches:
            candidates = exact_matches

        else:

            # Records without a plant identifier
            # cannot prove an exact plant match.
            #
            # Do not silently assign a price
            # belonging to a different plant.

            identified_plants = [
                get_field(
                    record,
                    PRICE_FIELD_ALIASES["plant"]
                )
                for record in candidates
            ]

            if any(
                value is not None
                for value in identified_plants
            ):
                return None

    # Prefer the record with the largest
    # absolute stock value.
    #
    # This is a selection policy, not an
    # aggregation of different valuation types.

    def ranking(record):

        stock_value = parse_decimal(
            get_field(
                record,
                PRICE_FIELD_ALIASES["stock_value"]
            )
        )

        quantity = parse_decimal(
            get_field(
                record,
                PRICE_FIELD_ALIASES["stock_quantity"]
            )
        )

        price = get_field(
            record,
            PRICE_FIELD_ALIASES["material_price"]
        )

        return (
            1 if price is not None else 0,
            abs(stock_value or Decimal("0")),
            abs(quantity or Decimal("0"))
        )

    return max(
        candidates,
        key=ranking
    )


# ==========================================================
# 20. FORMAT MATERIAL PRICE RECORD
# ==========================================================

def format_material_price_record(record):

    if record is None:

        return {
            col: None
            for col in PRICE_OUTPUT_COLUMNS
        }

    mapping = {

        "Material Price": "material_price",

        "Price Currency": "price_currency",

        "Price Controller": "price_controller",

        "Stock Value": "stock_value",

        "Stock Quantity": "stock_quantity",

        "Company Code": "company_code",

        "Valuation Type": "valuation_type"
    }

    result = {}

    for output_column, alias_key in mapping.items():

        value = get_field(
            record,
            PRICE_FIELD_ALIASES[alias_key]
        )

        result[output_column] = to_text(value)

    return result


# ==========================================================
# 21. IDENTIFY MATERIAL AND PLANT COLUMNS
# ==========================================================

def identify_column(df, aliases):

    normalized_columns = {
        normalize_field_name(col): col
        for col in df.columns
    }

    for alias in aliases:

        normalized_alias = normalize_field_name(alias)

        if normalized_alias in normalized_columns:

            return normalized_columns[
                normalized_alias
            ]

    return None


# ==========================================================
# 22. ENRICH MATERIAL OVERVIEW WITH PRICES
# ==========================================================

def enrich_material_batch_with_prices(
    batch_df,
    session,
    headers,
    country,
    price_cache,
    delay=0.0
):

    if batch_df.empty:
        return batch_df

    material_col = identify_column(
        batch_df,
        PRICE_FIELD_ALIASES["material_number"]
    )

    plant_col = identify_column(
        batch_df,
        PRICE_FIELD_ALIASES["plant"]
    )

    if material_col is None:

        raise ValueError(
            "Material number column not found in "
            "Material Overview API response. "
            "Update PRICE_FIELD_ALIASES."
        )

    # Avoid overwriting source columns with
    # identically named enrichment columns.

    for col in PRICE_OUTPUT_COLUMNS:

        if col in batch_df.columns:

            batch_df = batch_df.rename(
                columns={
                    col: f"Source {col}"
                }
            )

    # Fetch each material only once.
    #
    # The API response may contain several
    # valuation records for one material.

    unique_materials = (
        batch_df[material_col]
        .dropna()
        .astype(str)
        .unique()
    )

    for material_number in unique_materials:

        material_number = (
            normalize_material_number(
                material_number
            )
        )

        if not material_number:
            continue

        if material_number in price_cache:
            continue

        price_items = fetch_material_price(
            session=session,
            headers=headers,
            material_number=material_number,
            country=country
        )

        price_cache[material_number] = price_items

        if delay > 0:
            time.sleep(delay)

    enriched_records = []

    for _, row in batch_df.iterrows():

        material_number = (
            normalize_material_number(
                row[material_col]
            )
        )

        plant = (
            row[plant_col]
            if plant_col is not None
            else None
        )

        price_items = price_cache.get(
            material_number,
            []
        )

        selected_record = (
            select_material_price_record(
                price_items=price_items,
                material_number=material_number,
                plant=plant
            )
        )

        price_data = format_material_price_record(
            selected_record
        )

        enriched_records.append(
            price_data
        )

    price_df = pd.DataFrame(
        enriched_records,
        index=batch_df.index
    )

    return pd.concat(
        [batch_df, price_df],
        axis=1
    )


# ==========================================================
# 23. API EXTRACTION TO POSTGRESQL
# ==========================================================

def fetch_and_save_to_postgresql(
    url,
    headers,
    country,
    filters,
    page_size,
    page_limit,
    delay,
    table_name,
    include_material_prices=False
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

    price_cache = {}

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

                batch_df = normalize_api_batch(
                    items
                )

                # --------------------------------------
                # MATERIAL PRICE ENRICHMENT
                # --------------------------------------

                if (
                    table_name == "material_overview"
                    and include_material_prices
                ):

                    status.text(
                        f"Page {pages + 1:,}: "
                        "retrieving material prices..."
                    )

                    batch_df = (
                        enrich_material_batch_with_prices(
                            batch_df=batch_df,
                            session=session,
                            headers=headers,
                            country=country,
                            price_cache=price_cache,
                            delay=delay
                        )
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
                            "Reserved column name conflict: "
                            "_scef_row_id"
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
                # SUPPORT NEW COLUMNS
                # --------------------------------------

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

                    all_columns.extend(
                        new_columns
                    )

                # --------------------------------------
                # SAVE BATCH
                # --------------------------------------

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
                    f"Saved {total_records:,} records | "
                    f"Price API cache: "
                    f"{len(price_cache):,} materials"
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
                f"Extraction stopped after "
                f"{pages:,} pages. "
                "Existing database preserved. "
                "Set Max Pages to 0."
            )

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
                        :extraction_complete
                    )
                """),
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
            f"Completed! {total_records:,} records "
            "saved successfully."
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
# 24. CSV EXPORT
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
# 25. STREAMLIT NAVIGATION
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

st.title(
    cfg["title"]
)


# ==========================================================
# 26. INTERNAL API PARAMETERS
# ==========================================================

api_url = cfg["endpoint"]

origin_url = ORIGIN_URL

country = COUNTRY

table_name = cfg["table"]


# ==========================================================
# 27. SIDEBAR
# ==========================================================

with st.sidebar:

    st.header(
        "Refresh Data"
    )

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

    # ----------------------------------------------
    # MATERIAL PRICE OPTION
    # ----------------------------------------------

    include_material_prices = False

    if active_tab == "Material Overview":

        st.divider()

        st.subheader(
            "Material Price Extraction"
        )

        include_material_prices = st.checkbox(
            "Include Material Prices",
            value=True,
            key="include_material_prices",
            help=(
                "Retrieve pricing information from "
                "the SCEF Material Price API."
            )
        )

        st.caption(
            "Only pricing records with nonzero "
            "stock quantity or stock value "
            "are selected."
        )

        st.caption(
            "Price extraction requires an additional "
            "API request per unique material."
        )

    st.divider()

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
        "Material Overview and MRP Review "
        "are accessible by other authorized "
        "Streamlit applications."
    )

    st.caption(
        "Saved records are available without "
        "a SCEF Bearer Token."
    )


# ==========================================================
# 28. REFRESH DATABASE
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

                total_saved = (
                    fetch_and_save_to_postgresql(
                        url=api_url,
                        headers=headers,
                        country=country,
                        filters=filters,
                        page_size=int(batch_size),
                        page_limit=int(max_pages),
                        delay=delay_sec,
                        table_name=table_name,
                        include_material_prices=(
                            include_material_prices
                        )
                    )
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
                    "Authentication or authorization failed. "
                    "Please check your Bearer Token."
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
    # 33. MATERIAL PRICE KPI
    # ======================================================

    if active_tab == "Material Overview":

        if "Material Price" in columns:

            st.divider()

            st.subheader(
                "Material Price Information"
            )

            query = text("""
                SELECT
                    COUNT(*) FILTER (
                        WHERE "Material Price" IS NOT NULL
                    ) AS priced_records,
                    COUNT(*) FILTER (
                        WHERE "Material Price" IS NULL
                    ) AS unpriced_records
                FROM material_overview
            """)

            with engine.connect() as conn:

                result = conn.execute(
                    query
                ).fetchone()

            priced_records = int(
                result[0] or 0
            )

            unpriced_records = int(
                result[1] or 0
            )

            col_price1, col_price2 = st.columns(2)

            with col_price1:

                st.metric(
                    "Records With Material Price",
                    f"{priced_records:,}"
                )

            with col_price2:

                st.metric(
                    "Records Without Material Price",
                    f"{unpriced_records:,}"
                )

    st.divider()

    # ======================================================
    # 34. SQL PAGINATION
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
    # 35. CSV EXPORT
    # ======================================================

    st.divider()

    st.subheader(
        "Export Database Records"
    )

    st.caption(
        "CSV export processes the database in batches "
        "without loading all records into a DataFrame."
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
        "and refresh the dataset. "
        "After extraction, saved records will be "
        "available to authorized applications."
    )
