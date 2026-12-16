# ============================================================
# MAINTENANCE & MATERIAL MANAGEMENT DASHBOARD
# Streamlit + REST API + PostgreSQL
#
# FIXES:
# - HTTP 401 / 403 authentication diagnostics
# - Bearer token authentication
# - Session cookie authentication
# - API connection testing
# - Correct offset/count pagination
# - PostgreSQL persistence
# - Dynamic filtering
# - KPI dashboards
# - CSV / Excel exports
# ============================================================
#
# INSTALL:
#
# pip install streamlit pandas requests sqlalchemy psycopg2-binary openpyxl
#
# STREAMLIT SECRETS:
#
# DATABASE_URL = "postgresql+psycopg2://..."
#
# API_BASE_URL = "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
#
# API_AUTH_TYPE = "Bearer"
#
# API_BEARER_TOKEN = ""
#
# API_COOKIE = ""
#
# API_COUNTRY = "Angola"
#
# Supported API_AUTH_TYPE values:
# Bearer
# Cookie
# None
#
# Use only authorized API credentials.
# ============================================================


import io
import json
import hashlib
import logging
import threading

from datetime import datetime, timezone

import pandas as pd
import requests
import streamlit as st

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    DateTime,
    Index,
    select,
    delete,
    func,
)

from sqlalchemy.orm import (
    declarative_base,
    sessionmaker,
)

from sqlalchemy.dialects.postgresql import (
    JSONB,
    insert as pg_insert,
)


# ============================================================
# 1. PAGE CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Maintenance & Material Dashboard",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

logging.basicConfig(level=logging.INFO)

logger = logging.getLogger(
    "maintenance_dashboard"
)


# ============================================================
# 2. APPLICATION STYLE
# ============================================================

st.markdown(
    """
    <style>

    .block-container {
        padding-top: 1.5rem;
        padding-bottom: 2rem;
        max-width: 100%;
    }

    div[data-testid="stMetric"] {
        background-color: rgba(128,128,128,0.07);
        border: 1px solid rgba(128,128,128,0.15);
        border-radius: 10px;
        padding: 15px;
    }

    div[data-testid="stMetricLabel"] {
        font-size: 14px;
        font-weight: 600;
    }

    div[data-testid="stMetricValue"] {
        font-size: 25px;
        font-weight: 700;
    }

    .stButton button {
        border-radius: 8px;
        font-weight: 600;
    }

    </style>
    """,
    unsafe_allow_html=True,
)


# ============================================================
# 3. STREAMLIT SECRETS
# ============================================================

def get_secret(name, default=None):

    try:
        return st.secrets.get(
            name,
            default,
        )

    except Exception:
        return default


DATABASE_URL = get_secret(
    "DATABASE_URL",
    "",
)

API_BASE_URL = get_secret(
    "API_BASE_URL",
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net",
).rstrip("/")

API_AUTH_TYPE = get_secret(
    "API_AUTH_TYPE",
    "Bearer",
)

API_BEARER_TOKEN = get_secret(
    "API_BEARER_TOKEN",
    "",
)

API_COOKIE = get_secret(
    "API_COOKIE",
    "",
)

API_COUNTRY = get_secret(
    "API_COUNTRY",
    "Angola",
)

REQUEST_TIMEOUT = 60

MAX_API_PAGES = 2000

MAX_API_RECORDS = 500000

DEFAULT_BATCH_SIZE = 100


# ============================================================
# 4. API AUTHENTICATION
# ============================================================

def get_auth_config():

    """
    Authentication configuration.

    Credentials are loaded from Streamlit Secrets.

    No credentials are displayed in the application.
    """

    auth_type = str(
        API_AUTH_TYPE
    ).strip().lower()

    if auth_type == "bearer":

        token = str(
            API_BEARER_TOKEN
        ).strip()

        if not token:

            raise RuntimeError(
                "Bearer authentication is selected, "
                "but API_BEARER_TOKEN is missing. "
                "Configure it in Streamlit Secrets."
            )

        if token.lower().startswith("bearer "):
            token = token[7:].strip()

        return {
            "type": "Bearer",
            "headers": {
                "Authorization": f"Bearer {token}",
            },
        }

    elif auth_type == "cookie":

        cookie = str(
            API_COOKIE
        ).strip()

        if not cookie:

            raise RuntimeError(
                "Cookie authentication is selected, "
                "but API_COOKIE is missing. "
                "Configure it in Streamlit Secrets."
            )

        return {
            "type": "Cookie",
            "headers": {
                "Cookie": cookie,
            },
        }

    elif auth_type == "none":

        return {
            "type": "None",
            "headers": {},
        }

    else:

        raise RuntimeError(
            "Invalid API_AUTH_TYPE. "
            "Use Bearer, Cookie, or None."
        )


