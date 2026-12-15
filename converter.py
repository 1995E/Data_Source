import os
import csv
import json
import time
import tempfile
import uuid
import math
from datetime import datetime, timezone

import pandas as pd
import requests
import streamlit as st

from sqlalchemy import (
    create_engine,
    text,
    inspect
)


# ============================================================
# 1. PAGE CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="SCEF Extractor",
    page_icon="📊",
    layout="wide"
)


# ============================================================
# 2. DATABASE CONFIGURATION
# ============================================================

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


# ============================================================
# 3. API CONFIGURATION
# ============================================================

ORIGIN_URL = (
    "https://azrpscefappgwst.scef.iasp.tgscloud.net"
)

COUNTRY = "Angola"

CONFIG = {

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
            "/api/v1/material/availability-on-stock"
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
            "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
            "/api/v1/mrp/list"
        ),

        "table": "planned_orders",

        "button": "Refresh Planned Orders",

        "default_filter": {
            "name": "Planned Order Status",
            "selected": ["Opened"],
            "currentlyShown": 100
        }
    },

    "Material Prices": {

        "title": "SCEF Material Prices",

        "table": "material_prices",

        "button": "Update Material Prices"
    }
}


# ============================================================
# 4. SESSION STATE
# ============================================================

if "auth_token" not in st.session_state:

    st.session_state.auth_token = ""


# ============================================================
# 5. DATABASE UTILITIES
# ============================================================

