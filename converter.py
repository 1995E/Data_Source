import os
import re
import csv
import json
import time
import tempfile
import uuid
import math
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone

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

API_BASE = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

COUNTRY = "Angola"


CONFIG = {

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            f"{API_BASE}"
            "/api/v1/material/availability-on-stock"
        ),

        "export_endpoint": (
            f"{API_BASE}"
            "/api/v1/material/availability-on-stock/export"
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
            f"{API_BASE}/api/v1/mrp/list"
        ),

        "export_endpoint": None,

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

    columns = inspector.get_columns(table_name)

    return [
        col["name"]
        for col in columns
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

        result = conn.execute(
            query,
            {"table_name": table_name}
        ).fetchone()

    return result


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
                    "records",
                    "content"
                ]:

                    nested = value.get(nested_key)

                    if isinstance(nested, list):
                        return nested

    raise ValueError(
        "Unexpected API response format."
    )


# ==========================================================
# 14. MATERIAL PRICE CONFIGURATION
# ==========================================================

# These aliases must be checked against the actual
# SCEF API response.
#
# The screenshot shows the export URL, but not the
# JSON field names or the export file structure.

MATERIAL_PRICE_COLUMN = "Material Price"


PRICE_ALIASES = [
    "materialPrice",
    "material_price",
    "Material Price",
    "unitPrice",
    "unit_price",
    "Unit Price",
    "stockUnitPrice",
    "stock_unit_price",
    "standardPrice",
    "standard_price",
    "movingAveragePrice",
    "moving_average_price",
    "price",
    "Price"
]


STOCK_QUANTITY_ALIASES = [
    "stockQuantity",
    "stock_quantity",
    "Stock Quantity",
    "quantityInStock",
    "quantity_in_stock",
    "availableStock",
    "available_stock",
    "availableQuantity",
    "available_quantity",
    "unrestrictedStock",
    "unrestricted_stock",
    "totalStock",
    "total_stock",
    "quantity",
    "Quantity"
]


STOCK_VALUE_ALIASES = [
    "stockValue",
    "stock_value",
    "Stock Value",
    "totalStockValue",
    "total_stock_value",
    "inventoryValue",
    "inventory_value",
    "totalValue",
    "total_value",
    "value",
    "Value"
]


MATERIAL_ID_ALIASES = [
    "materialNumber",
    "material_number",
    "materialCode",
    "material_code",
    "material",
    "Material",
    "Material Number",
    "materialId",
    "material_id"
]


PLANT_ALIASES = [
    "plant",
    "Plant",
    "plantCode",
    "plant_code",
    "Plant Code",
    "site",
    "Site"
]


STOCK_RECORD_ALIASES = [
    "stocks",
    "stockDetails",
    "stock_details",
    "stockRecords",
    "stock_records",
    "stockByPlant",
    "stock_by_plant",
    "plantStocks",
    "plant_stocks",
    "availability",
    "availabilities",
    "inventory",
    "inventories"
]


# ==========================================================
# 15. MATERIAL PRICE UTILITY FUNCTIONS
# ==========================================================

def normalize_field_name(value):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower()
    )


def is_missing(value):

    if value is None:
        return True

    if isinstance(value, str):
        return value.strip().lower() in {
            "",
            "none",
            "null",
            "nan",
            "n/a"
        }

    try:
        result = pd.isna(value)

        if isinstance(result, bool):
            return result

    except (TypeError, ValueError):
        pass

    return False


def get_field(record, aliases):

    if not isinstance(record, dict):
        return None

    lookup = {
        normalize_field_name(key): value
        for key, value in record.items()
    }

    for alias in aliases:

        key = normalize_field_name(alias)

        if key in lookup:

            value = lookup[key]

            if not is_missing(value):
                return value

    return None


def to_decimal(value):

    if is_missing(value):
        return None

    if isinstance(value, bool):
        return None

    if isinstance(value, (dict, list)):
        return None

    try:

        if isinstance(value, (int, float, Decimal)):

            number = Decimal(str(value))

        else:

            cleaned = str(value).strip()

            cleaned = cleaned.replace(
                "\u00a0",
                ""
            )

            cleaned = cleaned.replace(
                " ",
                ""
            )

            # Remove common currency symbols.
            cleaned = re.sub(
                r"[^\d,.\-+]",
                "",
                cleaned
            )

            if not cleaned:
                return None

            # Handle common decimal conventions.
            if "," in cleaned and "." in cleaned:

                if cleaned.rfind(",") > cleaned.rfind("."):

                    cleaned = (
                        cleaned.replace(".", "")
                        .replace(",", ".")
                    )

                else:

                    cleaned = cleaned.replace(",", "")

            elif "," in cleaned:

                cleaned = cleaned.replace(",", ".")

            number = Decimal(cleaned)

        if not number.is_finite():
            return None

        return number

    except (
        InvalidOperation,
        ValueError,
        TypeError
    ):
        return None


