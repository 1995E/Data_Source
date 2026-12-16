# ============================================================
# MAINTENANCE & MATERIAL MANAGEMENT DASHBOARD
# Streamlit + REST API + PostgreSQL
#
# FIXES:
# 1. Enforce POST for confirmed API endpoints
# 2. Improve HTTP 401 / 403 diagnostics
# 3. Detect SSO redirects and HTML login responses
# 4. Support authorized Bearer or Cookie authentication
# 5. Use confirmed offset/count pagination
# 6. Preserve PostgreSQL data when synchronization fails
# 7. Avoid unnecessary full-table loads for large datasets
# 8. Provide API connection tests
# 9. Support five dashboard modules
#
# DEPENDENCIES:
# pip install streamlit pandas requests sqlalchemy psycopg2-binary openpyxl
#
# STREAMLIT SECRETS:
#
# DATABASE_URL = "postgresql+psycopg2://..."
# API_BASE_URL = "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
# API_AUTH_TYPE = "Bearer"
# API_BEARER_TOKEN = ""
# API_COOKIE = ""
# API_COUNTRY = "Angola"
#
# Authentication types:
# Bearer, Cookie, None
#
# Use only authorized API credentials.
# ============================================================

import io
import json
import hashlib
import logging
import math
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
    text,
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
# 1. STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Maintenance & Material Dashboard",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("maintenance_dashboard")