ALLOWED_TABLES = {
    "material_overview",
    "planned_orders",
    "material_prices"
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


# ============================================================
# 6. INITIALIZE DATABASE
# ============================================================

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


# ============================================================
# 7. REFRESH HISTORY
# ============================================================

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


# ============================================================
# 8. SQL FILTERING
# ============================================================

def build_sql_filter(
    table_name,
    search_term="",
    recommendation="All",
    price_status="All"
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

    if (
        table_name == "material_prices"
        and price_status != "All"
        and "price_status" in columns
    ):

        conditions.append(
            '"price_status" = :price_status'
        )

        params["price_status"] = price_status

    where_clause = ""

    if conditions:

        where_clause = (
            " WHERE " + " AND ".join(conditions)
        )

    return where_clause, params


# ============================================================
# 9. COUNT DATABASE RECORDS
# ============================================================

def count_database_records(
    table_name,
    search_term="",
    recommendation="All",
    price_status="All"
):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return 0

    where_clause, params = build_sql_filter(
        table_name,
        search_term,
        recommendation,
        price_status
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


# ============================================================
# 10. SQL PAGINATION
# ============================================================

def load_database_page(
    table_name,
    page_number=1,
    page_size=1000,
    search_term="",
    recommendation="All",
    price_status="All"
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
        recommendation,
        price_status
    )

    params["limit"] = page_size
    params["offset"] = offset

    columns = get_table_columns(table_name)

    if "_scef_row_id" in columns:

        order_clause = "ORDER BY _scef_row_id"

    elif table_name == "material_prices":

        order_clause = (
            'ORDER BY "materialNumber", "plant"'
        )

    else:

        order_clause = ""

    query = text(f"""
        SELECT *
        FROM {quote_identifier(table_name)}
        {where_clause}
        {order_clause}
        LIMIT :limit
        OFFSET :offset
    """)

    with engine.connect() as conn:

        return pd.read_sql_query(
            query,
            conn,
            params=params
        )


# ============================================================
# 11. RECOMMENDATION OPTIONS
# ============================================================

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


# ============================================================
# 12. API AUTHENTICATION
# ============================================================

def build_headers(token, origin):

    origin = origin.strip().rstrip("/")

    token = token.strip()

    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    return {

        "Authorization": f"Bearer {token}",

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


# ============================================================
# 13. API RESPONSE PARSER
# ============================================================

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
                    "rows"
                ]:

                    nested = value.get(nested_key)

                    if isinstance(nested, list):
                        return nested

    raise ValueError(
        "Unexpected API response format."
    )


# ============================================================
# 14. NORMALIZE API RECORDS
# ============================================================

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
                if value is None
                else str(value)
            )
        )

    return df


# ============================================================
# 15. API EXTRACTION TO POSTGRESQL
# ============================================================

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

                del batch_df
                del items
                del data
                del response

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

        # ----------------------------------------------------
        # ATOMIC TABLE REPLACEMENT
        # ----------------------------------------------------

        with engine.begin() as conn:

            conn.execute(
                text("""
                    SELECT pg_advisory_xact_lock(
                        hashtext(:table_name)
                    )
                """),
                {"table_name": table_name}
            )

            # Build material prices before replacing the MRP
            # table, so both datasets update together.

            if table_name == "planned_orders":

                rebuild_material_prices(
                    conn=conn,
                    source_table=staging_table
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

        staging_created = False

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


# ============================================================
# 16. MATERIAL PRICE EXTRACTION
# ============================================================

def rebuild_material_prices(
    conn,
    source_table="planned_orders"
):

    """
    Creates one record per material and plant.

    Rules:
    - A single distinct valid price -> CONSISTENT
    - Multiple distinct valid prices -> CONFLICT
    - No valid price -> MISSING

    Conflicting prices are not automatically selected.

    Prices are stored as NUMERIC(20, 4).
    """

    # Source table must be a controlled identifier.

    if (
        source_table != "planned_orders"
        and not source_table.startswith(
            "_staging_planned_orders_"
        )
    ):

        raise ValueError(
            "Invalid material price source table."
        )

    source = quote_identifier(source_table)

    columns_result = conn.execute(
        text("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = :table_name
        """),
        {"table_name": source_table}
    ).fetchall()

    columns = {
        row[0]
        for row in columns_result
    }

    required_columns = {
        "materialNumber",
        "materialPrice"
    }

    if not required_columns.issubset(columns):

        raise ValueError(
            "MRP table must contain materialNumber "
            "and materialPrice."
        )

    if "plant" in columns:

        plant_expression = (
            'COALESCE(NULLIF(TRIM("plant"), \'\'), \'\')'
        )

    else:

        plant_expression = "''"

    # The intermediate table is rebuilt transactionally.

    conn.execute(text("""
        DROP TABLE IF EXISTS
        _staging_material_prices
    """))

    conn.execute(text("""
        CREATE TABLE _staging_material_prices (
            "materialNumber" TEXT NOT NULL,
            "plant" TEXT NOT NULL,
            "materialPrice" NUMERIC(20,4),
            "minimumPrice" NUMERIC(20,4),
            "maximumPrice" NUMERIC(20,4),
            "distinctPriceCount" INTEGER,
            "mrpRecordCount" BIGINT,
            "validPriceCount" BIGINT,
            "price_status" TEXT NOT NULL,
            "lastUpdated" TIMESTAMPTZ NOT NULL,
            PRIMARY KEY ("materialNumber", "plant")
        )
    """))

    # Convert European-formatted values:
    # "2 625,00" -> 2625.00
    # "79 556,00" -> 79556.00
    #
    # Invalid values become NULL.
    #
    # Material price is selected only when
    # all valid values agree.

    query = f"""
        INSERT INTO _staging_material_prices (
            "materialNumber",
            "plant",
            "materialPrice",
            "minimumPrice",
            "maximumPrice",
            "distinctPriceCount",
            "mrpRecordCount",
            "validPriceCount",
            "price_status",
            "lastUpdated"
        )

        WITH raw_data AS (

            SELECT
                TRIM("materialNumber") AS material_number,

                {plant_expression} AS plant,

                REPLACE(
                    REPLACE(
                        REPLACE(
                            TRIM(COALESCE("materialPrice", '')),
                            CHR(160),
                            ''
                        ),
                        CHR(8239),
                        ''
                    ),
                    ' ',
                    ''
                ) AS raw_price

            FROM {source}

            WHERE "materialNumber" IS NOT NULL
              AND TRIM("materialNumber") <> ''

        ),

        normalized AS (

            SELECT
                material_number,
                plant,

                CASE

                    WHEN raw_price ~
                        '^-?[0-9]+(,[0-9]+)?$'

                    THEN REPLACE(
                        raw_price,
                        ',',
                        '.'
                    )

                    WHEN raw_price ~
                        '^-?[0-9]{{1,3}}(\\.[0-9]{{3}})+(,[0-9]+)?$'

                    THEN REPLACE(
                        REPLACE(
                            raw_price,
                            '.',
                            ''
                        ),
                        ',',
                        '.'
                    )

                    ELSE NULL

                END AS normalized_price

            FROM raw_data

        ),

        numeric_prices AS (

            SELECT
                material_number,
                plant,

                CASE

                    WHEN normalized_price IS NOT NULL
                     AND LENGTH(normalized_price) <= 24

                    THEN normalized_price::NUMERIC(20,4)

                    ELSE NULL

                END AS price

            FROM normalized

        ),

        grouped AS (

            SELECT
                material_number,
                plant,

                MIN(price) AS minimum_price,
                MAX(price) AS maximum_price,

                COUNT(DISTINCT price)
                    AS distinct_price_count,

                COUNT(*)
                    AS mrp_record_count,

                COUNT(price)
                    AS valid_price_count

            FROM numeric_prices

            GROUP BY
                material_number,
                plant

        )

        SELECT
            material_number,
            plant,

            CASE
                WHEN distinct_price_count = 1
                THEN minimum_price
                ELSE NULL
            END,

            minimum_price,
            maximum_price,
            distinct_price_count,
            mrp_record_count,
            valid_price_count,

            CASE
                WHEN distinct_price_count = 0
                    THEN 'MISSING'

                WHEN distinct_price_count = 1
                    THEN 'CONSISTENT'

                ELSE 'CONFLICT'
            END,

            NOW()

        FROM grouped
    """

    conn.execute(text(query))

    # Prevent a missing source from replacing
    # an existing populated price table.

    price_count = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM _staging_material_prices
        """)
    ).scalar()

    if not price_count:

        raise ValueError(
            "No material price records could be extracted."
        )

    conn.execute(text("""
        DROP TABLE IF EXISTS material_prices
    """))

    conn.execute(text("""
        ALTER TABLE _staging_material_prices
        RENAME TO material_prices
    """))

    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS
        idx_material_prices_status
        ON material_prices ("price_status")
    """))

    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS
        idx_material_prices_material
        ON material_prices ("materialNumber")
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
                'material_prices',
                NOW(),
                :total_records,
                0,
                TRUE
            )
        """),
        {"total_records": price_count}
    )

    return price_count


