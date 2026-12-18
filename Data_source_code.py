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
import html
import re

from datetime import datetime, timezone, date

import pandas as pd
import requests
import streamlit as st

from sqlalchemy import create_engine, text, inspect
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from openpyxl import load_workbook


# ==========================================================
# 1. PAGE CONFIGURATION
# ==========================================================

st.set_page_config(
    page_title="SCEF | Data Intelligence",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded"
)


# ==========================================================
# 2. ENTERPRISE CSS
# ==========================================================

st.markdown(
    """
<style>

:root {
    --primary: #0F172A;
    --secondary: #2563EB;
    --accent: #06B6D4;
    --background: #F3F6FB;
    --card: #FFFFFF;
    --text: #0F172A;
    --muted: #64748B;
    --border: #E2E8F0;
    --success: #10B981;
    --danger: #EF4444;
}

.stApp {
    background: #F3F6FB;
    color: #0F172A;
}

.block-container {
    max-width: 1650px;
    padding-top: 1.4rem;
    padding-bottom: 3rem;
}

section[data-testid="stSidebar"] {
    background: #0F172A;
}

section[data-testid="stSidebar"] h1,
section[data-testid="stSidebar"] h2,
section[data-testid="stSidebar"] h3 {
    color: #FFFFFF;
}

section[data-testid="stSidebar"] p,
section[data-testid="stSidebar"] label {
    color: #CBD5E1;
}

section[data-testid="stSidebar"] [data-testid="stMetricValue"] {
    color: #FFFFFF;
}

section[data-testid="stSidebar"] [data-testid="stMetricLabel"] {
    color: #CBD5E1;
}

.scef-header {
    background: linear-gradient(
        120deg,
        #0F172A 0%,
        #172554 55%,
        #1D4ED8 100%
    );
    padding: 32px 36px;
    border-radius: 18px;
    margin-bottom: 24px;
    color: #FFFFFF;
    box-shadow: 0 12px 35px rgba(15, 23, 42, 0.14);
}

.scef-header h1 {
    color: #FFFFFF;
    font-size: 31px;
    font-weight: 750;
    margin: 0 0 8px 0;
}

.scef-header p {
    color: #CBD5E1;
    font-size: 14px;
    margin: 0;
}

.section-title {
    font-size: 19px;
    font-weight: 700;
    color: #0F172A;
    margin-bottom: 6px;
}

.section-subtitle {
    font-size: 13px;
    color: #64748B;
    margin-bottom: 18px;
}

.kpi-card {
    background: #FFFFFF;
    padding: 23px;
    border-radius: 16px;
    border: 1px solid #E2E8F0;
    box-shadow: 0 4px 18px rgba(15, 23, 42, 0.04);
    min-height: 145px;
}

.kpi-label {
    font-size: 12px;
    font-weight: 650;
    color: #64748B;
    text-transform: uppercase;
    letter-spacing: 0.7px;
}

.kpi-value {
    font-size: 29px;
    font-weight: 750;
    color: #0F172A;
    margin-top: 12px;
    overflow-wrap: anywhere;
}

.kpi-footer {
    font-size: 12px;
    color: #94A3B8;
    margin-top: 7px;
}

div[data-testid="stSegmentedControl"] {
    background: #FFFFFF;
    padding: 10px;
    border-radius: 14px;
    border: 1px solid #E2E8F0;
    margin-bottom: 18px;
}

div[data-testid="stVerticalBlockBorderWrapper"] {
    border-radius: 16px;
}

div[data-testid="stDataFrame"] {
    border-radius: 12px;
    overflow: hidden;
}

.stButton > button[kind="primary"] {
    background: #2563EB;
    border: none;
    border-radius: 9px;
    font-weight: 650;
    min-height: 43px;
}

.stButton > button[kind="primary"]:hover {
    background: #1D4ED8;
}

.stButton > button[kind="secondary"] {
    border-radius: 9px;
    font-weight: 600;
}

.stDownloadButton > button {
    border-radius: 9px;
    min-height: 43px;
}

div[data-baseweb="input"],
div[data-baseweb="select"] {
    border-radius: 9px;
}

.status-online {
    display: inline-block;
    padding: 7px 13px;
    background: #DCFCE7;
    color: #166534;
    border-radius: 20px;
    font-size: 12px;
    font-weight: 700;
}

.status-offline {
    display: inline-block;
    padding: 7px 13px;
    background: #FEE2E2;
    color: #991B1B;
    border-radius: 20px;
    font-size: 12px;
    font-weight: 700;
}

.scef-footer {
    text-align: center;
    padding: 25px;
    color: #94A3B8;
    font-size: 12px;
    margin-top: 35px;
    border-top: 1px solid #E2E8F0;
}

@media (max-width: 768px) {

    .block-container {
        padding-left: 1rem;
        padding-right: 1rem;
    }

    .scef-header {
        padding: 22px;
    }

    .scef-header h1 {
        font-size: 23px;
    }

    .kpi-value {
        font-size: 23px;
    }
}

@media (prefers-color-scheme: dark) {

    .stApp {
        background: #0B1220;
        color: #E2E8F0;
    }

    .kpi-card {
        background: #172033;
        border-color: #334155;
    }

    .kpi-label,
    .section-subtitle {
        color: #94A3B8;
    }

    .kpi-value,
    .section-title {
        color: #F8FAFC;
    }

    .kpi-footer {
        color: #94A3B8;
    }

    div[data-testid="stSegmentedControl"] {
        background: #172033;
        border-color: #334155;
    }
}

</style>
""",
    unsafe_allow_html=True
)


# ==========================================================
# 3. UI HELPERS
# ==========================================================

def render_kpi(label, value, footer=""):

    st.markdown(
        f"""
        <div class="kpi-card">
            <div class="kpi-label">
                {html.escape(str(label))}
            </div>

            <div class="kpi-value">
                {html.escape(str(value))}
            </div>

            <div class="kpi-footer">
                {html.escape(str(footer))}
            </div>
        </div>
        """,
        unsafe_allow_html=True
    )


