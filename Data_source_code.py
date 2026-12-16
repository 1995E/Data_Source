# ================================================================
# MAINTENANCE & MATERIAL MANAGEMENT DASHBOARD
# Streamlit + REST API + PostgreSQL
#
# FEATURES
# ---------------------------------------------------------------
# 1. Bearer token from Streamlit Secrets
# 2. REST API connection testing
# 3. Tracking WO
# 4. Material Overview
# 5. MRP Review
# 6. Tracking PR
# 7. Tracking PO
# 8. Offset/count API pagination
# 9. PostgreSQL data persistence
# 10. Batch synchronization
# 11. Database-side pagination and search
# 12. Dynamic filters
# 13. KPI dashboards and charts
# 14. CSV and Excel exports
# 15. Safe handling of API failures
#
# REQUIREMENTS
# ---------------------------------------------------------------
# pip install streamlit pandas requests sqlalchemy psycopg2-binary openpyxl
#
# STREAMLIT COMMUNITY CLOUD SECRETS
# ---------------------------------------------------------------
#
# DATABASE_URL = "postgresql+psycopg2://USER:PASSWORD@HOST:5432/DB"
#
# API_BASE_URL = "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
#
# API_BEARER_TOKEN = "YOUR_AUTHORIZED_TOKEN"
#
# API_COUNTRY = "Angola"
#
# Optional:
# API_TIMEOUT = 60
#
# SECURITY
# ---------------------------------------------------------------
# Never hardcode API tokens or database passwords.
# Never display API tokens in Streamlit.
# Use only credentials authorized for this API.
# ================================================================


import io
import json
import math
import uuid
import hashlib
import logging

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
    or_,
    cast,
)

from sqlalchemy.orm import (
    declarative_base,
    sessionmaker,
)

from sqlalchemy.dialects.postgresql import (
    JSONB,
    insert as pg_insert,
)


# ================================================================
# 1. STREAMLIT CONFIGURATION
# ================================================================

