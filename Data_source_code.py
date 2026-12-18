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
# 2. LOGGING
# ==========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("scef_data_intelligence")


# ==========================================================
# 3. MODERN ENTERPRISE CSS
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
# 4. UI HELPERS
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
# 5. DATABASE CONFIGURATION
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
# 6. MATERIAL PRICE CONFIGURATION
# ==========================================================

MATERIAL_PRICE_EXPORT_TIMEOUT = (
    API_CONNECT_TIMEOUT,
    EXPORT_READ_TIMEOUT
)

MATERIAL_PRICE_EXPORT_RETRIES = 3

MATERIAL_PRICE_FALLBACK_ENABLED = True

MATERIAL_PRICE_FALLBACK_BATCH_SIZE = 2000

MATERIAL_PRICE_REQUIRED_COLUMNS = {
    "Item Price",
    "Stock Value"
}

# If True, Material Price refresh is rejected when the
# required pricing fields are absent from the Excel file.
REQUIRE_MATERIAL_PRICE_COLUMNS = True

# The API may use different names for the same fields.
# Only known, explicitly listed aliases are accepted.
MATERIAL_PRICE_COLUMN_ALIASES = {
    "Item Price": {
        "Item Price",
        "itemPrice",
        "item_price",
        "Unit Price",
        "unitPrice"
    },
    "Stock Value": {
        "Stock Value",
        "stockValue",
        "stock_value"
    }
}


# ==========================================================
# 7. DATABASE ENGINE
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


engine = get_engine(DATABASE_URL)


# ==========================================================
# 8. API CONFIGURATION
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
# 9. TOKEN CONFIGURATION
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
# 10. DATABASE UTILITIES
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

    validate_table_name(table_name)

    return inspect(engine).has_table(table_name)


def get_table_columns(table_name):

    validate_table_name(table_name)

    if not table_exists(table_name):
        return []

    return [
        col["name"]
        for col in inspect(engine).get_columns(
            table_name
        )
    ]


def get_database_size():

    query = text("""
        SELECT pg_database_size(current_database())
    """)

    with engine.connect() as conn:

        size_bytes = conn.execute(query).scalar()

    return float(
        size_bytes or 0
    ) / (1024 * 1024)


# ==========================================================
# 11. INITIALIZE DATABASE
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


# ==========================================================
# 12. SAFE MATERIAL TABLE MIGRATION
# ==========================================================