def build_headers():

    auth = get_auth_config()

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    headers.update(
        auth["headers"]
    )

    return headers


# ============================================================
# 5. API PAYLOAD
# ============================================================

def default_payload():

    return {
        "apiName": None,
        "count": DEFAULT_BATCH_SIZE,
        "country": API_COUNTRY,
        "currentFilters": [],
        "offset": 0,
        "sortColumn": None,
        "sortDirection": None,
        "viewName": None,
    }


# ============================================================
# 6. MODULE CONFIGURATION
# ============================================================

MODULES = {

    "Tracking WO": {
        "key": "tracking_wo",
        "endpoint": "/api/v1/wo/tracking-for-wo",
        "method": "POST",
        "payload": default_payload(),
    },

    "Material Overview": {
        "key": "material_overview",
        "endpoint": "/api/v1/material/availability-on-stock",
        "method": "POST",
        "payload": default_payload(),
    },

    "MRP Review": {
        "key": "mrp_review",
        "endpoint": "/api/v1/mrp/list",
        "method": "POST",
        "payload": default_payload(),
    },

    "Tracking PR": {
        "key": "tracking_pr",
        "endpoint": "",
        "method": "POST",
        "payload": default_payload(),
    },

    "Tracking PO": {
        "key": "tracking_po",
        "endpoint": "",
        "method": "POST",
        "payload": default_payload(),
    },

}


# ============================================================
# 7. DATABASE MODEL
# ============================================================

Base = declarative_base()


class DataRecord(Base):

    __tablename__ = "maintenance_records"

    id = Column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )

    module = Column(
        String(100),
        nullable=False,
    )

    record_hash = Column(
        String(64),
        nullable=False,
    )

    data = Column(
        JSONB,
        nullable=False,
    )

    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
    )

    __table_args__ = (

        Index(
            "idx_module_hash",
            "module",
            "record_hash",
            unique=True,
        ),

        Index(
            "idx_module_updated",
            "module",
            "updated_at",
        ),

    )


# ============================================================
# 8. DATABASE CONNECTION
# ============================================================

@st.cache_resource
def get_database():

    if not DATABASE_URL:

        raise RuntimeError(
            "DATABASE_URL is missing. "
            "Configure PostgreSQL in Streamlit Secrets."
        )

    engine = create_engine(
        DATABASE_URL,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_timeout=30,
        connect_args={
            "connect_timeout": 15,
        },
    )

    Base.metadata.create_all(
        engine
    )

    SessionLocal = sessionmaker(
        bind=engine,
        expire_on_commit=False,
    )

    return engine, SessionLocal


# ============================================================
# 9. API SESSION
# ============================================================

@st.cache_resource
def get_api_session():

    session = requests.Session()

    retry_strategy = Retry(
        total=3,
        connect=3,
        read=0,
        status=3,
        backoff_factor=1,
        status_forcelist=[
            429,
            502,
            503,
            504,
        ],
        allowed_methods=[
            "GET",
            "HEAD",
            "OPTIONS",
        ],
        respect_retry_after_header=True,
    )

    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=10,
        pool_maxsize=10,
    )

    session.mount(
        "https://",
        adapter,
    )

    session.mount(
        "http://",
        adapter,
    )

    session.headers.update({
        "Accept": "application/json",
        "Content-Type": "application/json",
    })

    return session


# ============================================================
# 10. API ERROR HANDLING
# ============================================================

class APIAuthenticationError(Exception):
    pass


class APIConnectionError(Exception):
    pass


def interpret_api_error(response):

    status = response.status_code

    if status == 401:

        raise APIAuthenticationError(
            "HTTP 401 - Unauthorized. "
            "The API rejected the authentication credentials. "
            "Check the token or session cookie, "
            "its expiration, and the API authentication method."
        )

    elif status == 403:

        raise APIAuthenticationError(
            "HTTP 403 - Forbidden. "
            "The credentials may be valid, but the account "
            "does not have permission to access this endpoint. "
            "Check API permissions and corporate access policies."
        )

    elif status == 404:

        raise APIConnectionError(
            "HTTP 404 - API endpoint not found. "
            "Verify the API URL."
        )

    elif status == 429:

        raise APIConnectionError(
            "HTTP 429 - Too many requests. "
            "The API rate limit has been reached."
        )

    elif status >= 500:

        raise APIConnectionError(
            f"HTTP {status} - API server error."
        )

    elif status >= 400:

        raise APIConnectionError(
            f"HTTP {status} - API request failed. "
            "Check the request payload and endpoint."
        )