def decimal_to_text(value):

    if value is None:
        return None

    return format(value, "f")


def has_nonzero_stock(record):

    quantity = to_decimal(
        get_field(
            record,
            STOCK_QUANTITY_ALIASES
        )
    )

    value = to_decimal(
        get_field(
            record,
            STOCK_VALUE_ALIASES
        )
    )

    quantity_nonzero = (
        quantity is not None
        and quantity != 0
    )

    value_nonzero = (
        value is not None
        and value != 0
    )

    return quantity_nonzero or value_nonzero


def stock_priority(record):

    quantity = to_decimal(
        get_field(
            record,
            STOCK_QUANTITY_ALIASES
        )
    )

    value = to_decimal(
        get_field(
            record,
            STOCK_VALUE_ALIASES
        )
    )

    quantity_nonzero = (
        quantity is not None
        and quantity != 0
    )

    value_nonzero = (
        value is not None
        and value != 0
    )

    if quantity_nonzero and value_nonzero:
        return 2

    if quantity_nonzero or value_nonzero:
        return 1

    return 0


def calculate_material_price(record):

    if not isinstance(record, dict):
        return None

    # Only select prices from records where
    # quantity OR stock value is nonzero.

    if not has_nonzero_stock(record):
        return None

    price = to_decimal(
        get_field(
            record,
            PRICE_ALIASES
        )
    )

    if price is not None:
        return price

    # Fallback calculation:
    #
    # Unit price = Stock value / Stock quantity
    #
    # Only when stock quantity is not zero.

    quantity = to_decimal(
        get_field(
            record,
            STOCK_QUANTITY_ALIASES
        )
    )

    value = to_decimal(
        get_field(
            record,
            STOCK_VALUE_ALIASES
        )
    )

    if (
        quantity is not None
        and quantity != 0
        and value is not None
    ):

        return value / quantity

    return None


def extract_nested_stock_records(record):

    stock_records = []

    if not isinstance(record, dict):
        return stock_records

    alias_set = {
        normalize_field_name(alias)
        for alias in STOCK_RECORD_ALIASES
    }

    for key, value in record.items():

        normalized_key = normalize_field_name(key)

        if normalized_key not in alias_set:
            continue

        if isinstance(value, list):

            stock_records.extend(
                item
                for item in value
                if isinstance(item, dict)
            )

        elif isinstance(value, dict):

            stock_records.append(value)

    return stock_records


def select_material_price(record):

    if not isinstance(record, dict):
        return None

    candidates = [record]

    candidates.extend(
        extract_nested_stock_records(record)
    )

    # Prioritize stock records containing both
    # nonzero quantity and stock value.

    candidates = sorted(
        candidates,
        key=stock_priority,
        reverse=True
    )

    for candidate in candidates:

        price = calculate_material_price(candidate)

        if price is not None:
            return decimal_to_text(price)

    return None


def add_material_price(items):

    enriched_items = []

    for item in items:

        record = item.copy()

        record[MATERIAL_PRICE_COLUMN] = (
            select_material_price(record)
        )

        enriched_items.append(record)

    return enriched_items


# ==========================================================
# 16. OPTIONAL EXPORT ENDPOINT SUPPORT
# ==========================================================

# The screenshot shows:
#
# GET /api/v1/material/availability-on-stock/export
#     ?country=Angola
#
# The response format is not visible.
#
# This implementation supports JSON and CSV responses.
# It does not assume the endpoint returns a particular
# file format.
#
# Export data can be used to supplement prices when
# the regular availability endpoint does not expose them.