def migrate_material_tables():

    """
    Legacy mapping:

        material_price
            = Material Overview JSON

        complete_material_overview
            = Material Price Excel

    Current mapping:

        material_overview
            = Material Overview JSON

        material_price
            = Material Price Excel

    This migration avoids automatically renaming an
    ambiguous material_price table when the legacy
    Excel table is absent.

    Existing tables are never overwritten.
    """

    with engine.begin() as conn:

        conn.execute(text("""
            SELECT pg_advisory_xact_lock(
                hashtext('scef_material_table_migration_v3')
            )
        """))

        def exists(name):

            result = conn.execute(
                text("""
                    SELECT to_regclass(
                        format('%I.%I', current_schema(), :name)
                    )
                """),
                {"name": name}
            ).scalar()

            return result is not None

        old_excel_exists = exists(
            "complete_material_overview"
        )

        material_price_exists = exists(
            "material_price"
        )

        material_overview_exists = exists(
            "material_overview"
        )

        if (
            material_overview_exists
            and not old_excel_exists
        ):

            return "already_migrated"

        if (
            not material_price_exists
            and not old_excel_exists
            and not material_overview_exists
        ):

            return "new_database"

        if (
            material_overview_exists
            and old_excel_exists
        ):

            raise RuntimeError(
                "Migration conflict: material_overview "
                "and complete_material_overview both exist. "
                "Review the tables manually."
            )

        if (
            material_price_exists
            and not old_excel_exists
            and not material_overview_exists
        ):

            # This state is ambiguous.
            # Do not rename material_price automatically.

            logger.warning(
                "Existing material_price table detected "
                "without legacy Excel table. "
                "Automatic migration skipped."
            )

            return "ambiguous_skipped"

        if (
            old_excel_exists
            and not material_price_exists
            and not material_overview_exists
        ):

            conn.execute(text("""
                ALTER TABLE "complete_material_overview"
                RENAME TO "material_price"
            """))

            conn.execute(text("""
                UPDATE refresh_history
                SET table_name = 'material_price'
                WHERE table_name = 'complete_material_overview'
            """))

            return "price_migrated"

        if (
            material_price_exists
            and old_excel_exists
            and not material_overview_exists
        ):

            conn.execute(text("""
                ALTER TABLE "material_price"
                RENAME TO "material_overview"
            """))

            conn.execute(text("""
                ALTER TABLE "complete_material_overview"
                RENAME TO "material_price"
            """))

            conn.execute(text("""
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

        return "no_migration_required"


initialize_database()

try:

    migration_status = migrate_material_tables()

except Exception as error:

    st.error(
        f"PostgreSQL material table migration failed: {error}"
    )

    st.stop()


# ==========================================================
# 13. REFRESH HISTORY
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
# 14. SQL FILTERING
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

            params["recommendation"] = (
                recommendation
            )

    where_clause = ""

    if conditions:

        where_clause = (
            " WHERE "
            + " AND ".join(conditions)
        )

    return where_clause, params


# ==========================================================
# 15. DATABASE RECORD COUNT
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
# 16. SQL PAGINATION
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
# 17. RECOMMENDATION OPTIONS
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

    rec_col = quote_identifier(
        rec_cols[0]
    )

    query = text(f"""
        SELECT DISTINCT
            CAST({rec_col} AS TEXT)
            AS recommendation
        FROM {quote_identifier(table_name)}
        WHERE {rec_col} IS NOT NULL
        ORDER BY recommendation
    """)

    with engine.connect() as conn:

        rows = conn.execute(query).fetchall()

    return ["All"] + [
        row[0]
        for row in rows
        if row[0] is not None
    ]


# ==========================================================
# 18. API SESSION AND AUTHENTICATION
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

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    return session


# ==========================================================
# 19. API ERROR DIAGNOSTICS
# ==========================================================

def sanitize_api_error(message, headers=None):

    """
    Remove bearer tokens and common credential fields
    before displaying or logging API errors.
    """

    message = str(message or "")

    message = re.sub(
        r"Bearer\s+[A-Za-z0-9._~+/\-=]+",
        "Bearer [REDACTED]",
        message,
        flags=re.IGNORECASE
    )

    message = re.sub(
        r'("(?:access_token|refresh_token|'
        r'authorization|password|secret)"\s*:\s*")'
        r'[^"]*(")',
        r'\1[REDACTED]\2',
        message,
        flags=re.IGNORECASE
    )

    if headers:

        authorization = headers.get(
            "Authorization",
            ""
        )

        if authorization:

            message = message.replace(
                authorization,
                "[REDACTED]"
            )

            token = authorization.replace(
                "Bearer ",
                ""
            ).strip()

            if token:

                message = message.replace(
                    token,
                    "[REDACTED]"
                )

    return message[:1500]


def get_api_error_details(response, headers=None):

    status_code = response.status_code

    content_type = response.headers.get(
        "Content-Type",
        ""
    )

    request_id = (
        response.headers.get("X-Request-ID")
        or response.headers.get("X-Correlation-ID")
        or response.headers.get("Trace-ID")
        or "Not provided"
    )

    try:

        response_text = response.text[:1500]

    except Exception:

        response_text = "Unable to read response body."

    response_text = sanitize_api_error(
        response_text,
        headers
    )

    return {
        "status_code": status_code,
        "content_type": content_type,
        "request_id": request_id,
        "response_text": response_text
    }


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
# 22. MATERIAL PRICE COLUMN VALIDATION
# ==========================================================

def normalize_column_name(name):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(name).strip().lower()
    )


def validate_material_price_columns(columns):

    available = {
        normalize_column_name(col)
        for col in columns
    }

    missing = []

    for required_column in MATERIAL_PRICE_REQUIRED_COLUMNS:

        aliases = MATERIAL_PRICE_COLUMN_ALIASES.get(
            required_column,
            {required_column}
        )

        accepted = {
            normalize_column_name(alias)
            for alias in aliases
        }

        if not available.intersection(accepted):

            missing.append(required_column)

    if missing:

        raise ValueError(
            "Material Price data is missing required "
            "pricing columns: "
            + ", ".join(sorted(missing))
            + ". Existing database records were preserved."
        )


# ==========================================================
# 23. FAST POSTGRESQL COPY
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
        quote_identifier(col)
        for col in columns
    )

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
            "(FORMAT CSV, NULL '\\N')"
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
# 24. DATAFRAME COPY WRAPPER
# ==========================================================

def copy_dataframe_to_postgresql(
    df,
    table_name
):

    if df.empty:
        return

    rows = list(
        df.itertuples(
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
                list(df.columns),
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
# 25. STAGING TABLE UTILITIES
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

    if len(set(columns)) != len(columns):

        raise ValueError(
            "Duplicate column names detected."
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
            {
                "table_name": table_name
            }
        )

        # Transactional replacement:
        # If the rename or history insert fails,
        # PostgreSQL rolls back the DROP as well.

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

        logger.exception(
            "Failed to remove staging table %s",
            staging_table
        )


# ==========================================================
# 26. JSON API REQUEST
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
# 27. JSON API EXTRACTION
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
    required_columns=None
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

                current_batch_size = actual_request_size

                if reported_total is not None:

                    api_total_records = reported_total

                if not items:

                    if (
                        api_total_records is not None
                        and total_records < api_total_records
                    ):

                        raise ValueError(
                            "API ended before the reported "
                            "record count was reached."
                        )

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

                previous_page_signature = page_signature

                batch_df = normalize_api_batch(items)

                if required_columns:

                    validate_material_price_columns(
                        batch_df.columns
                    )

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
                "API returned zero records."
            )

        if not extraction_complete:

            raise ValueError(
                "Extraction incomplete. "
                "Set Maximum Pages to 0."
            )

        replace_database_table(
            staging_table,
            table_name,
            total_records,
            pages
        )

        progress.progress(1.0)

        status.success(
            f"Extraction completed: "
            f"{total_records:,} records."
        )

        return total_records

    except Exception:

        if staging_created:

            cleanup_staging_table(
                staging_table
            )

        raise


# ==========================================================
# 28. MATERIAL PRICE EXPORT PAYLOAD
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

        selected = []

        if name == "Availability status":

            selected = [
                "At stock mini",
                "Missing",
                "OK",
                "Non-stocked",
                "Unknown MRP type"
            ]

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
# 29. MATERIAL PRICE EXCEL DOWNLOAD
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
        "application/vnd.openxmlformats-officedocument."
        "spreadsheetml.sheet,application/octet-stream,*/*"
    )

    request_headers["Content-Type"] = "application/json"

    temp_file = tempfile.NamedTemporaryFile(
        suffix=".xlsx",
        delete=False
    )

    temp_path = temp_file.name
    temp_file.close()

    last_error = None

    try:

        with create_api_session() as session:

            for attempt in range(
                1,
                MATERIAL_PRICE_EXPORT_RETRIES + 1
            ):

                try:

                    status_placeholder.info(
                        "Downloading SCEF Material Price "
                        f"(attempt {attempt}/"
                        f"{MATERIAL_PRICE_EXPORT_RETRIES})..."
                    )

                    with session.post(
                        url,
                        headers=request_headers,
                        params={"country": country},
                        json=payload,
                        timeout=MATERIAL_PRICE_EXPORT_TIMEOUT,
                        stream=True
                    ) as response:

                        if response.status_code != 200:

                            details = get_api_error_details(
                                response,
                                request_headers
                            )

                            logger.error(
                                "Material Price export failed. "
                                "HTTP %s | Request ID: %s | "
                                "Response: %s",
                                details["status_code"],
                                details["request_id"],
                                details["response_text"]
                            )

                            if response.status_code in (
                                401,
                                403
                            ):

                                raise PermissionError(
                                    "SCEF authentication failed. "
                                    "Check the Material Price "
                                    "Bearer Token."
                                )

                            if response.status_code not in (
                                408,
                                413,
                                429,
                                500,
                                502,
                                503,
                                504
                            ):

                                raise RuntimeError(
                                    "SCEF rejected the export "
                                    f"request with HTTP "
                                    f"{response.status_code}. "
                                    "Request ID: "
                                    f"{details['request_id']}"
                                )

                            last_error = (
                                requests.exceptions.HTTPError(
                                    "Material Price export failed: "
                                    f"HTTP {response.status_code}. "
                                    "Request ID: "
                                    f"{details['request_id']}",
                                    response=response
                                )
                            )

                            raise last_error

                        content_type = (
                            response.headers.get(
                                "Content-Type",
                                ""
                            ).lower()
                        )

                        if (
                            "application/json" in content_type
                            or "text/html" in content_type
                        ):

                            raise ValueError(
                                "SCEF returned JSON or HTML "
                                "instead of an Excel workbook."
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

                                    downloaded_bytes += len(chunk)

                    if downloaded_bytes == 0:

                        raise ValueError(
                            "SCEF returned an empty file."
                        )

                    with open(temp_path, "rb") as file:

                        signature = file.read(4)

                    if signature != b"PK\x03\x04":

                        raise ValueError(
                            "SCEF response is not a valid "
                            "XLSX file."
                        )

                    # Validate that openpyxl can read
                    # the downloaded workbook.

                    workbook = load_workbook(
                        temp_path,
                        read_only=True,
                        data_only=True
                    )

                    try:

                        if not workbook.sheetnames:

                            raise ValueError(
                                "Downloaded workbook "
                                "contains no worksheets."
                            )

                    finally:

                        workbook.close()

                    status_placeholder.success(
                        "Material Price downloaded | "
                        f"{downloaded_bytes / 1048576:.2f} MB"
                    )

                    return temp_path

                except (
                    requests.exceptions.HTTPError,
                    requests.exceptions.Timeout,
                    requests.exceptions.ConnectionError
                ) as error:

                    last_error = error

                    if attempt >= MATERIAL_PRICE_EXPORT_RETRIES:
                        break

                    delay = min(
                        2 ** attempt,
                        10
                    )

                    status_placeholder.warning(
                        "Excel export request failed. "
                        f"Retrying in {delay} seconds..."
                    )

                    time.sleep(delay)

        raise RuntimeError(
            "Material Price Excel export failed "
            "after all retry attempts. "
            f"Last error: {last_error}"
        )

    except Exception:

        if os.path.exists(temp_path):
            os.remove(temp_path)

        raise


# ==========================================================
# 30. FAST EXCEL TO POSTGRESQL IMPORT
# ==========================================================

def import_material_excel_fast(
    excel_path,
    table_name,
    batch_size=10000
):

    validate_table_name(table_name)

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

                column_name = "source_scef_row_id"

            original_name = column_name
            suffix = 2

            while column_name in used_names:

                column_name = (
                    f"{original_name}_{suffix}"
                )

                suffix += 1

            used_names.add(column_name)
            columns.append(column_name)

        if (
            table_name == "material_price"
            and REQUIRE_MATERIAL_PRICE_COLUMNS
        ):

            validate_material_price_columns(
                columns
            )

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
            "Importing Material Price into PostgreSQL..."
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

                elif isinstance(
                    value,
                    (datetime, date)
                ):

                    normalized_row.append(
                        value.isoformat()
                    )

                elif isinstance(
                    value,
                    (dict, list)
                ):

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

            batch_rows.append(
                tuple(normalized_row)
            )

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
                            "Batches Completed",
                            f"{batches:,}"
                        )

                        col3.metric(
                            "Batch Size",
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

                    progress.progress(
                        progress_value
                    )

                    status.info(
                        f"{total_records:,} records | "
                        f"{elapsed:,.1f} seconds"
                    )

                    last_ui_update = current_time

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
                "Excel contains no material records."
            )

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
                "Batches Completed",
                f"{batches:,}"
            )

            col3.metric(
                "Batch Size",
                f"{batch_size:,}"
            )

            col4.metric(
                "Records / Second",
                f"{records_per_second:,.1f}"
            )

        status.success(
            "Material Price imported successfully. "
            f"{total_records:,} records | "
            f"{elapsed:,.1f} seconds."
        )

        return total_records

    except Exception:

        if raw_connection is not None:

            try:
                raw_connection.rollback()
            except Exception:
                pass

        # Close the transaction before attempting
        # to drop the staging table.

        if cursor is not None:

            try:
                cursor.close()
            except Exception:
                pass

            cursor = None

        if raw_connection is not None:

            try:
                raw_connection.close()
            except Exception:
                pass

            raw_connection = None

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
# 31. MATERIAL PRICE JSON FALLBACK
# ==========================================================

def refresh_material_price_json_fallback(
    headers,
    country,
    table_name
):

    fallback_url = (
        API_BASE_URL
        + "/api/v1/material/availability-on-stock"
    )

    status = st.empty()

    status.info(
        "Checking whether the JSON API provides "
        "Material Price information..."
    )

    with create_api_session() as session:

        (
            items,
            actual_size,
            reported_total
        ) = fetch_api_page(
            session=session,
            url=fallback_url,
            headers=headers,
            country=country,
            filters=[],
            offset=0,
            requested_count=MATERIAL_PRICE_FALLBACK_BATCH_SIZE,
            min_batch_size=MIN_API_BATCH_SIZE,
            status_placeholder=status
        )

    if not items:

        raise ValueError(
            "JSON fallback returned no records."
        )

    if not all(
        isinstance(item, dict)
        for item in items
    ):

        raise ValueError(
            "JSON fallback returned invalid records."
        )

    sample_df = normalize_api_batch(items)

    # Critical safety check:
    # Do not replace Material Price with Material Overview
    # unless actual pricing fields are available.

    validate_material_price_columns(
        sample_df.columns
    )

    status.success(
        "Required pricing columns detected. "
        "Starting full JSON extraction..."
    )

    return fetch_and_save_to_postgresql(
        url=fallback_url,
        headers=headers,
        country=country,
        filters=[],
        page_size=MATERIAL_PRICE_FALLBACK_BATCH_SIZE,
        page_limit=0,
        delay=0.2,
        table_name=table_name,
        required_columns=MATERIAL_PRICE_REQUIRED_COLUMNS
    )


# ==========================================================
# 32. MATERIAL PRICE REFRESH WORKFLOW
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

        try:

            excel_path = download_material_excel(
                url=url,
                headers=headers,
                country=country,
                status_placeholder=status
            )

        except (
            requests.exceptions.HTTPError,
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            RuntimeError,
            ValueError
        ) as export_error:

            logger.warning(
                "Material Price Excel export unavailable: %s",
                export_error
            )

            if not MATERIAL_PRICE_FALLBACK_ENABLED:
                raise

            status.warning(
                "Excel export unavailable. "
                "Checking JSON fallback..."
            )

            try:

                return refresh_material_price_json_fallback(
                    headers=headers,
                    country=country,
                    table_name=table_name
                )

            except Exception as fallback_error:

                raise RuntimeError(
                    "Material Price refresh could not "
                    "be completed. "
                    f"Excel export error: {export_error}. "
                    f"JSON fallback error: {fallback_error}. "
                    "Existing PostgreSQL records "
                    "were preserved."
                ) from fallback_error

        status.info(
            "Importing Material Price into PostgreSQL..."
        )

        total_records = import_material_excel_fast(
            excel_path=excel_path,
            table_name=table_name,
            batch_size=batch_size
        )

        status.success(
            f"Material Price refreshed: "
            f"{total_records:,} records."
        )

        return total_records

    finally:

        if (
            excel_path
            and os.path.exists(excel_path)
        ):

            os.remove(excel_path)


# ==========================================================
# 33. CSV EXPORT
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
# 34. APPLICATION HEADER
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
# 35. NAVIGATION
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

auth_token = get_api_token(cfg)

is_excel_export = (
    cfg["response_type"] == "excel"
)


# ==========================================================
# 36. DATABASE STATUS
# ==========================================================

database_size = get_database_size()

has_records = table_exists(table_name)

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
# 37. WORKSPACE TITLE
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
# 38. SIDEBAR CONTROL CENTER
# ==========================================================

with st.sidebar:

    st.markdown("## ◈ SCEF Platform")

    st.caption(
        "Enterprise Control Center"
    )

    st.divider()

    st.markdown("### System Status")

    render_status(
        "POSTGRESQL CONNECTED",
        True
    )

    st.metric(
        "Database Storage",
        f"{database_size:.2f} MB"
    )

    st.divider()

    st.markdown("### API Authentication")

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

    st.markdown("### Extraction Settings")

    if is_excel_export:

        st.info(
            "Excel Export API"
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

        st.markdown(
            "### Material Price Options"
        )

        st.caption(
            "Excel export is attempted first. "
            "If it fails, the JSON endpoint is checked "
            "for required pricing fields."
        )

        st.caption(
            "Required fields: Item Price and Stock Value."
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
# 39. DATA REFRESH WORKFLOW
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

    except PermissionError as error:

        st.error(
            str(error)
        )

        st.info(
            "Previously saved records remain available."
        )

    except requests.exceptions.HTTPError as error:

        response = error.response

        status_code = (
            response.status_code
            if response is not None
            else None
        )

        if status_code in (401, 403):

            st.error(
                "Authentication failed. "
                "Verify the SCEF Bearer Token."
            )

        elif status_code == 500:

            st.error(
                "SCEF server returned HTTP 500. "
                "The requested operation failed."
            )

            st.warning(
                "Possible causes include server-side "
                "export processing errors, unsupported "
                "request filters, or a large export."
            )

        elif status_code == 413:

            st.error(
                "SCEF rejected the request because "
                "the payload was too large."
            )

        elif status_code == 429:

            st.error(
                "SCEF API rate limit reached. "
                "Retry later."
            )

        else:

            st.error(
                f"SCEF API request failed: "
                f"HTTP {status_code}"
            )

        if response is not None:

            details = get_api_error_details(
                response,
                headers
            )

            with st.expander(
                "API Error Diagnostics"
            ):

                st.write(
                    "HTTP Status:",
                    details["status_code"]
                )

                st.write(
                    "Request ID:",
                    details["request_id"]
                )

                st.write(
                    "Content Type:",
                    details["content_type"]
                )

                st.text(
                    details["response_text"]
                )

        st.info(
            "Previously saved records "
            "remain available."
        )

    except Exception as error:

        logger.exception(
            "SCEF refresh failed for %s",
            table_name
        )

        st.error(
            f"Refresh failed: {error}"
        )

        st.info(
            "Previously saved records "
            "remain available."
        )


# ==========================================================
# 40. DATASET OVERVIEW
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
    # 41. SEARCH AND FILTER PANEL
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
    # 42. FILTERED METRICS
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
    # 43. DATA EXPLORER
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

        page_key = f"page_{active_tab}"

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
    # 44. EXPORT CENTER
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
# 45. FOOTER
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