def render_section(title, subtitle=""):

    st.markdown(
        f"""
        <div class="section-title">
            {html.escape(str(title))}
        </div>

        <div class="section-subtitle">
            {html.escape(str(subtitle))}
        </div>
        """,
        unsafe_allow_html=True
    )


def render_status(label, online=True):

    css_class = (
        "status-online"
        if online
        else "status-offline"
    )

    st.markdown(
        f"""
        <span class="{css_class}">
            {html.escape(str(label))}
        </span>
        """,
        unsafe_allow_html=True
    )


# ==========================================================
# 4. DATABASE CONFIGURATION
# ==========================================================

DATABASE_URL = st.secrets.get(
    "DATABASE_URL",
    ""
)

if not DATABASE_URL:

    st.error(
        "DATABASE_URL is missing from Streamlit Secrets."
    )

    st.stop()


PAGE_SIZE = 1000

CSV_BATCH_SIZE = 5000

EXCEL_BATCH_SIZE = 10000

MAX_EXCEL_BATCH_SIZE = 500000

API_CONNECT_TIMEOUT = 20

API_READ_TIMEOUT = 180

EXPORT_READ_TIMEOUT = 600

MAX_API_RETRIES = 3

MIN_API_BATCH_SIZE = 100

MAX_TRACKING_WO_BATCH_SIZE = 10000

MAX_TRACKING_PR_BATCH_SIZE = 10000

MAX_TRACKING_PO_BATCH_SIZE = 10000

MAX_MATERIAL_OVERVIEW_BATCH_SIZE = 10000

DEFAULT_MATERIAL_OVERVIEW_BATCH_SIZE = 2000

MAX_STANDARD_BATCH_SIZE = 100000

PROGRESS_UPDATE_INTERVAL = 2.0


# ==========================================================
# 5. MATERIAL PRICE CONFIGURATION
# ==========================================================

MATERIAL_PRICE_COLUMNS = [
    "Material n°",
    "Item Price",
    "Stock Value",
    "Valuation Type"
]


ALLOWED_VALUATION_TYPES = [
    "BLOC-17",
    "BLOC-17/06",
    "BLOC-20",
    "BLOC32",
    "BLOC-48"
]


ALLOWED_VALUATION_SET = set(
    ALLOWED_VALUATION_TYPES
)


# ==========================================================
# 6. COLUMN NORMALIZATION
# ==========================================================

def normalize_column_name(column):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(column).strip().lower()
    )


def resolve_material_price_columns(source_columns):

    aliases = {

        "Material n°": [
            "Material n°",
            "Material number",
            "Material Number",
            "materialNumber",
            "material_number",
            "Material No"
        ],

        "Item Price": [
            "Item Price",
            "itemPrice",
            "item_price"
        ],

        "Stock Value": [
            "Stock Value",
            "stockValue",
            "stock_value"
        ],

        "Valuation Type": [
            "Valuation Type",
            "valuationType",
            "valuation_type"
        ]
    }

    normalized_source = {}

    for index, column in enumerate(
        source_columns
    ):

        normalized = normalize_column_name(
            column
        )

        if normalized not in normalized_source:

            normalized_source[normalized] = index

    selected_positions = []

    missing_columns = []

    for target_column in MATERIAL_PRICE_COLUMNS:

        position = None

        for alias in aliases[target_column]:

            normalized_alias = normalize_column_name(
                alias
            )

            if normalized_alias in normalized_source:

                position = normalized_source[
                    normalized_alias
                ]

                break

        if position is None:

            missing_columns.append(
                target_column
            )

        else:

            selected_positions.append(
                position
            )

    if missing_columns:

        raise ValueError(
            "Material Price export is missing "
            "required columns: "
            + ", ".join(missing_columns)
            + ". Available columns: "
            + ", ".join(map(str, source_columns))
        )

    return selected_positions


# ==========================================================
# 7. MATERIAL PRICE RECORD VALIDATION
# ==========================================================

def normalize_valuation_type(value):

    if value is None:
        return ""

    return (
        str(value)
        .strip()
        .upper()
    )


def normalize_material_number(value):

    if value is None:
        return ""

    material = str(value).strip()

    if re.fullmatch(
        r"\d+\.0",
        material
    ):

        material = material[:-2]

    return material


def is_valid_material_price_record(values):

    if len(values) != len(
        MATERIAL_PRICE_COLUMNS
    ):

        return False

    material_number = normalize_material_number(
        values[0]
    )

    valuation_type = normalize_valuation_type(
        values[3]
    )

    if not material_number:
        return False

    if valuation_type not in ALLOWED_VALUATION_SET:
        return False

    return True


# ==========================================================
# 8. POSTGRESQL ENGINE
# ==========================================================

@st.cache_resource
def get_engine(database_url):

    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_size=5,
        max_overflow=5,
        pool_timeout=30,
        connect_args={
            "connect_timeout": 30
        }
    )


engine = get_engine(
    DATABASE_URL
)


# ==========================================================
# 9. API CONFIGURATION
# ==========================================================

ORIGIN_URL = (
    "https://azrpscefappgwst.scef.iasp.tgscloud.net"
)

API_BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

COUNTRY = "Angola"