def fetch_material_export(
    session,
    headers,
    country
):

    export_url = CONFIG[
        "Material Overview"
    ]["export_endpoint"]

    response = session.get(
        export_url,
        headers=headers,
        params={
            "country": country
        },
        timeout=180
    )

    response.raise_for_status()

    content_type = (
        response.headers.get(
            "Content-Type",
            ""
        ).lower()
    )

    content = response.content

    if not content:
        raise ValueError(
            "Material export returned an empty response."
        )

    # JSON response

    if (
        "json" in content_type
        or content.lstrip().startswith((b"{", b"["))
    ):

        data = response.json()

        return extract_api_items(data)

    # CSV response

    if (
        "csv" in content_type
        or content.lstrip().startswith(b"\xef\xbb\xbf")
        or (
            "text/plain" in content_type
            and b"," in content[:1000]
        )
    ):

        from io import BytesIO

        df = pd.read_csv(
            BytesIO(content),
            dtype=str,
            sep=None,
            engine="python"
        )

        return df.to_dict(
            orient="records"
        )

    # Excel export support.
    #
    # Requires openpyxl in requirements.txt.

    if (
        "spreadsheet" in content_type
        or "excel" in content_type
        or content.startswith(b"PK\x03\x04")
    ):

        from io import BytesIO

        df = pd.read_excel(
            BytesIO(content),
            dtype=str,
            engine="openpyxl"
        )

        return df.to_dict(
            orient="records"
        )

    raise ValueError(
        "Unsupported material export format. "
        f"Content-Type: {content_type}. "
        "Inspect the export response in browser "
        "Developer Tools."
    )


# ==========================================================
# 17. EXPORT PRICE LOOKUP
# ==========================================================

def build_material_price_lookup(export_items):

    lookup = {}

    for item in export_items:

        if not isinstance(item, dict):
            continue

        material = get_field(
            item,
            MATERIAL_ID_ALIASES
        )

        plant = get_field(
            item,
            PLANT_ALIASES
        )

        if is_missing(material):
            continue

        price = select_material_price(item)

        if price is None:
            continue

        material_key = str(material).strip()

        plant_key = (
            ""
            if is_missing(plant)
            else str(plant).strip()
        )

        key = (
            material_key,
            plant_key
        )

        priority = stock_priority(item)

        existing = lookup.get(key)

        if (
            existing is None
            or priority > existing["priority"]
        ):

            lookup[key] = {
                "price": price,
                "priority": priority
            }

    return lookup


def enrich_with_export_prices(
    items,
    price_lookup
):

    enriched = []

    for item in items:

        record = item.copy()

        current_price = record.get(
            MATERIAL_PRICE_COLUMN
        )

        if not is_missing(current_price):

            enriched.append(record)
            continue

        material = get_field(
            record,
            MATERIAL_ID_ALIASES
        )

        plant = get_field(
            record,
            PLANT_ALIASES
        )

        if is_missing(material):

            enriched.append(record)
            continue

        material_key = str(material).strip()

        plant_key = (
            ""
            if is_missing(plant)
            else str(plant).strip()
        )

        key = (
            material_key,
            plant_key
        )

        match = price_lookup.get(key)

        if match is not None:

            record[MATERIAL_PRICE_COLUMN] = (
                match["price"]
            )

        enriched.append(record)

    return enriched


# ==========================================================
# 18. NORMALIZE API RECORDS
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
                else value
            )
        )

    # Preserve identifiers and avoid type conflicts.

    for col in df.columns:

        df[col] = df[col].map(
            lambda value: (
                None
                if is_missing(value)
                else str(value)
            )
        )

    return df


# ==========================================================
# 19. API EXTRACTION TO POSTGRESQL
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
    use_export_prices=False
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

    price_lookup = {}

    progress = st.progress(0)
    status = st.empty()

    try:

        with requests.Session() as session:

            # ------------------------------------------
            # OPTIONAL MATERIAL EXPORT
            # ------------------------------------------

            if (
                table_name == "material_overview"
                and use_export_prices
            ):

                status.info(
                    "Reading material export for "
                    "additional price information..."
                )

                try:

                    export_items = fetch_material_export(
                        session=session,
                        headers=headers,
                        country=country
                    )

                    price_lookup = (
                        build_material_price_lookup(
                            export_items
                        )
                    )

                    status.info(
                        f"Loaded {len(price_lookup):,} "
                        "material/plant price references."
                    )

                    del export_items

                except Exception as export_error:

                    # Preserve primary extraction.
                    # Prices may still be available
                    # in the main API response.

                    st.warning(
                        "Material export could not be "
                        "used for price enrichment: "
                        f"{export_error}"
                    )

            # ------------------------------------------
            # MAIN API EXTRACTION
            # ------------------------------------------

            while True:

                if (
                    page_limit > 0
                    and pages >= page_limit
                ):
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

                # --------------------------------------
                # MATERIAL PRICE ENRICHMENT
                # --------------------------------------

                if table_name == "material_overview":

                    items = add_material_price(items)

                    if price_lookup:

                        items = enrich_with_export_prices(
                            items,
                            price_lookup
                        )

                batch_df = normalize_api_batch(items)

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

                    all_columns.extend(new_columns)

                # --------------------------------------
                # WRITE BATCH TO POSTGRESQL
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
                    f"Saved {total_records:,} records "
                    "to PostgreSQL staging storage"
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

                del batch_df
                del items
                del data
                del response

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
# 20. CSV EXPORT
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
# 21. MATERIAL PRICE STATISTICS
# ==========================================================