# ============================================================
# 17. MANUAL MATERIAL PRICE UPDATE
# ============================================================

def update_material_prices():

    if not table_exists("planned_orders"):

        raise ValueError(
            "MRP Review database is not available."
        )

    with engine.begin() as conn:

        conn.execute(
            text("""
                SELECT pg_advisory_xact_lock(
                    hashtext('planned_orders')
                )
            """)
        )

        return rebuild_material_prices(
            conn=conn,
            source_table="planned_orders"
        )


# ============================================================
# 18. MATERIAL PRICE STATISTICS
# ============================================================

def get_material_price_statistics():

    if not table_exists("material_prices"):

        return {
            "total": 0,
            "consistent": 0,
            "conflict": 0,
            "missing": 0
        }

    query = text("""
        SELECT
            COUNT(*) AS total,

            COUNT(*) FILTER (
                WHERE price_status = 'CONSISTENT'
            ) AS consistent,

            COUNT(*) FILTER (
                WHERE price_status = 'CONFLICT'
            ) AS conflict,

            COUNT(*) FILTER (
                WHERE price_status = 'MISSING'
            ) AS missing

        FROM material_prices
    """)

    with engine.connect() as conn:

        row = conn.execute(query).mappings().first()

    return {
        "total": int(row["total"] or 0),
        "consistent": int(row["consistent"] or 0),
        "conflict": int(row["conflict"] or 0),
        "missing": int(row["missing"] or 0)
    }