# ============================================================
# 11. API REQUEST
# ============================================================

def api_request(
    endpoint,
    method="POST",
    payload=None,
):

    if not endpoint:

        raise ValueError(
            "API endpoint is not configured."
        )

    url = API_BASE_URL + endpoint

    session = get_api_session()

    headers = build_headers()

    method = method.upper()

    kwargs = {
        "headers": headers,
        "timeout": REQUEST_TIMEOUT,
        "allow_redirects": False,
    }

    if method == "POST":

        kwargs["json"] = payload or {}

    elif method == "GET":

        kwargs["params"] = payload or {}

    else:

        raise ValueError(
            f"Unsupported HTTP method: {method}"
        )

    try:

        response = session.request(
            method,
            url,
            **kwargs,
        )

    except requests.exceptions.Timeout:

        raise APIConnectionError(
            "API request timed out. "
            "Check network connectivity or increase timeout."
        )

    except requests.exceptions.ConnectionError:

        raise APIConnectionError(
            "Could not connect to the API server. "
            "The endpoint may require corporate VPN "
            "or private network access."
        )

    if response.status_code in [
        301,
        302,
        303,
        307,
        308,
    ]:

        raise APIAuthenticationError(
            "The API returned a redirect. "
            "This may indicate a corporate SSO login flow. "
            "Streamlit cannot automatically reuse your "
            "browser authentication session."
        )

    interpret_api_error(
        response
    )

    try:

        return response.json()

    except ValueError:

        raise APIConnectionError(
            "The API returned a non-JSON response. "
            "Verify the endpoint and authentication method."
        )


# ============================================================
# 12. API CONNECTION TEST
# ============================================================

def test_api_connection(
    module_config,
):

    """
    Performs one authorized API request.

    The test requests one record to minimize traffic.
    """

    endpoint = module_config.get(
        "endpoint",
        "",
    )

    if not endpoint:

        return {
            "success": False,
            "message": "API endpoint is not configured.",
        }

    payload = default_payload()

    payload.update(
        module_config.get(
            "payload",
            {},
        )
    )

    payload["offset"] = 0
    payload["count"] = 1

    try:

        response = api_request(
            endpoint=endpoint,
            method=module_config.get(
                "method",
                "POST",
            ),
            payload=payload,
        )

        records = extract_records(
            response
        )

        return {
            "success": True,
            "message": (
                "API connection successful. "
                f"Test returned {len(records)} record(s)."
            ),
        }

    except Exception as error:

        return {
            "success": False,
            "message": str(error),
        }


# ============================================================
# 13. API RESPONSE NORMALIZATION
# ============================================================

def extract_records(response):

    if isinstance(response, list):

        return response

    if not isinstance(response, dict):

        raise ValueError(
            "Unsupported API response format."
        )

    possible_keys = [
        "content",
        "items",
        "records",
        "results",
        "rows",
        "data",
        "list",
    ]

    for key in possible_keys:

        value = response.get(
            key
        )

        if isinstance(value, list):

            return value

        if isinstance(value, dict):

            try:

                return extract_records(
                    value
                )

            except ValueError:

                continue

    raise ValueError(
        "Could not identify the records array. "
        "Inspect the API Response tab."
    )


# ============================================================
# 14. TOTAL RECORD DETECTION
# ============================================================

def get_total_records(response):

    if not isinstance(response, dict):

        return None

    possible_keys = [
        "totalElements",
        "totalRecords",
        "totalCount",
        "total",
    ]

    for key in possible_keys:

        value = response.get(
            key
        )

        if (
            isinstance(value, int)
            and not isinstance(value, bool)
        ):

            return value

    for key in [
        "data",
        "pagination",
        "page",
    ]:

        nested = response.get(
            key
        )

        if isinstance(nested, dict):

            total = get_total_records(
                nested
            )

            if total is not None:

                return total

    return None


# ============================================================
# 15. LAST PAGE DETECTION
# ============================================================