st.markdown(
    """
    <style>
    .block-container {
        padding-top: 1.5rem;
        max-width: 100%;
    }

    div[data-testid="stMetric"] {
        background: rgba(128,128,128,0.07);
        border: 1px solid rgba(128,128,128,0.15);
        border-radius: 10px;
        padding: 15px;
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
# 2. SECRETS
# ============================================================

def get_secret(name, default=None):
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


DATABASE_URL = get_secret("DATABASE_URL", "")

API_BASE_URL = get_secret(
    "API_BASE_URL",
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net",
).rstrip("/")

API_AUTH_TYPE = str(
    get_secret("API_AUTH_TYPE", "Bearer")
).strip().lower()

API_BEARER_TOKEN = str(
    get_secret("API_BEARER_TOKEN", "")
).strip()

API_COOKIE = str(
    get_secret("API_COOKIE", "")
).strip()

API_COUNTRY = get_secret(
    "API_COUNTRY",
    "Angola",
)

REQUEST_TIMEOUT = 60
MAX_API_PAGES = 2000
MAX_API_RECORDS = 500000
DEFAULT_BATCH_SIZE = 100

# Limit displayed database rows for responsiveness.
DISPLAY_PAGE_SIZE = 500


# ============================================================
# 3. API EXCEPTIONS
# ============================================================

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


# ============================================================
# 4. CONFIRMED API PAYLOAD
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
# 5. MODULE CONFIGURATION
# ============================================================

MODULES = {
    "Tracking WO": {
        "key": "tracking_wo",
        "endpoint": "/api/v1/wo/tracking-for-wo",
        "method": "POST",
        "method_locked": True,
        "payload": default_payload(),
    },

    "Material Overview": {
        "key": "material_overview",
        "endpoint": "/api/v1/material/availability-on-stock",
        "method": "POST",
        "method_locked": True,
        "payload": default_payload(),
    },

    "MRP Review": {
        "key": "mrp_review",
        "endpoint": "/api/v1/mrp/list",
        "method": "POST",
        "method_locked": True,
        "payload": default_payload(),
    },

    "Tracking PR": {
        "key": "tracking_pr",
        "endpoint": "",
        "method": "POST",
        "method_locked": False,
        "payload": default_payload(),
    },

    "Tracking PO": {
        "key": "tracking_po",
        "endpoint": "",
        "method": "POST",
        "method_locked": False,
        "payload": default_payload(),
    },
}


# ============================================================
# 6. AUTHENTICATION
# ============================================================

def build_headers():

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    if API_AUTH_TYPE == "bearer":

        if not API_BEARER_TOKEN:
            raise APIAuthenticationError(
                "Bearer authentication is selected, but "
                "API_BEARER_TOKEN is missing from secrets."
            )

        token = API_BEARER_TOKEN

        if token.lower().startswith("bearer "):
            token = token[7:].strip()

        headers["Authorization"] = f"Bearer {token}"

    elif API_AUTH_TYPE == "cookie":

        if not API_COOKIE:
            raise APIAuthenticationError(
                "Cookie authentication is selected, but "
                "API_COOKIE is missing from secrets."
            )

        headers["Cookie"] = API_COOKIE

    elif API_AUTH_TYPE == "none":
        pass

    else:
        raise APIAuthenticationError(
            "Invalid API_AUTH_TYPE. "
            "Use Bearer, Cookie, or None."
        )

    return headers


def authentication_status():

    if API_AUTH_TYPE == "bearer":
        return bool(API_BEARER_TOKEN)

    if API_AUTH_TYPE == "cookie":
        return bool(API_COOKIE)

    return API_AUTH_TYPE == "none"


# ============================================================
# 7. HTTP SESSION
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

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    return session


# ============================================================
# 8. API REQUEST
# ============================================================

def api_request(
    endpoint,
    method="POST",
    payload=None,
):

    if not endpoint:
        raise APIError(
            "API endpoint is not configured."
        )

    if not endpoint.startswith("/"):
        endpoint = "/" + endpoint

    url = API_BASE_URL + endpoint

    method = method.upper()

    if method not in ("GET", "POST"):
        raise APIError(
            f"Unsupported HTTP method: {method}"
        )

    headers = build_headers()

    kwargs = {
        "headers": headers,
        "timeout": REQUEST_TIMEOUT,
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
            "API request timed out after "
            f"{REQUEST_TIMEOUT} seconds."
        ) from exc

    except requests.exceptions.ConnectionError as exc:

        raise APIConnectionError(
            "Unable to connect to the API. "
            "Check DNS, firewall, VPN, and corporate "
            "network access from the Streamlit server."
        ) from exc

    except requests.exceptions.RequestException as exc:

        raise APIConnectionError(
            f"API connection failed: {type(exc).__name__}"
        ) from exc

    status = response.status_code

    if status in (301, 302, 303, 307, 308):

        raise APIAuthenticationError(
            f"HTTP {status}: The API returned a redirect. "
            "This may indicate an SSO authentication flow. "
            "Streamlit cannot automatically inherit your "
            "browser login session."
        )

    if status == 401:

        raise APIAuthenticationError(
            "HTTP 401 Unauthorized. "
            "The API did not accept the configured credentials. "
            "Verify the token or session authentication method."
        )

    if status == 403:

        raise APIPermissionError(
            "HTTP 403 Forbidden. "
            "The request was rejected by the API or gateway. "
            "Possible causes include insufficient permissions, "
            "invalid authentication context, network restrictions, "
            "or a gateway security policy. "
            "Confirm authorized API access with your IT/API team."
        )

    if status == 405:

        raise APIError(
            "HTTP 405 Method Not Allowed. "
            f"The endpoint rejected {method}. "
            "The confirmed WO, Material, and MRP endpoints "
            "must use POST."
        )

    if status == 404:

        raise APIError(
            "HTTP 404 Not Found. "
            "Check the API endpoint."
        )

    if status == 429:

        raise APIError(
            "HTTP 429 Too Many Requests. "
            "Reduce the API batch size or request frequency."
        )

    if status >= 400:

        raise APIError(
            f"HTTP {status}. "
            "The API rejected the request. "
            "Check the endpoint, payload, and permissions."
        )

    content_type = response.headers.get(
        "Content-Type",
        "",
    ).lower()

    if "text/html" in content_type:

        raise APIAuthenticationError(
            "The API returned HTML instead of JSON. "
            "This may be an SSO login page or gateway response."
        )

    try:
        return response.json()

    except ValueError as exc:

        raise APIResponseError(
            "The API returned a non-JSON response."
        ) from exc


# ============================================================
# 9. API RESPONSE PARSING
# ============================================================

def extract_records(response):

    if isinstance(response, list):
        return response

    if not isinstance(response, dict):
        raise APIResponseError(
            "Unsupported API response format."
        )

    keys = [
        "content",
        "items",
        "records",
        "results",
        "rows",
        "data",
        "list",
    ]

    for key in keys:

        value = response.get(key)

        if isinstance(value, list):
            return value

        if isinstance(value, dict):

            try:
                return extract_records(value)

            except APIResponseError:
                continue

    raise APIResponseError(
        "Could not locate the records array. "
        "Inspect the API Response JSON and update "
        "extract_records() to match its structure."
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

    for key in ["data", "pagination", "page"]:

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

    for key in ["data", "pagination", "page"]:

        nested = response.get(key)

        if isinstance(nested, dict):

            if is_last_page(nested):
                return True

    return False


# ============================================================
# 10. TEST API CONNECTION
# ============================================================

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
        "success": True,
        "records": len(records),
        "total": get_total_records(response),
    }


# ============================================================
# 11. API PAGINATION
# ============================================================

def fetch_all_records(
    config,
    batch_size=100,
    progress_callback=None,
):

    base_payload = default_payload()

    base_payload.update(
        config.get("payload", {})
    )

    all_records = []
    offset = 0
    seen_pages = set()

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
                "The API may be ignoring the offset parameter."
            )

        seen_pages.add(page_hash)

        all_records.extend(records)

        total = get_total_records(response)

        if progress_callback:
            progress_callback(
                len(all_records),
                total,
            )

        if len(all_records) > MAX_API_RECORDS:
            raise APIError(
                "Maximum record limit exceeded."
            )

        if is_last_page(response):
            break

        if total is not None and len(all_records) >= total:
            break

        if len(records) < batch_size:
            break

        offset += batch_size

    else:
        raise APIError(
            "Maximum pagination limit reached."
        )

    return all_records


# ============================================================
# 12. POSTGRESQL DATABASE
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


@st.cache_resource
def get_database():

    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is missing from Streamlit Secrets."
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


# ============================================================
# 13. SAVE RECORDS
# ============================================================

def normalize_record(record):

    if not isinstance(record, dict):
        return {"value": record}

    return json.loads(
        json.dumps(record, default=str)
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


def save_records(module, records):

    engine, SessionLocal = get_database()

    now = datetime.now(timezone.utc)

    prepared = {}

    for record in records:

        normalized = normalize_record(record)

        record_hash = create_record_hash(normalized)

        prepared[record_hash] = {
            "module": module,
            "record_hash": record_hash,
            "data": normalized,
            "updated_at": now,
        }

    values = list(prepared.values())

    # Atomic transaction:
    # If insertion fails, previous data is restored by rollback.

    with SessionLocal.begin() as session:

        session.execute(
            delete(DataRecord).where(
                DataRecord.module == module
            )
        )

        for start in range(0, len(values), 500):

            batch = values[start:start + 500]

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

    load_records_page.clear()
    get_database_statistics.clear()

    return len(values)


# ============================================================
# 14. DATABASE STATISTICS
# ============================================================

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


# ============================================================
# 15. DATABASE-SIDE PAGINATION
# ============================================================

@st.cache_data(ttl=120, show_spinner=False)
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

    df = pd.json_normalize(
        records,
        sep="_",
    )

    return df, total


# ============================================================
# 16. DATAFRAME UTILITIES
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


def numeric_series(df, candidates):

    column = find_column(df, candidates)

    if column is None:
        return pd.Series(
            0.0,
            index=df.index,
        )

    series = df[column]

    if pd.api.types.is_numeric_dtype(series):
        return pd.to_numeric(
            series,
            errors="coerce",
        ).fillna(0)

    text_values = series.astype(str).str.strip()

    comma_decimal = (
        text_values.str.contains(",", regex=False)
        & ~text_values.str.contains(".", regex=False)
    )

    text_values.loc[comma_decimal] = (
        text_values.loc[comma_decimal]
        .str.replace(",", ".", regex=False)
    )

    return pd.to_numeric(
        text_values,
        errors="coerce",
    ).fillna(0)


# ============================================================
# 17. FILTERS
# ============================================================

def apply_filters(df, module_key):

    if df.empty:
        return df

    filtered = df.copy()

    search = st.text_input(
        "Search displayed records",
        key=f"search_{module_key}",
        placeholder="WO, material, plant, status...",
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

    with st.expander("Advanced Filters"):

        used_columns = set()

        for candidates in preferred_filters:

            column = find_column(filtered, candidates)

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


# ============================================================
# 18. KPI DASHBOARD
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
            "Displayed WO Operations",
            f"{len(df):,}",
        )

        if wo_col:

            c2.metric(
                "Unique WO in Page",
                f"{df[wo_col].nunique():,}",
            )

        else:

            c2.metric(
                "Unique WO in Page",
                "N/A",
            )

        if priority_col:

            priority_3 = (
                df[priority_col]
                .astype(str)
                .str.strip()
                .eq("3")
                .sum()
            )

            c3.metric(
                "Priority 3 in Page",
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
            "Displayed Records",
            f"{len(df):,}",
        )

        c2.metric(
            "Unique Materials in Page",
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
                "Dead Stock in Page",
                f"{status.eq('dead').sum():,}",
            )

            c4.metric(
                "Slow Stock in Page",
                f"{status.eq('slow').sum():,}",
            )

    elif module_key == "mrp_review":

        qty = numeric_series(
            df,
            ["qty", "quantity"],
        )

        price = numeric_series(
            df,
            ["plannedOrderPrice", "orderPrice"],
        )

        c1, c2, c3 = st.columns(3)

        c1.metric(
            "Displayed MRP Records",
            f"{len(df):,}",
        )

        c2.metric(
            "Planned Quantity in Page",
            f"{qty.sum():,.0f}",
        )

        c3.metric(
            "Planned Value in Page",
            f"{price.sum():,.2f}",
        )

    else:

        st.metric(
            "Displayed Records",
            f"{len(df):,}",
        )


# ============================================================
# 19. CHARTS
# ============================================================

def display_charts(df, module_key):

    if df.empty:
        return

    st.subheader("Analysis of Displayed Records")

    if module_key == "tracking_wo":

        site_col = find_column(
            df,
            ["woSite", "site", "plant"],
        )

        status_col = find_column(
            df,
            ["systemStatus"],
        )

        c1, c2 = st.columns(2)

        if site_col:

            with c1:
                st.markdown("**WO by Site**")

                st.bar_chart(
                    df[site_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

        if status_col:

            with c2:
                st.markdown("**System Status**")

                st.bar_chart(
                    df[status_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

    elif module_key == "material_overview":

        plant_col = find_column(
            df,
            ["plant", "plantName"],
        )

        fasd_col = find_column(
            df,
            ["fasd"],
        )

        c1, c2 = st.columns(2)

        if plant_col:

            with c1:
                st.markdown("**Records by Plant**")

                st.bar_chart(
                    df[plant_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

        if fasd_col:

            with c2:
                st.markdown("**FASD Distribution**")

                st.bar_chart(
                    df[fasd_col]
                    .fillna("Unknown")
                    .value_counts()
                )

    elif module_key == "mrp_review":

        recommendation_col = find_column(
            df,
            ["recommendation"],
        )

        if recommendation_col:

            st.markdown("**MRP Recommendations**")

            st.bar_chart(
                df[recommendation_col]
                .fillna("Unknown")
                .value_counts()
                .head(15)
            )


# ============================================================
# 20. EXPORT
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
                range(0, len(df), max_rows)
            ):

                chunk = df.iloc[
                    start:start + max_rows
                ]

                chunk.to_excel(
                    writer,
                    sheet_name=f"Data_{index + 1}",
                    index=False,
                )

    return output.getvalue()


def display_export(df, module_key):

    if df.empty:
        return

    st.subheader("Export Displayed Records")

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

        st.download_button(
            "Download Excel",
            data=dataframe_to_excel(df),
            file_name=f"{module_key}.xlsx",
            mime=(
                "application/vnd.openxmlformats-"
                "officedocument.spreadsheetml.sheet"
            ),
            use_container_width=True,
        )


# ============================================================
# 21. API SYNCHRONIZATION
# ============================================================

def refresh_module(module_name, batch_size):

    config = MODULES[module_name]

    module_key = config["key"]

    if not config["endpoint"]:

        st.warning(
            "The API endpoint is not configured."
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

            progress.progress(ratio)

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

            records = fetch_all_records(
                config=config,
                batch_size=batch_size,
                progress_callback=update_progress,
            )

            saved = save_records(
                module=module_key,
                records=records,
            )

        progress.progress(1.0)

        status.success(
            f"Synchronization completed. "
            f"{saved:,} records saved."
        )

    except APIPermissionError as error:

        progress.empty()

        status.error(str(error))

        st.warning(
            "The API returned HTTP 403. "
            "Confirm the request uses POST, then verify "
            "your authentication method, permissions, "
            "and network access with the API administrator."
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


# ============================================================
# 22. SIDEBAR
# ============================================================

def display_sidebar():

    st.sidebar.title("⚙️ Dashboard Settings")

    st.sidebar.markdown(
        f"**Country:** {API_COUNTRY}"
    )

    st.sidebar.markdown(
        f"**Authentication:** {API_AUTH_TYPE.title()}"
    )

    if authentication_status():

        st.sidebar.success(
            "Authentication settings configured."
        )

    else:

        st.sidebar.warning(
            "Authentication credentials are missing."
        )

    st.sidebar.caption(
        "Configured credentials do not guarantee "
        "that the API will authorize requests."
    )

    st.sidebar.divider()

    st.sidebar.subheader("API Synchronization")

    batch_size = st.sidebar.selectbox(
        "Records per API request",
        [25, 50, 100, 250, 500],
        index=2,
    )

    st.sidebar.divider()

    st.sidebar.subheader("PostgreSQL Database")

    try:

        stats = get_database_statistics()

        for name, config in MODULES.items():

            key = config["key"]

            count = stats.get(
                key,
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


# ============================================================
# 23. ADVANCED API CONFIGURATION
# ============================================================

def display_api_configuration():

    with st.sidebar.expander(
        "Advanced API Configuration",
        expanded=False,
    ):

        st.caption(
            "The three confirmed endpoints use POST. "
            "Their HTTP method cannot be changed."
        )

        for name, config in MODULES.items():

            key = config["key"]

            endpoint = st.text_input(
                f"{name} Endpoint",
                value=config["endpoint"],
                key=f"endpoint_{key}",
            )

            config["endpoint"] = endpoint.strip()

            if config["method_locked"]:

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

                if "currentFilters" in parsed:

                    if not isinstance(
                        parsed["currentFilters"],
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


# ============================================================
# 24. MODULE DISPLAY
# ============================================================

def display_module(module_name, batch_size):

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
            "HTTP Method: "
            f"{config['method']} | "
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
                f"Returned {result['records']} test record(s)."
            )

            if result["total"] is not None:

                st.info(
                    f"API total: {result['total']:,}"
                )

        except Exception as error:

            st.error(str(error))

    if refresh_clicked:

        refresh_module(
            module_name,
            batch_size,
        )

    if not config["endpoint"]:

        st.info(
            "Configure this module's API endpoint "
            "to enable synchronization."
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
        "Filters, KPIs, charts, and exports below "
        "apply to the currently loaded database page."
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

    st.subheader("Detailed Records")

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
# 25. MAIN APPLICATION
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
                module_name,
                batch_size,
            )


# ============================================================
# 26. APPLICATION ENTRY POINT
# ============================================================

if __name__ == "__main__":
    main()