# ============================================================
# 19. CSV EXPORT
# ============================================================

def export_database_to_csv(
    table_name,
    search_term="",
    recommendation="All",
    price_status="All"
):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return None

    where_clause, params = build_sql_filter(
        table_name,
        search_term,
        recommendation,
        price_status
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

        columns = get_table_columns(table_name)

        if "_scef_row_id" in columns:

            order_clause = "ORDER BY _scef_row_id"

        elif table_name == "material_prices":

            order_clause = (
                'ORDER BY "materialNumber", "plant"'
            )

        else:

            order_clause = ""

        query = text(f"""
            SELECT *
            FROM {quote_identifier(table_name)}
            {where_clause}
            {order_clause}
        """)

        with engine.connect() as conn:

            result = conn.execution_options(
                stream_results=True
            ).execute(
                query,
                params
            )

            writer = csv.writer(
                temp_file,
                delimiter=";"
            )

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


# ============================================================
# 20. STREAMLIT NAVIGATION
# ============================================================

active_tab = st.segmented_control(
    "Navigation Tabs",
    [
        "Material Overview",
        "MRP Review",
        "Material Prices"
    ],
    default="Material Overview"
)

if active_tab is None:

    active_tab = "Material Overview"

cfg = CONFIG[active_tab]

st.title(cfg["title"])

table_name = cfg["table"]


# ============================================================
# 21. SIDEBAR
# ============================================================

with st.sidebar:

    st.header("Refresh Data")

    if active_tab != "Material Prices":

        auth_token = st.text_input(
            "Bearer Token",
            type="password",
            key="auth_token",
            help=(
                "Required only when fetching fresh data."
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

    else:

        st.info(
            "Material prices are extracted directly "
            "from the saved MRP Review database."
        )

        st.caption(
            "No Bearer Token is required."
        )

        refresh_data = st.button(
            "🔄 Update Material Prices",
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
        "All datasets are available to other "
        "authorized Streamlit applications."
    )


# ============================================================
# 22. REFRESH DATABASE
# ============================================================

if refresh_data:

    if active_tab == "Material Prices":

        try:

            with st.spinner(
                "Extracting material prices from MRP Review..."
            ):

                total_saved = update_material_prices()

            st.success(
                f"{total_saved:,} material/plant "
                "price records saved to PostgreSQL."
            )

        except Exception as e:

            st.error(
                f"Material price update failed: {e}"
            )

            st.info(
                "Previously saved material prices "
                "have been preserved."
            )

    else:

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
                origin=ORIGIN_URL
            )

            try:

                with st.spinner(
                    "Extracting and saving SCEF records..."
                ):

                    total_saved = fetch_and_save_to_postgresql(
                        url=cfg["endpoint"],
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
                    "saved to shared PostgreSQL."
                )

                if active_tab == "MRP Review":

                    st.success(
                        "Material Prices table automatically updated."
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
                        f"API request failed: HTTP {status_code}"
                    )

            except Exception as e:

                st.error(
                    f"Error refreshing data: {e}"
                )

            if not table_exists(table_name):

                st.info(
                    "No previous dataset is available."
                )


# ============================================================
# 23. DATABASE RECORD COUNT
# ============================================================

if table_exists(table_name):

    total_records = count_database_records(
        table_name
    )

    st.success(
        f"{total_records:,} records available "
        "in shared PostgreSQL."
    )

    last_refresh = get_last_refresh(
        table_name
    )

    if last_refresh:

        st.caption(
            "Last successful refresh (UTC): "
            f"{last_refresh[0]}"
        )

    # ========================================================
    # 24. MATERIAL PRICE KPIs
    # ========================================================

    if active_tab == "Material Prices":

        stats = get_material_price_statistics()

        col1, col2, col3, col4 = st.columns(4)

        with col1:

            st.metric(
                "Material / Plant Records",
                f"{stats['total']:,}"
            )

        with col2:

            st.metric(
                "Consistent Prices",
                f"{stats['consistent']:,}"
            )

        with col3:

            st.metric(
                "Price Conflicts",
                f"{stats['conflict']:,}"
            )

        with col4:

            st.metric(
                "Missing Prices",
                f"{stats['missing']:,}"
            )

        if stats["conflict"] > 0:

            st.warning(
                f"{stats['conflict']:,} material/plant "
                "combinations have conflicting prices. "
                "No price has been automatically selected "
                "for those combinations."
            )

    # ========================================================
    # 25. SEARCH AND FILTER
    # ========================================================

    st.divider()

    st.subheader("Search Database")

    col_search, col_filter = st.columns([3, 1])

    with col_search:

        search_term = st.text_input(
            "Search All Columns",
            placeholder=(
                "Material number, plant, price..."
            ),
            key=f"search_{active_tab}"
        )

    recommendation = "All"
    price_status = "All"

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

        elif active_tab == "Material Prices":

            price_status = st.selectbox(
                "Price Status",
                [
                    "All",
                    "CONSISTENT",
                    "CONFLICT",
                    "MISSING"
                ],
                key="material_price_status"
            )

    # ========================================================
    # 26. FILTERED RECORD COUNT
    # ========================================================

    filtered_count = count_database_records(
        table_name,
        search_term,
        recommendation,
        price_status
    )

    columns = get_table_columns(
        table_name
    )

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
                1 if "_scef_row_id" in columns else 0
            )
        )

    # ========================================================
    # 27. SQL PAGINATION
    # ========================================================

    st.divider()

    st.subheader("Database Records")

    total_pages = max(
        1,
        math.ceil(filtered_count / PAGE_SIZE)
    )

    page_key = f"page_{active_tab}"

    filter_key = f"last_filter_{active_tab}"

    current_filter = (
        search_term,
        recommendation,
        price_status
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
        recommendation=recommendation,
        price_status=price_status
    )

    page_df = page_df.drop(
        columns=["_scef_row_id"],
        errors="ignore"
    )

    st.caption(
        f"Page {page_number:,} of {total_pages:,} | "
        f"{filtered_count:,} matching records"
    )

    if active_tab == "Material Prices":

        column_config = {

            "materialNumber":
                st.column_config.TextColumn(
                    "Material Number"
                ),

            "plant":
                st.column_config.TextColumn(
                    "Plant"
                ),

            "materialPrice":
                st.column_config.NumberColumn(
                    "Selected Material Price",
                    format="%.2f"
                ),

            "minimumPrice":
                st.column_config.NumberColumn(
                    "Minimum Price",
                    format="%.2f"
                ),

            "maximumPrice":
                st.column_config.NumberColumn(
                    "Maximum Price",
                    format="%.2f"
                ),

            "distinctPriceCount":
                st.column_config.NumberColumn(
                    "Distinct Prices"
                ),

            "mrpRecordCount":
                st.column_config.NumberColumn(
                    "MRP Records"
                ),

            "price_status":
                st.column_config.TextColumn(
                    "Price Status"
                )
        }

    else:

        column_config = {}

    st.dataframe(
        page_df,
        use_container_width=True,
        height=650,
        hide_index=True,
        column_config=column_config
    )

    # ========================================================
    # 28. CSV EXPORT
    # ========================================================

    st.divider()

    st.subheader("Export Database Records")

    st.caption(
        "CSV export processes database records "
        "in batches."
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
                    recommendation=recommendation,
                    price_status=price_status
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
                recommendation,
                price_status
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
            recommendation,
            price_status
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

    if active_tab == "Material Prices":

        st.info(
            "Open the Material Prices tab and click "
            "'Update Material Prices' to extract prices "
            "from the existing MRP Review database."
        )

    else:

        st.info(
            "Enter your Bearer Token in the sidebar "
            "and refresh the dataset."
        )