CONFIG = {

    # ======================================================
    # TRACKING WO
    # ======================================================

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

    # ======================================================
    # MATERIAL OVERVIEW
    # ======================================================

    "Material Overview": {

        "title": "SCEF Material Overview",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/material/availability-on-stock"
        ),

        "table": "material_overview",

        "button": "Refresh Material Overview",

        "token_secret": (
            "SCEF_MATERIAL_OVERVIEW_BEARER_TOKEN"
        ),

        "default_batch_size": (
            DEFAULT_MATERIAL_OVERVIEW_BATCH_SIZE
        ),

        "max_batch_size": (
            MAX_MATERIAL_OVERVIEW_BATCH_SIZE
        ),

        "default_filter": None,

        "response_type": "json"
    },

    # ======================================================
    # MRP REVIEW
    # ======================================================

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
    # TRACKING PR
    # ======================================================

    "Tracking PR": {

        "title": "SCEF Tracking Purchase Requisitions",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/pr/tracking-for-pr"
        ),

        "table": "tracking_pr",

        "button": "Refresh Tracking PR",

        "token_secret": (
            "SCEF_TRACKING_PR_BEARER_TOKEN"
        ),

        "default_batch_size": 2000,

        "max_batch_size": MAX_TRACKING_PR_BATCH_SIZE,

        "default_filter": None,

        "response_type": "json"
    },

    # ======================================================
    # TRACKING PO
    # ======================================================

    "Tracking PO": {

        "title": "SCEF Tracking Purchase Orders",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/po/tracking-for-po"
        ),

        "table": "tracking_po",

        "button": "Refresh Tracking PO",

        "token_secret": (
            "SCEF_TRACKING_PO_BEARER_TOKEN"
        ),

        "default_batch_size": 2000,

        "max_batch_size": MAX_TRACKING_PO_BATCH_SIZE,

        "default_filter": None,

        "response_type": "json"
    },

    # ======================================================
    # MATERIAL PRICE
    # ======================================================

    "Material Price": {

        "title": "SCEF Material Price",

        "endpoint": (
            API_BASE_URL
            + "/api/v1/material/"
            "availability-on-stock/export"
        ),

        "table": "material_price",

        "button": "Refresh Material Price",

        "token_secret": (
            "SCEF_MATERIAL_PRICE_BEARER_TOKEN"
        ),

        "default_batch_size": EXCEL_BATCH_SIZE,

        "max_batch_size": MAX_EXCEL_BATCH_SIZE,

        "default_filter": None,

        "response_type": "excel"
    }
}


# ==========================================================
# 10. TOKEN CONFIGURATION
# ==========================================================

def get_api_token(config):

    token = st.secrets.get(
        config["token_secret"],
        ""
    )

    if not token:
        return ""

    token = str(token).strip()

    if token.lower().startswith("bearer "):

        token = token[7:].strip()

    return token


# ==========================================================
# 11. DATABASE UTILITIES
# ==========================================================

ALLOWED_TABLES = {
    "tracking_wo",
    "material_overview",
    "planned_orders",
    "tracking_pr",
    "tracking_po",
    "material_price"
}


def validate_table_name(table_name):

    if table_name not in ALLOWED_TABLES:

        raise ValueError(
            f"Invalid database table: {table_name}"
        )

    return table_name


def quote_identifier(identifier):

    return (
        '"'
        + str(identifier).replace('"', '""')
        + '"'
    )


def table_exists(table_name):

    validate_table_name(
        table_name
    )

    return inspect(engine).has_table(
        table_name
    )


def get_table_columns(table_name):

    validate_table_name(
        table_name
    )

    if not table_exists(table_name):

        return []

    return [
        column["name"]
        for column in inspect(engine).get_columns(
            table_name
        )
    ]


def get_database_size():

    query = text("""
        SELECT pg_database_size(current_database())
    """)

    with engine.connect() as connection:

        size_bytes = connection.execute(
            query
        ).scalar()

    return float(
        size_bytes or 0
    ) / (1024 * 1024)


# ==========================================================
# 12. INITIALIZE DATABASE
# ==========================================================