st.set_page_config(
    page_title="Maintenance & Material Management",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

logging.basicConfig(level=logging.INFO)

logger = logging.getLogger("maintenance_dashboard")


# ================================================================
# 2. APPLICATION STYLING
# ================================================================

st.markdown(
    """
    <style>
    .block-container {
        padding-top: 1.3rem;
        padding-bottom: 2rem;
        max-width: 100%;
    }

    div[data-testid="stMetric"] {
        background-color: rgba(128,128,128,0.07);
        border: 1px solid rgba(128,128,128,0.15);
        border-radius: 10px;
        padding: 14px;
    }

    .stButton button {
        border-radius: 8px;
        font-weight: 600;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# ================================================================
# 3. STREAMLIT SECRETS
# ================================================================

def get_secret(name, default=None):

    try:
        return st.secrets.get(name, default)

    except Exception:
        return default


DATABASE_URL = str(
    get_secret("DATABASE_URL", "")
).strip()

API_BASE_URL = str(
    get_secret(
        "API_BASE_URL",
        "https://azrpscefappgwweb.scef.iasp.tgscloud.net",
    )
).strip().rstrip("/")

API_COUNTRY = str(
    get_secret("API_COUNTRY", "Angola")
)

API_BEARER_TOKEN = str(
    get_secret("API_BEARER_TOKEN", "")
).strip()

try:
    API_TIMEOUT = int(
        get_secret("API_TIMEOUT", 60)
    )
except (TypeError, ValueError):
    API_TIMEOUT = 60

API_TIMEOUT = max(10, min(API_TIMEOUT, 180))

DEFAULT_BATCH_SIZE = 100

MAX_API_PAGES = 2000

MAX_API_RECORDS = 500000

DATABASE_BATCH_SIZE = 500

DISPLAY_PAGE_SIZE = 500


# ================================================================
# 4. CUSTOM EXCEPTIONS
# ================================================================

class APIError(Exception):
    pass


class APIAuthenticationError(APIError):
    pass


class APIPermissionError(APIError):
    pass


class APIConnectionError(APIError):
    pass


class APIResponseError(APIError):
    pass


# ================================================================
# 5. API PAYLOAD
# ================================================================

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


# ================================================================
# 6. API MODULES
# ================================================================

MODULES = {

    "Tracking WO": {
        "key": "tracking_wo",
        "endpoint": "/api/v1/wo/tracking-for-wo",
        "method": "POST",
        "locked": True,
        "payload": default_payload(),
    },

    "Material Overview": {
        "key": "material_overview",
        "endpoint": "/api/v1/material/availability-on-stock",
        "method": "POST",
        "locked": True,
        "payload": default_payload(),
    },

    "MRP Review": {
        "key": "mrp_review",
        "endpoint": "/api/v1/mrp/list",
        "method": "POST",
        "locked": True,
        "payload": default_payload(),
    },

    "Tracking PR": {
        "key": "tracking_pr",
        "endpoint": "",
        "method": "POST",
        "locked": False,
        "payload": default_payload(),
    },

    "Tracking PO": {
        "key": "tracking_po",
        "endpoint": "",
        "method": "POST",
        "locked": False,
        "payload": default_payload(),
    },

}


# ================================================================
# 7. BEARER TOKEN AUTHENTICATION
# ================================================================

def get_bearer_token():

    token = API_BEARER_TOKEN.strip()

    if not token:

        raise APIAuthenticationError(
            "API_BEARER_TOKEN is missing. "
            "Open Streamlit Community Cloud > "
            "App Settings > Secrets and configure "
            "API_BEARER_TOKEN."
        )

    if token.lower().startswith("bearer "):

        token = token[7:].strip()

    if not token:

        raise APIAuthenticationError(
            "API_BEARER_TOKEN is empty."
        )

    return token


def build_headers():

    token = get_bearer_token()

    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def token_configuration_status():

    return bool(API_BEARER_TOKEN.strip())


# ================================================================
# 8. API HTTP SESSION
# ================================================================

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

    session.mount("https://", adapter)

    session.mount("http://", adapter)

    return session


# ================================================================
# 9. ENDPOINT VALIDATION
# ================================================================

def validate_endpoint(endpoint):

    endpoint = str(endpoint).strip()

    if not endpoint:

        raise APIError(
            "API endpoint is not configured."
        )

    if not endpoint.startswith("/api/"):

        raise APIError(
            "API endpoint must start with /api/."
        )

    if "://" in endpoint:

        raise APIError(
            "Enter only the API path."
        )

    return endpoint


# ================================================================
# 10. API REQUEST
# ================================================================

def api_request(
    endpoint,
    method="POST",
    payload=None,
):

    endpoint = validate_endpoint(endpoint)

    method = method.upper()

    if method not in ("POST", "GET"):

        raise APIError(
            f"Unsupported HTTP method: {method}"
        )

    url = API_BASE_URL + endpoint

    headers = build_headers()

    kwargs = {
        "headers": headers,
        "timeout": API_TIMEOUT,
        "allow_redirects": False,
    }

    if method == "POST":

        kwargs["json"] = payload or {}

    else:

        kwargs["params"] = payload or {}

    try:

        response = get_api_session().request(
            method,
            url,
            **kwargs,
        )

    except requests.exceptions.Timeout as exc:

        raise APIConnectionError(
            "API request timed out."
        ) from exc

    except requests.exceptions.ConnectionError as exc:

        raise APIConnectionError(
            "Unable to connect to the API. "
            "Check corporate VPN, firewall, DNS, "
            "and Streamlit hosting network access."
        ) from exc

    except requests.exceptions.RequestException as exc:

        raise APIConnectionError(
            f"API connection failed: {type(exc).__name__}"
        ) from exc

    status = response.status_code

    if status in (301, 302, 303, 307, 308):

        raise APIAuthenticationError(
            f"HTTP {status}: Redirect detected. "
            "The API may require corporate SSO."
        )

    if status == 401:

        raise APIAuthenticationError(
            "HTTP 401 Unauthorized. "
            "The API rejected the Bearer token. "
            "Check whether the token is valid, "
            "expired, or intended for this API."
        )

    if status == 403:

        raise APIPermissionError(
            "HTTP 403 Forbidden. "
            "The API gateway rejected the request. "
            "Verify Bearer token permissions, "
            "API authorization, and network access."
        )

    if status == 404:

        raise APIError(
            "HTTP 404 Not Found. "
            "Verify the API endpoint."
        )

    if status == 405:

        raise APIError(
            "HTTP 405 Method Not Allowed. "
            "Verify the HTTP method."
        )

    if status == 429:

        raise APIError(
            "HTTP 429 Too Many Requests. "
            "Reduce the request frequency."
        )

    if status >= 400:

        raise APIError(
            f"HTTP {status}: API request failed."
        )

    content_type = response.headers.get(
        "Content-Type",
        "",
    ).lower()

    if "text/html" in content_type:

        raise APIAuthenticationError(
            "The API returned HTML instead of JSON. "
            "This may indicate an SSO login page."
        )

    try:

        return response.json()

    except ValueError as exc:

        raise APIResponseError(
            "The API response is not valid JSON."
        ) from exc


# ================================================================
# 11. API RESPONSE PARSING
# ================================================================

def extract_records(response):

    if isinstance(response, list):

        return response

    if not isinstance(response, dict):

        raise APIResponseError(
            "Unsupported API response structure."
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

        value = response.get(key)

        if isinstance(value, list):

            return value

        if isinstance(value, dict):

            try:

                return extract_records(value)

            except APIResponseError:

                continue

    raise APIResponseError(
        "Could not locate records in the API response. "
        "Inspect the Network Response JSON."
    )


def get_total_records(response):

    if not isinstance(response, dict):

        return None

    for key in [
        "totalElements",
        "totalRecords",
        "totalCount",
        "total",
    ]:

        value = response.get(key)

        if isinstance(value, int) and not isinstance(value, bool):

            return value

    for key in [
        "data",
        "pagination",
        "page",
    ]:

        nested = response.get(key)

        if isinstance(nested, dict):

            total = get_total_records(nested)

            if total is not None:

                return total

    return None


def is_last_page(response):

    if not isinstance(response, dict):

        return False

    if response.get("last") is True:

        return True

    if response.get("hasNext") is False:

        return True

    for key in [
        "data",
        "pagination",
        "page",
    ]:

        nested = response.get(key)

        if isinstance(nested, dict):

            if is_last_page(nested):

                return True

    return False


# ================================================================
# 12. DATABASE MODELS
# ================================================================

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


class SyncRecord(Base):

    __tablename__ = "maintenance_sync_staging"

    id = Column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )

    sync_id = Column(
        String(64),
        nullable=False,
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

    __table_args__ = (

        Index(
            "idx_staging_sync",
            "sync_id",
        ),

        Index(
            "idx_staging_module",
            "module",
        ),

    )


# ================================================================
# 13. POSTGRESQL CONNECTION
# ================================================================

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

    Base.metadata.create_all(engine)

    SessionLocal = sessionmaker(
        bind=engine,
        expire_on_commit=False,
    )

    return engine, SessionLocal


# ================================================================
# 14. RECORD NORMALIZATION
# ================================================================

def normalize_record(record):

    if not isinstance(record, dict):

        return {"value": record}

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


# ================================================================
# 15. DATABASE STAGING
# ================================================================

def insert_staging_batch(
    sync_id,
    module,
    records,
):

    if not records:

        return 0

    engine, SessionLocal = get_database()

    prepared = {}

    for record in records:

        normalized = normalize_record(record)

        record_hash = create_record_hash(normalized)

        prepared[record_hash] = {
            "sync_id": sync_id,
            "module": module,
            "record_hash": record_hash,
            "data": normalized,
        }

    values = list(prepared.values())

    with SessionLocal.begin() as session:

        for start in range(
            0,
            len(values),
            DATABASE_BATCH_SIZE,
        ):

            batch = values[
                start:start + DATABASE_BATCH_SIZE
            ]

            session.execute(
                SyncRecord.__table__.insert(),
                batch,
            )

    return len(values)


# ================================================================
# 16. FINALIZE DATABASE SYNCHRONIZATION
# ================================================================

def finalize_sync(sync_id, module):

    engine, SessionLocal = get_database()

    now = datetime.now(timezone.utc)

    with SessionLocal.begin() as session:

        staged_records = session.execute(
            select(
                SyncRecord.record_hash,
                SyncRecord.data,
            ).where(
                SyncRecord.sync_id == sync_id
            )
        ).all()

        unique_records = {}

        for record_hash, data in staged_records:

            unique_records[record_hash] = {
                "module": module,
                "record_hash": record_hash,
                "data": data,
                "updated_at": now,
            }

        values = list(unique_records.values())

        session.execute(
            delete(DataRecord).where(
                DataRecord.module == module
            )
        )

        for start in range(
            0,
            len(values),
            DATABASE_BATCH_SIZE,
        ):

            batch = values[
                start:start + DATABASE_BATCH_SIZE
            ]

            statement = pg_insert(
                DataRecord
            ).values(batch)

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

            session.execute(statement)

        session.execute(
            delete(SyncRecord).where(
                SyncRecord.sync_id == sync_id
            )
        )

    load_records_page.clear()

    get_database_statistics.clear()

    return len(values)


# ================================================================
# 17. CLEANUP STAGING
# ================================================================

def cleanup_staging(sync_id):

    engine, SessionLocal = get_database()

    with SessionLocal.begin() as session:

        session.execute(
            delete(SyncRecord).where(
                SyncRecord.sync_id == sync_id
            )
        )


# ================================================================
# 18. API SYNCHRONIZATION
# ================================================================

def synchronize_module(
    module_name,
    batch_size,
    progress_callback=None,
):

    config = MODULES[module_name]

    module_key = config["key"]

    sync_id = uuid.uuid4().hex

    base_payload = default_payload()

    base_payload.update(
        config.get("payload", {})
    )

    offset = 0

    retrieved = 0

    seen_pages = set()

    try:

        for page_number in range(MAX_API_PAGES):

            payload = dict(base_payload)

            payload["offset"] = offset

            payload["count"] = batch_size

            response = api_request(
                endpoint=config["endpoint"],
                method=config["method"],
                payload=payload,
            )

            records = extract_records(response)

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

                raise APIResponseError(
                    "Repeated API page detected. "
                    "The API may be ignoring the offset."
                )

            seen_pages.add(page_hash)

            insert_staging_batch(
                sync_id=sync_id,
                module=module_key,
                records=records,
            )

            retrieved += len(records)

            total = get_total_records(response)

            if progress_callback:

                progress_callback(
                    retrieved,
                    total,
                )

            if retrieved > MAX_API_RECORDS:

                raise APIError(
                    "Maximum API record limit exceeded."
                )

            if is_last_page(response):

                break

            if total is not None and retrieved >= total:

                break

            if len(records) < batch_size:

                break

            offset += batch_size

        else:

            raise APIError(
                "Maximum API page limit reached."
            )

        saved = finalize_sync(
            sync_id,
            module_key,
        )

        return {
            "retrieved": retrieved,
            "saved": saved,
        }

    except Exception:

        try:

            cleanup_staging(sync_id)

        except Exception:

            logger.exception(
                "Failed to clean staging records."
            )

        raise


# ================================================================
# 19. API CONNECTION TEST
# ================================================================

def test_api_connection(config):

    payload = default_payload()

    payload.update(
        config.get("payload", {})
    )

    payload["offset"] = 0

    payload["count"] = 1

    response = api_request(
        endpoint=config["endpoint"],
        method=config["method"],
        payload=payload,
    )

    records = extract_records(response)

    return {
        "records": len(records),
        "total": get_total_records(response),
    }


# ================================================================
# 20. DATABASE STATISTICS
# ================================================================

@st.cache_data(ttl=60)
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


# ================================================================
# 21. DATABASE PAGINATION
# ================================================================

@st.cache_data(
    ttl=120,
    show_spinner=False,
)
def load_records_page(
    module,
    page=1,
    page_size=500,
):

    engine, SessionLocal = get_database()

    offset = (page - 1) * page_size

    with SessionLocal() as session:

        total = session.execute(
            select(
                func.count(DataRecord.id)
            ).where(
                DataRecord.module == module
            )
        ).scalar_one()

        records = session.execute(
            select(DataRecord.data)
            .where(
                DataRecord.module == module
            )
            .order_by(DataRecord.id)
            .offset(offset)
            .limit(page_size)
        ).scalars().all()

    if not records:

        return pd.DataFrame(), total

    return pd.json_normalize(
        records,
        sep="_",
    ), total


# ================================================================
# 22. DATAFRAME CLEANING
# ================================================================

def clean_dataframe(df):

    if df.empty:

        return df

    df = df.copy()

    df.columns = [
        str(column).strip()
        for column in df.columns
    ]

    for column in df.columns:

        if df[column].map(
            lambda value: isinstance(
                value,
                (dict, list),
            )
        ).any():

            df[column] = df[column].apply(
                lambda value: (
                    json.dumps(
                        value,
                        ensure_ascii=False,
                        default=str,
                    )
                    if isinstance(value, (dict, list))
                    else value
                )
            )

    return df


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
            candidate.lower()
            .replace(" ", "")
            .replace("_", "")
        )

        if key in normalized:

            return normalized[key]

    return None


# ================================================================
# 23. DYNAMIC FILTERS
# ================================================================

def apply_filters(df, module_key):

    if df.empty:

        return df

    filtered = df.copy()

    search = st.text_input(
        "Search displayed records",
        key=f"search_{module_key}",
        placeholder="WO, material, plant, description...",
    )

    if search:

        mask = pd.Series(
            False,
            index=filtered.index,
        )

        for column in filtered.columns:

            mask |= (
                filtered[column]
                .astype(str)
                .str.contains(
                    search,
                    case=False,
                    na=False,
                    regex=False,
                )
            )

        filtered = filtered.loc[mask]

    filter_groups = [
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

    with st.expander("Advanced Filters"):

        used_columns = set()

        for candidates in filter_groups:

            column = find_column(
                filtered,
                candidates,
            )

            if column is None or column in used_columns:

                continue

            used_columns.add(column)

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
                values,
                key=f"{module_key}_{column}",
            )

            if selected:

                filtered = filtered[
                    filtered[column]
                    .astype(str)
                    .isin(selected)
                ]

    return filtered


# ================================================================
# 24. KPI DASHBOARD
# ================================================================

def display_kpis(df, module_key):

    if df.empty:

        return

    c1, c2, c3 = st.columns(3)

    c1.metric(
        "Displayed Records",
        f"{len(df):,}",
    )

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

        c2.metric(
            "Unique Work Orders",
            (
                f"{df[wo_col].nunique():,}"
                if wo_col
                else "N/A"
            ),
        )

        if priority_col:

            priority_count = (
                df[priority_col]
                .astype(str)
                .str.strip()
                .eq("3")
                .sum()
            )

            c3.metric(
                "Priority 3",
                f"{priority_count:,}",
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

        c2.metric(
            "Unique Materials",
            (
                f"{df[material_col].nunique():,}"
                if material_col
                else "N/A"
            ),
        )

        if fasd_col:

            status = (
                df[fasd_col]
                .astype(str)
                .str.lower()
                .str.strip()
            )

            c3.metric(
                "Dead / Slow",
                f"{status.isin(['dead', 'slow']).sum():,}",
            )

    elif module_key == "mrp_review":

        recommendation_col = find_column(
            df,
            ["recommendation"],
        )

        if recommendation_col:

            c2.metric(
                "Recommendations",
                f"{df[recommendation_col].nunique():,}",
            )


# ================================================================
# 25. CHARTS
# ================================================================

def display_charts(df, module_key):

    if df.empty:

        return

    st.subheader(
        "Analysis of Displayed Records"
    )

    chart_columns = {
        "tracking_wo": [
            ["woSite", "site", "plant"],
            ["systemStatus"],
        ],
        "material_overview": [
            ["plant", "plantName"],
            ["fasd"],
        ],
        "mrp_review": [
            ["recommendation"],
            ["plannedOrderStatus"],
        ],
    }

    groups = chart_columns.get(
        module_key,
        [],
    )

    if not groups:

        return

    columns = st.columns(
        len(groups)
    )

    for container, candidates in zip(
        columns,
        groups,
    ):

        column = find_column(
            df,
            candidates,
        )

        if column:

            with container:

                st.markdown(
                    f"**{column} Distribution**"
                )

                st.bar_chart(
                    df[column]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )


# ================================================================
# 26. EXCEL EXPORT
# ================================================================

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
                range(0, len(df), max_rows)
            ):

                df.iloc[
                    start:start + max_rows
                ].to_excel(
                    writer,
                    sheet_name=f"Data_{index + 1}",
                    index=False,
                )

    return output.getvalue()


# ================================================================
# 27. EXPORT BUTTONS
# ================================================================

def display_export(df, module_key):

    if df.empty:

        return

    st.subheader(
        "Export Displayed Records"
    )

    c1, c2 = st.columns(2)

    with c1:

        st.download_button(
            "Download CSV",
            data=df.to_csv(
                index=False
            ).encode("utf-8-sig"),
            file_name=f"{module_key}.csv",
            mime="text/csv",
            use_container_width=True,
        )

    with c2:

        if st.button(
            "Prepare Excel",
            key=f"prepare_excel_{module_key}",
            use_container_width=True,
        ):

            st.session_state[
                f"excel_{module_key}"
            ] = dataframe_to_excel(df)

        excel_data = st.session_state.get(
            f"excel_{module_key}"
        )

        if excel_data:

            st.download_button(
                "Download Excel",
                data=excel_data,
                file_name=f"{module_key}.xlsx",
                mime=(
                    "application/vnd.openxmlformats-"
                    "officedocument.spreadsheetml.sheet"
                ),
                use_container_width=True,
            )


# ================================================================
# 28. REFRESH MODULE
# ================================================================

def refresh_module(
    module_name,
    batch_size,
):

    progress = st.progress(0)

    status = st.empty()

    def update_progress(current, total):

        if total and total > 0:

            progress.progress(
                min(current / total, 1.0)
            )

            status.info(
                f"Retrieved {current:,} of {total:,} records"
            )

        else:

            status.info(
                f"Retrieved {current:,} records"
            )

    try:

        with st.spinner(
            f"Synchronizing {module_name}..."
        ):

            result = synchronize_module(
                module_name,
                batch_size,
                progress_callback=update_progress,
            )

        progress.progress(1.0)

        status.success(
            f"Synchronization completed. "
            f"Retrieved {result['retrieved']:,} records. "
            f"Saved {result['saved']:,} records."
        )

    except APIPermissionError as error:

        progress.empty()

        status.error(str(error))

        st.warning(
            "HTTP 403 indicates an API authorization "
            "or gateway restriction. "
            "Verify your token permissions and "
            "corporate network access."
        )

    except APIAuthenticationError as error:

        progress.empty()

        status.error(str(error))

    except Exception as error:

        progress.empty()

        status.error(
            f"Synchronization failed: {error}"
        )

        logger.exception(
            "Synchronization failed for %s",
            module_name,
        )


# ================================================================
# 29. SIDEBAR
# ================================================================

def display_sidebar():

    st.sidebar.title(
        "⚙️ Dashboard Settings"
    )

    st.sidebar.markdown(
        f"**Country:** {API_COUNTRY}"
    )

    st.sidebar.divider()

    st.sidebar.subheader(
        "API Authentication"
    )

    if token_configuration_status():

        st.sidebar.success(
            "Bearer token configured in Streamlit Secrets."
        )

    else:

        st.sidebar.error(
            "API_BEARER_TOKEN is missing."
        )

    st.sidebar.caption(
        "To update the token, open "
        "Streamlit Community Cloud > "
        "App Settings > Secrets."
    )

    st.sidebar.divider()

    st.sidebar.subheader(
        "API Synchronization"
    )

    batch_size = st.sidebar.selectbox(
        "Records per API request",
        [25, 50, 100, 250, 500],
        index=2,
    )

    st.sidebar.divider()

    st.sidebar.subheader(
        "PostgreSQL Database"
    )

    try:

        stats = get_database_statistics()

        for name, config in MODULES.items():

            count = stats.get(
                config["key"],
                {},
            ).get("records", 0)

            st.sidebar.write(
                f"{name}: {count:,}"
            )

    except Exception as error:

        st.sidebar.error(
            f"Database error: {error}"
        )

    return batch_size


# ================================================================
# 30. ADVANCED API CONFIGURATION
# ================================================================

def display_api_configuration():

    with st.sidebar.expander(
        "Advanced API Configuration",
        expanded=False,
    ):

        st.caption(
            "The confirmed endpoints use POST. "
            "Paste the exact JSON payload from "
            "Developer Tools > Network > Payload."
        )

        for name, config in MODULES.items():

            key = config["key"]

            config["endpoint"] = st.text_input(
                f"{name} Endpoint",
                value=config["endpoint"],
                key=f"endpoint_{key}",
            ).strip()

            if config["locked"]:

                config["method"] = "POST"

                st.text_input(
                    f"{name} HTTP Method",
                    value="POST",
                    disabled=True,
                    key=f"method_{key}",
                )

            else:

                config["method"] = st.selectbox(
                    f"{name} HTTP Method",
                    ["POST", "GET"],
                    key=f"method_{key}",
                )

            payload_text = st.text_area(
                f"{name} JSON Payload",
                value=json.dumps(
                    config["payload"],
                    indent=2,
                ),
                key=f"payload_{key}",
                height=180,
            )

            try:

                parsed = json.loads(payload_text)

                if not isinstance(parsed, dict):

                    raise ValueError(
                        "Payload must be a JSON object."
                    )

                if not isinstance(
                    parsed.get("currentFilters", []),
                    list,
                ):

                    raise ValueError(
                        "currentFilters must be a JSON array."
                    )

                config["payload"] = parsed

            except Exception as error:

                st.warning(
                    f"{name}: Invalid JSON payload. {error}"
                )


# ================================================================
# 31. MODULE DISPLAY
# ================================================================

def display_module(
    module_name,
    batch_size,
):

    config = MODULES[module_name]

    module_key = config["key"]

    st.header(module_name)

    c1, c2, c3 = st.columns([1, 1, 3])

    with c1:

        test_clicked = st.button(
            "🔌 Test API",
            key=f"test_{module_key}",
            use_container_width=True,
            disabled=not bool(config["endpoint"]),
        )

    with c2:

        refresh_clicked = st.button(
            "🔄 Refresh Data",
            key=f"refresh_{module_key}",
            use_container_width=True,
            disabled=not bool(config["endpoint"]),
        )

    with c3:

        st.caption(
            f"HTTP Method: {config['method']} | "
            "Authentication: Bearer Token | "
            "Storage: PostgreSQL"
        )

    if test_clicked:

        try:

            with st.spinner(
                "Testing API connection..."
            ):

                result = test_api_connection(config)

            st.success(
                "API connection successful. "
                f"Returned {result['records']} record(s)."
            )

            if result["total"] is not None:

                st.info(
                    f"API total records: {result['total']:,}"
                )

        except Exception as error:

            st.error(str(error))

    if refresh_clicked:

        refresh_module(
            module_name,
            batch_size,
        )

    try:

        stats = get_database_statistics()

        total = stats.get(
            module_key,
            {},
        ).get("records", 0)

    except Exception as error:

        st.error(
            f"Database error: {error}"
        )

        return

    if total == 0:

        st.warning(
            "No records available. "
            "Test the API connection before refreshing."
        )

        return

    st.metric(
        "Total Stored Records",
        f"{total:,}",
    )

    total_pages = max(
        1,
        math.ceil(total / DISPLAY_PAGE_SIZE),
    )

    page = st.number_input(
        "Database Page",
        min_value=1,
        max_value=total_pages,
        value=1,
        step=1,
        key=f"page_{module_key}",
    )

    try:

        df, total = load_records_page(
            module=module_key,
            page=page,
            page_size=DISPLAY_PAGE_SIZE,
        )

    except Exception as error:

        st.error(
            f"Unable to load records: {error}"
        )

        return

    df = clean_dataframe(df)

    st.caption(
        f"Page {page:,} of {total_pages:,}. "
        "Filters, KPIs, charts, and exports apply "
        "to the displayed database page."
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


# ================================================================
# 32. MAIN APPLICATION
# ================================================================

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
                module_name,
                batch_size,
            )


# ================================================================
# 33. APPLICATION ENTRY POINT
# ================================================================

if __name__ == "__main__":
    main()