def get_material_price_statistics():

    table_name = "material_overview"

    if not table_exists(table_name):
        return {
            "priced": 0,
            "missing": 0
        }

    columns = get_table_columns(table_name)

    if MATERIAL_PRICE_COLUMN not in columns:
        return {
            "priced": 0,
            "missing": 0
        }

    price_col = quote_identifier(
        MATERIAL_PRICE_COLUMN
    )

    query = text(f"""
        SELECT
            COUNT(*) FILTER (
                WHERE {price_col} IS NOT NULL
                  AND TRIM({price_col}) <> ''
            ) AS priced,

            COUNT(*) FILTER (
                WHERE {price_col} IS NULL
                   OR TRIM({price_col}) = ''
            ) AS missing

        FROM material_overview
    """)

    with engine.connect() as conn:

        row = conn.execute(query).fetchone()

    return {
        "priced": int(row[0] or 0),
        "missing": int(row[1] or 0)
    }


# ==========================================================
# 22. STREAMLIT NAVIGATION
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
# 23. INTERNAL API PARAMETERS
# ==========================================================

api_url = cfg["endpoint"]

origin_url = ORIGIN_URL

country = COUNTRY

table_name = cfg["table"]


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

    # ------------------------------------------------------
    # MATERIAL PRICE OPTION
    # ------------------------------------------------------

    use_export_prices = False

    if active_tab == "Material Overview":

        st.divider()

        st.subheader("Material Price")

        use_export_prices = st.checkbox(
            "Use Material Export for Prices",
            value=True,
            key="use_material_export",
            help=(
                "Uses the SCEF material export endpoint "
                "to supplement material prices. "
                "Requires a supported export format "
                "and matching material/plant fields."
            )
        )

        st.caption(
            "Material Price is selected only from "
            "records with nonzero stock quantity "
            "or nonzero stock value."
        )

    st.divider()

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
        "Material Overview and MRP Review "
        "are accessible by other authorized "
        "Streamlit applications."
    )

    st.caption(
        "Saved records are available without "
        "a SCEF Bearer Token."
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
                        use_export_prices=use_export_prices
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
# 26. DATABASE RECORD COUNT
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
    # 27. SEARCH AND FILTER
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
    # 28. FILTERED RECORD COUNT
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
    # 29. KPI METRICS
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
    # 30. MATERIAL PRICE KPI
    # ======================================================

    if active_tab == "Material Overview":

        st.divider()

        st.subheader("Material Price Overview")

        price_stats = (
            get_material_price_statistics()
        )

        priced = price_stats["priced"]
        missing = price_stats["missing"]

        coverage = (
            priced / total_records * 100
            if total_records > 0
            else 0
        )

        p1, p2, p3 = st.columns(3)

        with p1:

            st.metric(
                "Materials With Price",
                f"{priced:,}"
            )

        with p2:

            st.metric(
                "Materials Without Price",
                f"{missing:,}"
            )

        with p3:

            st.metric(
                "Price Coverage",
                f"{coverage:.1f}%"
            )

        if MATERIAL_PRICE_COLUMN not in columns:

            st.info(
                "Material Price column is not yet "
                "available. Refresh Material Overview "
                "to create it."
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

    # ------------------------------------------------------
    # MATERIAL PRICE DISPLAY
    # ------------------------------------------------------

    if (
        active_tab == "Material Overview"
        and MATERIAL_PRICE_COLUMN in page_df.columns
    ):

        # Move Material Price near the beginning.

        display_columns = list(
            page_df.columns
        )

        display_columns.remove(
            MATERIAL_PRICE_COLUMN
        )

        insert_position = min(
            3,
            len(display_columns)
        )

        display_columns.insert(
            insert_position,
            MATERIAL_PRICE_COLUMN
        )

        page_df = page_df[
            display_columns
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
    # 32. CSV EXPORT
    # ======================================================

    st.divider()

    st.subheader("Export Database Records")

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