def is_last_page(response):

    if not isinstance(response, dict):

        return None

    if response.get("last") is True:

        return True

    if response.get("hasNext") is False:

        return True

    for key in [
        "data",
        "pagination",
        "page",
    ]:

        nested = response.get(
            key
        )

        if isinstance(nested, dict):

            result = is_last_page(
                nested
            )

            if result is not None:

                return result

    return None


# ============================================================
# 16. OFFSET PAGINATION
# ============================================================

def fetch_all_records(
    module_config,
    batch_size=100,
    progress_callback=None,
):

    endpoint = module_config[
        "endpoint"
    ]

    method = module_config.get(
        "method",
        "POST",
    )

    base_payload = default_payload()

    base_payload.update(
        module_config.get(
            "payload",
            {},
        )
    )

    all_records = []

    offset = 0

    seen_pages = set()

    for page_number in range(
        MAX_API_PAGES
    ):

        payload = base_payload.copy()

        payload["offset"] = offset

        payload["count"] = batch_size

        response = api_request(
            endpoint=endpoint,
            method=method,
            payload=payload,
        )

        records = extract_records(
            response
        )

        if not records:

            break

        page_hash = hashlib.sha256(
            json.dumps(
                records,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()

        if page_hash in seen_pages:

            raise RuntimeError(
                "Repeated API page detected. "
                "Check pagination configuration."
            )

        seen_pages.add(
            page_hash
        )

        all_records.extend(
            records
        )

        total = get_total_records(
            response
        )

        if progress_callback:

            progress_callback(
                len(all_records),
                total,
            )

        if len(all_records) > MAX_API_RECORDS:

            raise RuntimeError(
                "Maximum API record limit exceeded."
            )

        if is_last_page(response) is True:

            break

        if (
            total is not None
            and len(all_records) >= total
        ):

            break

        if len(records) < batch_size:

            break

        offset += batch_size

    else:

        raise RuntimeError(
            "Maximum pagination limit reached."
        )

    return all_records


# ============================================================
# 17. RECORD NORMALIZATION
# ============================================================

def normalize_record(record):

    if not isinstance(record, dict):

        return {
            "value": record
        }

    return json.loads(
        json.dumps(
            record,
            default=str,
        )
    )


def create_record_hash(record):

    serialized = json.dumps(
        record,
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )

    return hashlib.sha256(
        serialized.encode("utf-8")
    ).hexdigest()


# ============================================================
# 18. SAVE DATA TO POSTGRESQL
# ============================================================

def save_records(
    module,
    records,
    replace_existing=True,
):

    engine, SessionLocal = get_database()

    prepared = {}

    now = datetime.now(
        timezone.utc
    )

    for record in records:

        normalized = normalize_record(
            record
        )

        record_hash = create_record_hash(
            normalized
        )

        prepared[record_hash] = {
            "module": module,
            "record_hash": record_hash,
            "data": normalized,
            "updated_at": now,
        }

    values = list(
        prepared.values()
    )

    batch_size = 500

    with SessionLocal.begin() as session:

        if replace_existing:

            session.execute(
                delete(DataRecord).where(
                    DataRecord.module == module
                )
            )

        for start in range(
            0,
            len(values),
            batch_size,
        ):

            batch = values[
                start:start + batch_size
            ]

            statement = pg_insert(
                DataRecord
            ).values(
                batch
            )

            statement = statement.on_conflict_do_update(
                index_elements=[
                    "module",
                    "record_hash",
                ],
                set_={
                    "data": statement.excluded.data,
                    "updated_at": statement.excluded.updated_at,
                },
            )

            session.execute(
                statement
            )

    load_records.clear()

    return len(values)


# ============================================================
# 19. LOAD DATA FROM POSTGRESQL
# ============================================================

@st.cache_data(
    ttl=300,
    show_spinner=False,
)
def load_records(module):

    engine, SessionLocal = get_database()

    with SessionLocal() as session:

        records = session.execute(
            select(
                DataRecord.data
            ).where(
                DataRecord.module == module
            )
        ).scalars().all()

    if not records:

        return pd.DataFrame()

    return pd.json_normalize(
        records,
        sep="_",
    )


# ============================================================
# 20. DATABASE STATISTICS
# ============================================================

def get_database_statistics():

    engine, SessionLocal = get_database()

    with SessionLocal() as session:

        rows = session.execute(
            select(
                DataRecord.module,
                func.count(DataRecord.id),
                func.max(DataRecord.updated_at),
            ).group_by(
                DataRecord.module
            )
        ).all()

    return {
        row[0]: {
            "records": row[1],
            "updated_at": row[2],
        }
        for row in rows
    }


# ============================================================
# 21. DATAFRAME CLEANING
# ============================================================

def clean_dataframe(df):

    if df.empty:

        return df

    df = df.copy()

    df.columns = [
        str(column).strip()
        for column in df.columns
    ]

    for column in df.columns:

        contains_nested = df[column].map(
            lambda value: isinstance(
                value,
                (dict, list),
            )
        ).any()

        if contains_nested:

            df[column] = df[column].apply(
                lambda value: (
                    json.dumps(
                        value,
                        ensure_ascii=False,
                        default=str,
                    )
                    if isinstance(
                        value,
                        (dict, list),
                    )
                    else value
                )
            )

    return df


# ============================================================
# 22. COLUMN DETECTION
# ============================================================

def find_column(df, candidates):

    normalized = {
        str(column)
        .lower()
        .replace(" ", "")
        .replace("_", ""): column

        for column in df.columns
    }

    for candidate in candidates:

        key = (
            candidate
            .lower()
            .replace(" ", "")
            .replace("_", "")
        )

        if key in normalized:

            return normalized[key]

    return None


# ============================================================
# 23. NUMERIC CONVERSION
# ============================================================

def numeric_series(df, candidates):

    column = find_column(
        df,
        candidates,
    )

    if column is None:

        return pd.Series(
            0.0,
            index=df.index,
        )

    series = df[column]

    if pd.api.types.is_numeric_dtype(
        series
    ):

        return pd.to_numeric(
            series,
            errors="coerce",
        ).fillna(0)

    text = (
        series
        .astype(str)
        .str.strip()
    )

    comma_decimal = (
        text.str.contains(
            ",",
            regex=False,
        )
        &
        ~text.str.contains(
            ".",
            regex=False,
        )
    )

    text.loc[comma_decimal] = (
        text.loc[comma_decimal]
        .str.replace(
            ",",
            ".",
            regex=False,
        )
    )

    return pd.to_numeric(
        text,
        errors="coerce",
    ).fillna(0)


# ============================================================
# 24. DYNAMIC FILTERS
# ============================================================

def apply_filters(df, module_key):

    if df.empty:

        return df

    filtered = df.copy()

    st.subheader(
        "Filters"
    )

    search = st.text_input(
        "Search all columns",
        placeholder=(
            "Material, WO, plant, description, status..."
        ),
        key=f"search_{module_key}",
    )

    if search:

        mask = pd.Series(
            False,
            index=filtered.index,
        )

        for column in filtered.columns:

            mask = mask | (
                filtered[column]
                .astype(str)
                .str.contains(
                    search,
                    case=False,
                    na=False,
                    regex=False,
                )
            )

        filtered = filtered.loc[
            mask
        ]

    preferred_filters = [
        ["plant", "plantName"],
        ["plantCode"],
        ["woSite", "site"],
        ["priority"],
        ["systemStatus"],
        ["userStatus"],
        ["fasd"],
        ["criticality"],
        ["availabilityStatus"],
        ["recommendation"],
        ["plannedOrderStatus"],
        ["discipline"],
    ]

    available_columns = []

    for candidates in preferred_filters:

        column = find_column(
            filtered,
            candidates,
        )

        if (
            column is not None
            and column not in available_columns
        ):

            available_columns.append(
                column
            )

    with st.expander(
        "Advanced Filters",
        expanded=False,
    ):

        for column in available_columns:

            values = sorted(
                filtered[column]
                .dropna()
                .astype(str)
                .unique()
                .tolist()
            )

            if len(values) > 500:

                continue

            selected = st.multiselect(
                column,
                options=values,
                key=(
                    f"{module_key}_{column}"
                ),
            )

            if selected:

                filtered = filtered[
                    filtered[column]
                    .astype(str)
                    .isin(selected)
                ]

    return filtered


# ============================================================
# 25. KPI DASHBOARD
# ============================================================

def display_kpis(df, module_key):

    if df.empty:

        return

    if module_key == "tracking_wo":

        wo_col = find_column(
            df,
            [
                "woNumber",
                "workOrder",
                "woNo",
                "wo",
            ],
        )

        priority_col = find_column(
            df,
            ["priority"],
        )

        c1, c2, c3 = st.columns(3)

        c1.metric(
            "WO Operations",
            f"{len(df):,}",
        )

        unique_wo = (
            df[wo_col].nunique()
            if wo_col
            else len(df)
        )

        c2.metric(
            "Unique Work Orders",
            f"{unique_wo:,}",
        )

        priority_3 = (
            (
                df[priority_col]
                .astype(str)
                .str.strip() == "3"
            ).sum()
            if priority_col
            else 0
        )

        c3.metric(
            "Priority 3 Records",
            f"{priority_3:,}",
        )

    elif module_key == "material_overview":

        material_col = find_column(
            df,
            [
                "materialNumber",
                "materialNo",
                "material",
            ],
        )

        fasd_col = find_column(
            df,
            ["fasd"],
        )

        c1, c2, c3, c4 = st.columns(4)

        c1.metric(
            "Material/Plant Records",
            f"{len(df):,}",
        )

        unique_materials = (
            df[material_col].nunique()
            if material_col
            else len(df)
        )

        c2.metric(
            "Unique Materials",
            f"{unique_materials:,}",
        )

        if fasd_col:

            status = (
                df[fasd_col]
                .astype(str)
                .str.lower()
                .str.strip()
            )

            dead = (
                status == "dead"
            ).sum()

            slow = (
                status == "slow"
            ).sum()

        else:

            dead = 0
            slow = 0

        c3.metric(
            "Dead Stock Records",
            f"{dead:,}",
        )

        c4.metric(
            "Slow Stock Records",
            f"{slow:,}",
        )

    elif module_key == "mrp_review":

        qty = numeric_series(
            df,
            [
                "qty",
                "quantity",
            ],
        )

        price = numeric_series(
            df,
            [
                "plannedOrderPrice",
                "orderPrice",
            ],
        )

        c1, c2, c3 = st.columns(3)

        c1.metric(
            "MRP Records",
            f"{len(df):,}",
        )

        c2.metric(
            "Planned Quantity",
            f"{qty.sum():,.0f}",
        )

        c3.metric(
            "Planned Order Value",
            f"{price.sum():,.2f}",
        )

    else:

        st.metric(
            "Total Records",
            f"{len(df):,}",
        )


# ============================================================
# 26. CHARTS
# ============================================================

def display_charts(df, module_key):

    if df.empty:

        return

    st.subheader(
        "Data Analysis"
    )

    if module_key == "tracking_wo":

        site_col = find_column(
            df,
            [
                "woSite",
                "site",
                "plant",
            ],
        )

        status_col = find_column(
            df,
            ["systemStatus"],
        )

        c1, c2 = st.columns(2)

        if site_col:

            with c1:

                st.markdown(
                    "**Work Orders by Site**"
                )

                chart_data = (
                    df[site_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

                st.bar_chart(
                    chart_data
                )

        if status_col:

            with c2:

                st.markdown(
                    "**System Status Distribution**"
                )

                chart_data = (
                    df[status_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

                st.bar_chart(
                    chart_data
                )

    elif module_key == "material_overview":

        plant_col = find_column(
            df,
            [
                "plant",
                "plantName",
            ],
        )

        fasd_col = find_column(
            df,
            ["fasd"],
        )

        c1, c2 = st.columns(2)

        if plant_col:

            with c1:

                st.markdown(
                    "**Materials by Plant**"
                )

                chart_data = (
                    df[plant_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

                st.bar_chart(
                    chart_data
                )

        if fasd_col:

            with c2:

                st.markdown(
                    "**FASD Distribution**"
                )

                chart_data = (
                    df[fasd_col]
                    .fillna("Unknown")
                    .value_counts()
                )

                st.bar_chart(
                    chart_data
                )

    elif module_key == "mrp_review":

        recommendation_col = find_column(
            df,
            ["recommendation"],
        )

        if recommendation_col:

            st.markdown(
                "**MRP Recommendations**"
            )

            chart_data = (
                df[recommendation_col]
                .fillna("Unknown")
                .value_counts()
                .head(15)
            )

            st.bar_chart(
                chart_data
            )


# ============================================================
# 27. EXCEL EXPORT
# ============================================================

def dataframe_to_excel(df):

    output = io.BytesIO()

    with pd.ExcelWriter(
        output,
        engine="openpyxl",
    ) as writer:

        max_rows = 1048575

        if df.empty:

            df.to_excel(
                writer,
                sheet_name="Data",
                index=False,
            )

        else:

            for index, start in enumerate(
                range(
                    0,
                    len(df),
                    max_rows,
                )
            ):

                chunk = df.iloc[
                    start:start + max_rows
                ]

                chunk.to_excel(
                    writer,
                    sheet_name=(
                        f"Data_{index + 1}"
                    ),
                    index=False,
                )

    return output.getvalue()


# ============================================================
# 28. EXPORT BUTTONS
# ============================================================

def display_export(df, module_key):

    if df.empty:

        return

    st.subheader(
        "Export Data"
    )

    c1, c2 = st.columns(2)

    with c1:

        csv_data = df.to_csv(
            index=False
        ).encode("utf-8-sig")

        st.download_button(
            "Download CSV",
            data=csv_data,
            file_name=(
                f"{module_key}.csv"
            ),
            mime="text/csv",
            use_container_width=True,
        )

    with c2:

        if st.button(
            "Prepare Excel Export",
            key=(
                f"prepare_excel_{module_key}"
            ),
            use_container_width=True,
        ):

            with st.spinner(
                "Preparing Excel file..."
            ):

                st.session_state[
                    f"excel_{module_key}"
                ] = dataframe_to_excel(
                    df
                )

        excel_data = st.session_state.get(
            f"excel_{module_key}"
        )

        if excel_data:

            st.download_button(
                "Download Excel",
                data=excel_data,
                file_name=(
                    f"{module_key}.xlsx"
                ),
                mime=(
                    "application/vnd.openxmlformats-"
                    "officedocument.spreadsheetml.sheet"
                ),
                use_container_width=True,
            )


# ============================================================
# 29. REFRESH DATA
# ============================================================

def refresh_module(
    module_name,
    batch_size,
):

    config = MODULES[
        module_name
    ]

    module_key = config[
        "key"
    ]

    if not config["endpoint"]:

        st.warning(
            f"{module_name} API endpoint "
            "is not configured."
        )

        return

    progress = st.progress(0)

    status = st.empty()

    def update_progress(current, total):

        if total and total > 0:

            ratio = min(
                current / total,
                1.0,
            )

            progress.progress(
                ratio
            )

            status.info(
                f"Retrieved {current:,} "
                f"of {total:,} records"
            )

        else:

            status.info(
                f"Retrieved {current:,} records"
            )

    try:

        with st.spinner(
            f"Refreshing {module_name}..."
        ):

            records = fetch_all_records(
                module_config=config,
                batch_size=batch_size,
                progress_callback=update_progress,
            )

            saved = save_records(
                module=module_key,
                records=records,
                replace_existing=True,
            )

        progress.progress(1.0)

        status.success(
            f"{module_name} synchronized. "
            f"{saved:,} records saved."
        )

        st.session_state.pop(
            f"excel_{module_key}",
            None,
        )

        st.cache_data.clear()

    except APIAuthenticationError as error:

        progress.empty()

        status.error(
            str(error)
        )

        st.info(
            "Check the authentication settings "
            "in Streamlit Secrets, then use "
            "Test API Connection."
        )

    except Exception as error:

        progress.empty()

        status.error(
            f"Refresh failed: {error}"
        )

        logger.exception(
            "Refresh failed for %s",
            module_name,
        )


# ============================================================
# 30. SIDEBAR
# ============================================================

def display_sidebar():

    st.sidebar.title(
        "⚙️ Dashboard Settings"
    )

    st.sidebar.markdown(
        "**Source:** REST API"
    )

    st.sidebar.markdown(
        f"**Country:** {API_COUNTRY}"
    )

    st.sidebar.divider()

    st.sidebar.subheader(
        "API Authentication"
    )

    st.sidebar.write(
        f"Authentication: {API_AUTH_TYPE}"
    )

    try:

        get_auth_config()

        st.sidebar.success(
            "Authentication configuration available."
        )

    except Exception as error:

        st.sidebar.warning(
            str(error)
        )

    st.sidebar.divider()

    st.sidebar.subheader(
        "API Synchronization"
    )

    batch_size = st.sidebar.selectbox(
        "Records per API request",
        [
            25,
            50,
            100,
            250,
            500,
        ],
        index=2,
    )

    st.sidebar.caption(
        "Start with 100 records per request. "
        "Increase after confirming API performance."
    )

    st.sidebar.divider()

    st.sidebar.subheader(
        "PostgreSQL Database"
    )

    try:

        stats = get_database_statistics()

        for name, config in MODULES.items():

            key = config["key"]

            info = stats.get(
                key,
                {},
            )

            count = info.get(
                "records",
                0,
            )

            st.sidebar.write(
                f"{name}: {count:,}"
            )

    except Exception as error:

        st.sidebar.error(
            f"Database error: {error}"
        )

    return batch_size


# ============================================================
# 31. ADVANCED API CONFIGURATION
# ============================================================

def display_api_configuration():

    with st.sidebar.expander(
        "Advanced API Configuration",
        expanded=False,
    ):

        st.caption(
            "Paste the exact JSON payload from "
            "Developer Tools > Network > Payload."
        )

        for name, config in MODULES.items():

            key = config["key"]

            endpoint = st.text_input(
                f"{name} Endpoint",
                value=config["endpoint"],
                key=f"endpoint_{key}",
            )

            config["endpoint"] = endpoint

            method = st.selectbox(
                f"{name} Method",
                [
                    "POST",
                    "GET",
                ],
                index=(
                    0
                    if config["method"] == "POST"
                    else 1
                ),
                key=f"method_{key}",
            )

            config["method"] = method

            payload_text = st.text_area(
                f"{name} Payload",
                value=json.dumps(
                    config["payload"],
                    indent=2,
                ),
                key=f"payload_{key}",
                height=180,
            )

            try:

                parsed = json.loads(
                    payload_text
                )

                if not isinstance(
                    parsed,
                    dict,
                ):

                    raise ValueError(
                        "Payload must be a JSON object."
                    )

                config["payload"] = parsed

            except Exception as error:

                st.warning(
                    f"Invalid payload for {name}: "
                    f"{error}"
                )


# ============================================================
# 32. MODULE DISPLAY
# ============================================================

def display_module(
    module_name,
    batch_size,
):

    config = MODULES[
        module_name
    ]

    module_key = config[
        "key"
    ]

    st.header(
        module_name
    )

    c1, c2, c3 = st.columns(
        [1, 1, 3]
    )

    with c1:

        if st.button(
            "🔌 Test API",
            key=f"test_{module_key}",
            use_container_width=True,
        ):

            with st.spinner(
                "Testing API connection..."
            ):

                result = test_api_connection(
                    config
                )

            if result["success"]:

                st.success(
                    result["message"]
                )

            else:

                st.error(
                    result["message"]
                )

    with c2:

        if st.button(
            "🔄 Refresh Data",
            key=f"refresh_{module_key}",
            use_container_width=True,
        ):

            refresh_module(
                module_name=module_name,
                batch_size=batch_size,
            )

    with c3:

        st.caption(
            "Data is stored in PostgreSQL. "
            "Use Test API before refreshing."
        )

    if not config["endpoint"]:

        st.info(
            "Configure the API endpoint "
            "to enable synchronization."
        )

    try:

        df = load_records(
            module_key
        )

    except Exception as error:

        st.error(
            f"Unable to load data: {error}"
        )

        return

    if df.empty:

        st.warning(
            "No records available. "
            "Use Refresh Data after confirming "
            "the API connection."
        )

        return

    df = clean_dataframe(
        df
    )

    filtered_df = apply_filters(
        df,
        module_key,
    )

    st.divider()

    display_kpis(
        filtered_df,
        module_key,
    )

    st.divider()

    display_charts(
        filtered_df,
        module_key,
    )

    st.divider()

    st.subheader(
        "Detailed Records"
    )

    st.caption(
        f"Displaying {len(filtered_df):,} "
        f"of {len(df):,} stored records"
    )

    st.dataframe(
        filtered_df,
        use_container_width=True,
        hide_index=True,
        height=550,
    )

    st.divider()

    display_export(
        filtered_df,
        module_key,
    )


# ============================================================
# 33. MAIN APPLICATION
# ============================================================

def main():

    st.title(
        "📊 Maintenance & Material Management"
    )

    st.caption(
        "Tracking WO | Material Overview | "
        "MRP Review | Tracking PR | Tracking PO"
    )

    if not DATABASE_URL:

        st.error(
            "DATABASE_URL is missing. "
            "Configure PostgreSQL in Streamlit Secrets."
        )

        st.stop()

    batch_size = display_sidebar()

    display_api_configuration()

    tabs = st.tabs(
        list(MODULES.keys())
    )

    for tab, module_name in zip(
        tabs,
        MODULES.keys(),
    ):

        with tab:

            display_module(
                module_name=module_name,
                batch_size=batch_size,
            )


# ============================================================
# 34. APPLICATION ENTRY POINT
# ============================================================

if __name__ == "__main__":

    main()