def initialize_database():

    with engine.begin() as connection:

        connection.execute(text("""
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
# 13. LEGACY MATERIAL TABLE MIGRATION
# ==========================================================

def migrate_material_tables():

    """
    Existing target tables:

        material_overview
        material_price

    Legacy tables:

        material_price
        complete_material_overview

    Migration is attempted only when the legacy
    configuration can be identified unambiguously.

    Existing correctly named tables are preserved.
    """

    with engine.begin() as connection:

        connection.execute(text("""
            SELECT pg_advisory_xact_lock(
                hashtext('scef_material_table_migration_v2')
            )
        """))

        def exists(table_name):

            result = connection.execute(
                text("""
                    SELECT to_regclass(
                        format(
                            '%I.%I',
                            current_schema(),
                            :table_name
                        )
                    )
                """),
                {
                    "table_name": table_name
                }
            ).scalar()

            return result is not None

        legacy_excel = exists(
            "complete_material_overview"
        )

        current_overview = exists(
            "material_overview"
        )

        current_price = exists(
            "material_price"
        )

        if current_overview and not legacy_excel:

            return "already_migrated"

        if (
            not current_overview
            and not current_price
            and not legacy_excel
        ):

            return "new_database"

        if current_overview and legacy_excel:

            return "manual_review_required"

        if (
            legacy_excel
            and current_price
            and not current_overview
        ):

            connection.execute(text("""
                ALTER TABLE "material_price"
                RENAME TO "material_overview"
            """))

            connection.execute(text("""
                ALTER TABLE "complete_material_overview"
                RENAME TO "material_price"
            """))

            connection.execute(text("""
                UPDATE refresh_history
                SET table_name = CASE
                    WHEN table_name = 'material_price'
                        THEN 'material_overview'
                    WHEN table_name = 'complete_material_overview'
                        THEN 'material_price'
                    ELSE table_name
                END
                WHERE table_name IN (
                    'material_price',
                    'complete_material_overview'
                )
            """))

            return "both_migrated"

        if (
            legacy_excel
            and not current_price
            and not current_overview
        ):

            connection.execute(text("""
                ALTER TABLE "complete_material_overview"
                RENAME TO "material_price"
            """))

            connection.execute(text("""
                UPDATE refresh_history
                SET table_name = 'material_price'
                WHERE table_name = 'complete_material_overview'
            """))

            return "price_migrated"

        return "manual_review_required"


try:

    migration_status = migrate_material_tables()

except Exception as error:

    st.error(
        f"Material table migration failed: {error}"
    )

    st.stop()


if migration_status == "manual_review_required":

    st.warning(
        "Legacy material tables require manual review. "
        "No automatic migration was performed."
    )


# ==========================================================
# 14. REFRESH HISTORY
# ==========================================================

def get_last_refresh(table_name):

    validate_table_name(
        table_name
    )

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

    with engine.connect() as connection:

        return connection.execute(
            query,
            {
                "table_name": table_name
            }
        ).fetchone()


# ==========================================================
# 15. SQL FILTERING
# ==========================================================

def build_sql_filter(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(
        table_name
    )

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

        for column in columns:

            if column == "_scef_row_id":

                continue

            quoted_column = quote_identifier(
                column
            )

            search_conditions.append(
                f"CAST({quoted_column} AS TEXT) "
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

        recommendation_columns = [
            column
            for column in columns
            if "recommend" in column.lower()
        ]

        if recommendation_columns:

            recommendation_column = quote_identifier(
                recommendation_columns[0]
            )

            conditions.append(
                f"CAST({recommendation_column} AS TEXT) "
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
# 16. DATABASE RECORD COUNT
# ==========================================================

def count_database_records(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(
        table_name
    )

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

    with engine.connect() as connection:

        result = connection.execute(
            query,
            params
        ).scalar()

    return int(result or 0)


# ==========================================================
# 17. SQL PAGINATION
# ==========================================================

def load_database_page(
    table_name,
    page_number=1,
    page_size=1000,
    search_term="",
    recommendation="All"
):

    validate_table_name(
        table_name
    )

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

    with engine.connect() as connection:

        return pd.read_sql_query(
            query,
            connection,
            params=params
        )


# ==========================================================
# 18. RECOMMENDATION OPTIONS
# ==========================================================

def get_recommendation_options(table_name):

    validate_table_name(
        table_name
    )

    if not table_exists(table_name):

        return ["All"]

    columns = get_table_columns(
        table_name
    )

    recommendation_columns = [
        column
        for column in columns
        if "recommend" in column.lower()
    ]

    if not recommendation_columns:

        return ["All"]

    recommendation_column = quote_identifier(
        recommendation_columns[0]
    )

    query = text(f"""
        SELECT DISTINCT
            CAST({recommendation_column} AS TEXT)
            AS recommendation
        FROM {quote_identifier(table_name)}
        WHERE {recommendation_column} IS NOT NULL
        ORDER BY recommendation
    """)

    with engine.connect() as connection:

        rows = connection.execute(
            query
        ).fetchall()

    return ["All"] + [
        row[0]
        for row in rows
        if row[0] is not None
    ]


# ==========================================================
# 19. API SESSION AND AUTHENTICATION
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
# 20. API RESPONSE PARSER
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
# 21. NORMALIZE JSON API RECORDS
# ==========================================================

def normalize_api_batch(items):

    dataframe = pd.DataFrame(
        items
    )

    if dataframe.empty:

        return dataframe

    for column in dataframe.columns:

        dataframe[column] = dataframe[column].map(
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

    return dataframe


# ==========================================================
# 22. FAST POSTGRESQL COPY
# ==========================================================

def fast_copy_rows(
    cursor,
    table_name,
    columns,
    rows
):

    if not rows:

        return 0

    quoted_columns = ", ".join(
        quote_identifier(column)
        for column in columns
    )

    # ------------------------------------------------------
    # PSYCOPG 3
    # ------------------------------------------------------

    if hasattr(cursor, "copy"):

        copy_sql = (
            f"COPY {quote_identifier(table_name)} "
            f"({quoted_columns}) FROM STDIN"
        )

        with cursor.copy(copy_sql) as copy:

            for row in rows:

                copy.write_row(
                    tuple(
                        None
                        if value is None
                        else str(value)
                        for value in row
                    )
                )

        return len(rows)

    # ------------------------------------------------------
    # PSYCOPG2
    # ------------------------------------------------------

    if hasattr(cursor, "copy_expert"):

        buffer = io.StringIO()

        writer = csv.writer(
            buffer,
            quoting=csv.QUOTE_MINIMAL,
            lineterminator="\n"
        )

        for row in rows:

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

        buffer.close()

        return len(rows)

    raise RuntimeError(
        "PostgreSQL COPY is not supported."
    )


# ==========================================================
# 23. DATAFRAME COPY WRAPPER
# ==========================================================

def copy_dataframe_to_postgresql(
    dataframe,
    table_name
):

    if dataframe.empty:

        return

    rows = list(
        dataframe.itertuples(
            index=False,
            name=None
        )
    )

    raw_connection = engine.raw_connection()

    try:

        cursor = raw_connection.cursor()

        try:

            fast_copy_rows(
                cursor,
                table_name,
                list(dataframe.columns),
                rows
            )

            raw_connection.commit()

        finally:

            cursor.close()

    except Exception:

        raw_connection.rollback()

        raise

    finally:

        raw_connection.close()


# ==========================================================
# 24. STAGING TABLE UTILITIES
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
        f"{quote_identifier(column)} TEXT"
        for column in columns
    )

    with engine.begin() as connection:

        connection.execute(text(f"""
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

    with engine.begin() as connection:

        for column in new_columns:

            connection.execute(text(f"""
                ALTER TABLE
                {quote_identifier(staging_table)}
                ADD COLUMN
                {quote_identifier(column)} TEXT
            """))


def replace_database_table(
    staging_table,
    table_name,
    total_records,
    pages
):

    validate_table_name(
        table_name
    )

    with engine.begin() as connection:

        connection.execute(
            text("""
                SELECT pg_advisory_xact_lock(
                    hashtext(:table_name)
                )
            """),
            {
                "table_name": table_name
            }
        )

        connection.execute(text(f"""
            DROP TABLE IF EXISTS
            {quote_identifier(table_name)}
        """))

        connection.execute(text(f"""
            ALTER TABLE
            {quote_identifier(staging_table)}
            RENAME TO
            {quote_identifier(table_name)}
        """))

        connection.execute(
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

        with engine.begin() as connection:

            connection.execute(text(f"""
                DROP TABLE IF EXISTS
                {quote_identifier(staging_table)}
            """))

    except Exception:

        logging.exception(
            "Failed to remove staging table %s",
            staging_table
        )


# ==========================================================
# 25. JSON API REQUEST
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

            return (
                extract_api_items(data),
                current_count,
                extract_api_total(data)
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
                408,
                413,
                429,
                500,
                502,
                503,
                504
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
                f"Last error: "
                f"{type(last_error).__name__}"
            ) from last_error

        if current_count > min_batch_size:

            current_count = max(
                min_batch_size,
                current_count // 2
            )

        status_placeholder.warning(
            f"Retrying offset {offset:,} "
            f"with {current_count:,} records. "
            f"Attempt "
            f"{retry_number}/{MAX_API_RETRIES}."
        )

        time.sleep(
            min(
                2 ** retry_number,
                8
            )
        )


# ==========================================================
# 26. JSON API EXTRACTION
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

    validate_table_name(
        table_name
    )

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
                        "API returned more records "
                        "than the requested page size."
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
                        "API returned an identical "
                        "consecutive page."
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
                    column
                    for column in batch_df.columns
                    if column not in all_columns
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

                status.info(
                    f"Page {pages:,} completed | "
                    f"{total_records:,} records | "
                    f"{elapsed:,.1f} sec"
                )

                if api_total_records is not None:

                    if total_records > api_total_records:

                        raise ValueError(
                            "API returned more records "
                            "than reported."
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
                "API returned zero records."
            )

        if not extraction_complete:

            raise ValueError(
                "Extraction incomplete. "
                "Set Max Pages to 0."
            )

        replace_database_table(
            staging_table,
            table_name,
            total_records,
            pages
        )

        progress.progress(1.0)

        return total_records

    except Exception:

        if staging_created:

            cleanup_staging_table(
                staging_table
            )

        raise


# ==========================================================
# 27. MATERIAL PRICE EXPORT PAYLOAD
# ==========================================================

def build_material_export_payload():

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
        "Material Regime",
        "Valuation Type"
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

        selected = []

        if name == "Availability status":

            selected = [
                "At stock mini",
                "Missing",
                "OK",
                "Non-stocked",
                "Unknown MRP type"
            ]

        if name == "Valuation Type":

            selected = (
                ALLOWED_VALUATION_TYPES.copy()
            )

        current_filters.append({

            "name": name,

            "selected": selected,

            "currentlyShown": 100,

            "label": name,

            "isPredefined": (
                name in predefined_filters
            ),

            "selectedNot": [],

            "values": None,

            "filtered": None
        })

    return {

        "currentFilters": current_filters,

        "columnTitlesToExport": (
            MATERIAL_PRICE_COLUMNS.copy()
        ),

        "materialPrice": True
    }


# ==========================================================
# 28. DOWNLOAD MATERIAL PRICE EXCEL
# ==========================================================

def download_material_excel(
    url,
    headers,
    country,
    status_placeholder
):

    payload = build_material_export_payload()

    request_headers = headers.copy()

    request_headers["Accept"] = (
        "application/vnd.openxmlformats-"
        "officedocument.spreadsheetml.sheet,"
        "application/octet-stream,*/*"
    )

    temp_file = tempfile.NamedTemporaryFile(
        suffix=".xlsx",
        delete=False
    )

    temp_path = temp_file.name

    temp_file.close()

    try:

        with create_api_session() as session:

            for attempt in range(
                1,
                MAX_API_RETRIES + 2
            ):

                try:

                    status_placeholder.info(
                        "Downloading SCEF Material Price..."
                    )

                    with session.post(
                        url,
                        headers=request_headers,
                        params={
                            "country": country
                        },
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
                                "SCEF did not return "
                                "an Excel file."
                            )

                        downloaded_bytes = 0

                        with open(
                            temp_path,
                            "wb"
                        ) as file:

                            for chunk in response.iter_content(
                                chunk_size=1024 * 1024
                            ):

                                if chunk:

                                    file.write(chunk)

                                    downloaded_bytes += (
                                        len(chunk)
                                    )

                    if downloaded_bytes == 0:

                        raise ValueError(
                            "Downloaded Excel file is empty."
                        )

                    with open(
                        temp_path,
                        "rb"
                    ) as file:

                        signature = file.read(4)

                    if signature != b"PK\x03\x04":

                        raise ValueError(
                            "Invalid XLSX response."
                        )

                    status_placeholder.success(
                        "Excel downloaded | "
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
                        408,
                        429,
                        500,
                        502,
                        503,
                        504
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

                time.sleep(
                    min(
                        2 ** attempt,
                        8
                    )
                )

    except Exception:

        if os.path.exists(temp_path):

            os.remove(temp_path)

        raise


# ==========================================================
# 29. MATERIAL PRICE EXCEL IMPORT
# ==========================================================

def import_material_excel_fast(
    excel_path,
    table_name,
    batch_size=10000
):

    validate_table_name(
        table_name
    )

    staging_table = (
        f"_staging_{table_name}_"
        f"{uuid.uuid4().hex[:12]}"
    )

    staging_created = False

    workbook = None

    raw_connection = None

    cursor = None

    total_records = 0

    batches = 0

    skipped_records = 0

    processed_records = 0

    valuation_counts = {
        valuation_type: 0
        for valuation_type in ALLOWED_VALUATION_TYPES
    }

    progress = st.progress(0)

    status = st.empty()

    metrics_placeholder = st.empty()

    start_time = time.monotonic()

    last_ui_update = start_time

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

        source_columns = [
            str(value).strip()
            if value is not None
            else ""
            for value in header_row
        ]

        selected_positions = (
            resolve_material_price_columns(
                source_columns
            )
        )

        columns = (
            MATERIAL_PRICE_COLUMNS.copy()
        )

        # --------------------------------------------------
        # Create staging table with four business columns.
        # --------------------------------------------------

        create_staging_table(
            staging_table,
            columns
        )

        staging_created = True

        raw_connection = engine.raw_connection()

        cursor = raw_connection.cursor()

        cursor.execute(
            "SET LOCAL synchronous_commit = OFF"
        )

        batch_rows = []

        estimated_rows = max(
            (worksheet.max_row or 1) - 1,
            1
        )

        status.info(
            "Importing Material Price records "
            "for the selected valuation types..."
        )

        # --------------------------------------------------
        # Read Excel records
        # --------------------------------------------------

        for row in rows_iterator:

            if row is None:

                continue

            if all(
                value is None
                for value in row
            ):

                continue

            processed_records += 1

            selected_values = []

            for position in selected_positions:                  row[position]
                    if position < len(row)
                    else None
                )

                if value is None:

                    selected_values.append(None)

                elif isinstance(
                    value,
                    (datetime, date)
                ):

                    selected_values.append(
                        value.isoformat()
                    )

                else:

                    selected_values.append(
                        str(value)
                    )

            # ------------------------------------------------
            # Filter valuation types before database insertion
            # ------------------------------------------------

            if not is_valid_material_price_record(
                selected_values
            ):

                skipped_records += 1

                continue

            material_number = normalize_material_number(
                selected_values[0]
            )

            valuation_type = normalize_valuation_type(
                selected_values[3]
            )

            selected_values[0] = material_number

            selected_values[3] = valuation_type

            valuation_counts[valuation_type] += 1

            batch_rows.append(
                tuple(selected_values)
            )

            # ------------------------------------------------
            # Bulk PostgreSQL insertion
            # ------------------------------------------------

            if len(batch_rows) >= batch_size:

                inserted = fast_copy_rows(
                    cursor=cursor,
                    table_name=staging_table,
                    columns=columns,
                    rows=batch_rows
                )

                total_records += inserted

                batches += 1

                batch_rows.clear()

                current_time = time.monotonic()

                if (
                    current_time - last_ui_update
                    >= PROGRESS_UPDATE_INTERVAL
                ):

                    elapsed = max(
                        current_time - start_time,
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
                            "Records Imported",
                            f"{total_records:,}"
                        )

                        col2.metric(
                            "Records Excluded",
                            f"{skipped_records:,}"
                        )

                        col3.metric(
                            "Batches Completed",
                            f"{batches:,}"
                        )

                        col4.metric(
                            "Records / Second",
                            f"{records_per_second:,.1f}"
                        )

                    progress.progress(
                        min(
                            processed_records / estimated_rows,
                            0.99
                        )
                    )

                    status.info(
                        f"Processed: {processed_records:,} | "
                        f"Imported: {total_records:,} | "
                        f"Excluded: {skipped_records:,}"
                    )

                    last_ui_update = current_time

        # --------------------------------------------------
        # Import remaining records
        # --------------------------------------------------

        if batch_rows:

            inserted = fast_copy_rows(
                cursor=cursor,
                table_name=staging_table,
                columns=columns,
                rows=batch_rows
            )

            total_records += inserted

            batches += 1

            batch_rows.clear()

        if total_records == 0:

            raise ValueError(
                "No Material Price records matched "
                "the selected valuation types."
            )

        # --------------------------------------------------
        # Validate PostgreSQL staging records
        # --------------------------------------------------

        cursor.execute(
            f"""
            SELECT COUNT(*)
            FROM {quote_identifier(staging_table)}
            """
        )

        staging_count = cursor.fetchone()[0]

        if int(staging_count) != total_records:

            raise ValueError(
                "PostgreSQL record count mismatch."
            )

        raw_connection.commit()

        cursor.close()

        cursor = None

        raw_connection.close()

        raw_connection = None

        # --------------------------------------------------
        # Replace production table after successful import
        # --------------------------------------------------

        replace_database_table(
            staging_table=staging_table,
            table_name=table_name,
            total_records=total_records,
            pages=batches
        )

        progress.progress(1.0)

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
                "Records Imported",
                f"{total_records:,}"
            )

            col2.metric(
                "Records Excluded",
                f"{skipped_records:,}"
            )

            col3.metric(
                "Batches Completed",
                f"{batches:,}"
            )

            col4.metric(
                "Records / Second",
                f"{records_per_second:,.1f}"
            )

        status.success(
            "Material Price imported successfully. "
            f"{total_records:,} records saved."
        )

        # --------------------------------------------------
        # Display valuation summary
        # --------------------------------------------------

        summary_df = pd.DataFrame({

            "Valuation Type": list(
                valuation_counts.keys()
            ),

            "Records Imported": list(
                valuation_counts.values()
            )
        })

        st.markdown(
            "### Material Price Import Summary"
        )

        st.dataframe(
            summary_df,
            use_container_width=True,
            hide_index=True
        )

        return total_records

    except Exception:

        if raw_connection is not None:

            try:

                raw_connection.rollback()

            except Exception:

                pass

        if staging_created:

            cleanup_staging_table(
                staging_table
            )

        raise

    finally:

        if cursor is not None:

            cursor.close()

        if raw_connection is not None:

            raw_connection.close()

        if workbook is not None:

            workbook.close()


# ==========================================================
# 30. MATERIAL PRICE REFRESH WORKFLOW
# ==========================================================

def refresh_material_price(
    url,
    headers,
    country,
    table_name,
    batch_size
):

    excel_path = None

    status = st.empty()

    try:

        excel_path = download_material_excel(
            url=url,
            headers=headers,
            country=country,
            status_placeholder=status
        )

        total_records = import_material_excel_fast(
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
# 31. CSV EXPORT
# ==========================================================

def export_database_to_csv(
    table_name,
    search_term="",
    recommendation="All"
):

    validate_table_name(
        table_name
    )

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

        if table_name == "material_price":

            available_columns = get_table_columns(
                table_name
            )

            missing_columns = [
                column
                for column in MATERIAL_PRICE_COLUMNS
                if column not in available_columns
            ]

            if missing_columns:

                raise ValueError(
                    "Refresh Material Price before exporting. "
                    "Missing columns: "
                    + ", ".join(missing_columns)
                )

            selected_columns = ", ".join(
                quote_identifier(column)
                for column in MATERIAL_PRICE_COLUMNS
            )

        else:

            selected_columns = "*"

        query = text(f"""
            SELECT {selected_columns}
            FROM {quote_identifier(table_name)}
            {where_clause}
            ORDER BY _scef_row_id
        """)

        with engine.connect() as connection:

            result = connection.execution_options(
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
# 32. APPLICATION HEADER
# ==========================================================

st.markdown(
    """
    <div class="scef-header">
        <h1>◈ SCEF Data Intelligence</h1>
        <p>
            Enterprise Data Management & Analytics Platform
        </p>
    </div>
    """,
    unsafe_allow_html=True
)


# ==========================================================
# 33. NAVIGATION
# ==========================================================

active_tab = st.segmented_control(
    "Workspace",
    [
        "Tracking WO",
        "Material Overview",
        "MRP Review",
        "Tracking PR",
        "Tracking PO",
        "Material Price"
    ],
    default="Tracking WO",
    label_visibility="collapsed"
)

if active_tab is None:

    active_tab = "Tracking WO"


cfg = CONFIG[active_tab]

api_url = cfg["endpoint"]

origin_url = ORIGIN_URL

country = COUNTRY

table_name = cfg["table"]

auth_token = get_api_token(
    cfg
)

is_excel_export = (
    cfg["response_type"] == "excel"
)


# ==========================================================
# 34. DATABASE STATUS
# ==========================================================

database_size = get_database_size()

has_records = table_exists(
    table_name
)

total_records = (
    count_database_records(table_name)
    if has_records
    else 0
)

last_refresh = (
    get_last_refresh(table_name)
    if has_records
    else None
)


# ==========================================================
# 35. WORKSPACE TITLE
# ==========================================================

title_col, status_col = st.columns(
    [4, 1],
    vertical_alignment="center"
)

with title_col:

    st.markdown(
        f"## {cfg['title']}"
    )

    st.caption(
        "Centralized extraction, monitoring "
        "and database management"
    )

with status_col:

    render_status(
        "API CONFIGURED"
        if auth_token
        else "TOKEN REQUIRED",
        bool(auth_token)
    )


# ==========================================================
# 36. SIDEBAR CONTROL CENTER
# ==========================================================

with st.sidebar:

    st.markdown(
        "## ◈ SCEF Platform"
    )

    st.caption(
        "Enterprise Control Center"
    )

    st.divider()

    st.markdown(
        "### System Status"
    )

    render_status(
        "POSTGRESQL CONNECTED",
        True
    )

    st.metric(
        "Database Storage",
        f"{database_size:.2f} MB"
    )

    st.divider()

    st.markdown(
        "### API Authentication"
    )

    if auth_token:

        st.success(
            "Bearer token configured"
        )

    else:

        st.warning(
            "Bearer token unavailable"
        )

        st.caption(
            f"Required secret: "
            f"{cfg['token_secret']}"
        )

    st.divider()

    st.markdown(
        "### Extraction Settings"
    )

    if is_excel_export:

        st.info(
            "Excel Export API"
        )

        if active_tab == "Material Price":

            st.markdown(
                "### Material Price Columns"
            )

            for column in MATERIAL_PRICE_COLUMNS:

                st.caption(
                    f"• {column}"
                )

            st.markdown(
                "### Valuation Type Filter"
            )

            st.info(
                "Only the following valuation types "
                "will be imported into PostgreSQL."
            )

            for valuation_type in ALLOWED_VALUATION_TYPES:

                st.caption(
                    f"• {valuation_type}"
                )

        batch_size = st.number_input(
            "Import Batch Size",
            min_value=1000,
            max_value=cfg["max_batch_size"],
            value=cfg["default_batch_size"],
            step=1000,
            key=f"batch_{active_tab}"
        )

        st.caption(
            "Recommended: 10,000 rows per batch."
        )

        apply_filter = False

        max_pages = 0

        delay_sec = 0.0

    else:

        if active_tab == "Material Overview":

            st.info(
                "Material Overview JSON API"
            )

            st.caption(
                "Endpoint: "
                "/api/v1/material/availability-on-stock"
            )

            st.caption(
                "Request method: POST | Country: Angola"
            )

        apply_filter = st.toggle(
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

        max_pages = st.number_input(
            "Maximum Pages",
            min_value=0,
            max_value=100000,
            value=0,
            step=1,
            key=f"pages_{active_tab}",
            help=(
                "0 extracts all available pages."
            )
        )

        delay_sec = st.slider(
            "API Delay (seconds)",
            min_value=0.0,
            max_value=3.0,
            value=0.2,
            step=0.1,
            key=f"delay_{active_tab}"
        )

    st.divider()

    refresh_data = st.button(
        "↻ Refresh Dataset",
        type="primary",
        use_container_width=True,
        disabled=not bool(auth_token),
        key=f"refresh_{active_tab}"
    )

    st.caption(
        "Existing PostgreSQL records remain "
        "available between sessions."
    )


# ==========================================================
# 37. DATA REFRESH WORKFLOW
# ==========================================================

if refresh_data:

    headers = build_headers(
        token=auth_token,
        origin=origin_url
    )

    try:

        with st.status(
            "Refreshing SCEF dataset...",
            expanded=True
        ) as refresh_status:

            if is_excel_export:

                total_saved = refresh_material_price(
                    url=api_url,
                    headers=headers,
                    country=country,
                    table_name=table_name,
                    batch_size=int(batch_size)
                )

            else:

                filters = []

                if (
                    apply_filter
                    and cfg["default_filter"]
                ):

                    filters = [
                        cfg["default_filter"]
                    ]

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

            refresh_status.update(
                label=(
                    f"Refresh completed: "
                    f"{total_saved:,} records"
                ),
                state="complete",
                expanded=False
            )

        st.success(
            f"{total_saved:,} records "
            "saved successfully."
        )

        st.rerun()

    except requests.exceptions.HTTPError as error:

        status_code = (
            error.response.status_code
            if error.response is not None
            else None
        )

        if status_code in (401, 403):

            st.error(
                "Authentication failed. "
                "Verify the SCEF Bearer Token."
            )

        else:

            st.error(
                f"API request failed: "
                f"HTTP {status_code}"
            )

        st.info(
            "Previously saved records "
            "remain available."
        )

    except Exception as error:

        st.error(
            f"Refresh failed: {error}"
        )

        st.info(
            "Previously saved records "
            "remain available."
        )


# ==========================================================
# 38. DATASET OVERVIEW
# ==========================================================

if table_exists(table_name):

    total_records = count_database_records(
        table_name
    )

    columns = get_table_columns(
        table_name
    )

    last_refresh = get_last_refresh(
        table_name
    )

    # ======================================================
    # 39. SEARCH AND FILTER PANEL
    # ======================================================

    with st.container(border=True):

        render_section(
            "Search & Filter",
            "Explore records using database-side filtering"
        )

        col_search, col_filter = st.columns(
            [3, 1]
        )

        with col_search:

            search_term = st.text_input(
                "Search Records",
                placeholder=(
                    "Search WO, PR, PO, material, plant, "
                    "description or other fields..."
                ),
                key=f"search_{active_tab}"
            )

        recommendation = "All"

        with col_filter:

            if active_tab == "MRP Review":

                recommendation = st.selectbox(
                    "Recommendation",
                    get_recommendation_options(
                        table_name
                    ),
                    key=(
                        f"recommendation_{active_tab}"
                    )
                )

            else:

                st.selectbox(
                    "Dataset",
                    [active_tab],
                    disabled=True
                )

    # ======================================================
    # 40. FILTERED METRICS
    # ======================================================

    filtered_count = count_database_records(
        table_name,
        search_term,
        recommendation
    )

    st.write("")

    metric1, metric2, metric3 = st.columns(3)

    metric1.metric(
        "Matching Records",
        f"{filtered_count:,}"
    )

    metric2.metric(
        "Total Records",
        f"{total_records:,}"
    )

    match_rate = (
        filtered_count / total_records * 100
        if total_records
        else 0
    )

    metric3.metric(
        "Matching Rate",
        f"{match_rate:.1f}%"
    )

    # ======================================================
    # 41. DATA EXPLORER
    # ======================================================

    st.write("")

    with st.container(border=True):

        render_section(
            "Data Explorer",
            "Browse the selected dataset"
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

        st.session_state[page_key] = min(
            max(
                st.session_state[page_key],
                1
            ),
            total_pages
        )

        page_col, info_col = st.columns(
            [1, 3],
            vertical_alignment="bottom"
        )

        with page_col:

            page_number = st.number_input(
                "Page Number",
                min_value=1,
                max_value=total_pages,
                step=1,
                key=page_key
            )

        with info_col:

            st.caption(
                f"Page {page_number:,} of "
                f"{total_pages:,} | "
                f"{filtered_count:,} matching records"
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

        st.dataframe(
            page_df,
            use_container_width=True,
            height=600,
            hide_index=True
        )

    # ======================================================
    # 42. EXPORT CENTER
    # ======================================================

    st.write("")

    with st.container(border=True):

        render_section(
            "Export Center",
            "Download filtered database records"
        )

        export_key = (
            f"export_path_{active_tab}"
        )

        if st.button(
            "Prepare CSV Export",
            type="primary",
            key=f"prepare_csv_{active_tab}"
        ):

            try:

                with st.spinner(
                    "Preparing export..."
                ):

                    csv_path = export_database_to_csv(
                        table_name=table_name,
                        search_term=search_term,
                        recommendation=recommendation
                    )

                    old_path = (
                        st.session_state.get(
                            export_key
                        )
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
                    "CSV export prepared."
                )

            except Exception as error:

                st.error(
                    f"Export failed: {error}"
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
                f"Export size: "
                f"{csv_size / (1024 * 1024):.2f} MB"
            )

            if csv_size <= 20 * 1024 * 1024:

                with open(csv_path, "rb") as file:

                    st.download_button(
                        "📥 Download CSV",
                        data=file.read(),
                        file_name=f"{table_name}.csv",
                        mime="text/csv",
                        use_container_width=True,
                        key=f"download_csv_{active_tab}"
                    )

            else:

                st.warning(
                    "Export exceeds 20 MB. "
                    "A dedicated authenticated "
                    "download service is recommended."
                )

else:

    with st.container(border=True):

        st.warning(
            "No database records available."
        )

        st.info(
            "Configure your SCEF Bearer Token "
            "and refresh this dataset."
        )


# ==========================================================
# 43. FOOTER
# ==========================================================

st.markdown(
    """
    <div class="scef-footer">
        SCEF Data Intelligence Platform
        <br>
        Enterprise Data Management |
        PostgreSQL |
        Streamlit
    </div>
    """,
    unsafe_allow_html=True
)
