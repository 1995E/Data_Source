import io
import json
import time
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
    String,
    Text,
    DateTime,
    Integer,
    select,
    delete,
    func,
    Index,
)
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert


# ============================================================
# 1. APPLICATION CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Maintenance & Material Dashboard",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("maintenance_dashboard")


def get_secret(name, default=None):
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


DATABASE_URL = get_secret("DATABASE_URL")

API_BASE_URL = get_secret(
    "API_BASE_URL",
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
).rstrip("/")

API_BEARER_TOKEN = get_secret("API_BEARER_TOKEN", "")
API_COOKIE = get_secret("API_COOKIE", "")

COUNTRY = get_secret("API_COUNTRY", "Angola")

REQUEST_TIMEOUT = 60
MAX_API_PAGES = 2000
MAX_API_RECORDS = 500000
DEFAULT_PAGE_SIZE = 100

# IMPORTANT:
# The request payloads must be checked against the browser's
# Network > Payload tab.
#
# The defaults below are configurable examples.
# They are NOT confirmed API request contracts.


MODULES = {
    "Tracking WO": {
        "key": "tracking_wo",
        "endpoint": "/api/v1/wo/tracking-for-wo",
        "method": "POST",
        "payload": {},
    },

    "Material Overview": {
        "key": "material_overview",
        "endpoint": "/api/v1/material/availability-on-stock",
        "method": "POST",
        "payload": {},
    },

    "MRP Review": {
        "key": "mrp_review",
        "endpoint": "/api/v1/mrp/list",
        "method": "POST",
        "payload": {},
    },

    "Tracking PR": {
        "key": "tracking_pr",
        "endpoint": "",
        "method": "POST",
        "payload": {},
    },

    "Tracking PO": {
        "key": "tracking_po",
        "endpoint": "",
        "method": "POST",
        "payload": {},
    },
}


# ============================================================
# 2. POSTGRESQL DATABASE
# ============================================================

Base = declarative_base()


class DataRecord(Base):
    __tablename__ = "maintenance_records"

    id = Column(Integer, primary_key=True, autoincrement=True)

    module = Column(String(100), nullable=False)

    record_hash = Column(String(64), nullable=False)

    data = Column(JSONB, nullable=False)

    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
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
            "DATABASE_URL is missing from Streamlit secrets."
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
# 3. API CONNECTION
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
        status_forcelist=[429, 502, 503, 504],
        allowed_methods=["GET", "HEAD", "OPTIONS"],
        respect_retry_after_header=True,
    )

    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=10,
        pool_maxsize=10,
    )

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    session.headers.update({
        "Accept": "application/json",
        "Content-Type": "application/json",
    })

    return session


def build_headers():

    headers = {}

    if API_BEARER_TOKEN:
        headers["Authorization"] = (
            f"Bearer {API_BEARER_TOKEN}"
        )

    if API_COOKIE:
        headers["Cookie"] = API_COOKIE

    return headers


def api_request(
    endpoint,
    method="POST",
    payload=None,
    params=None,
):

    if not endpoint:
        raise ValueError("API endpoint is not configured.")

    url = API_BASE_URL + endpoint

    session = get_api_session()

    headers = build_headers()

    method = method.upper()

    request_kwargs = {
        "headers": headers,
        "timeout": REQUEST_TIMEOUT,
    }

    if params is not None:
        request_kwargs["params"] = params

    if method in ("POST", "PUT", "PATCH"):
        request_kwargs["json"] = payload or {}

    response = session.request(
        method,
        url,
        **request_kwargs,
    )

    if response.status_code in (401, 403):
        raise PermissionError(
            "API authentication failed or access is denied. "
            "Check your authorized credentials."
        )

    response.raise_for_status()

    try:
        return response.json()

    except ValueError:
        raise RuntimeError(
            "The API did not return valid JSON. "
            "Check authentication and endpoint configuration."
        )


# ============================================================
# 4. API RESPONSE NORMALIZATION
# ============================================================

def extract_records(response):

    """
    Supports common API response structures:

    [
        {...},
        {...}
    ]

    {
        "data": [...]
    }

    {
        "content": [...]
    }

    {
        "data": {
            "items": [...]
        }
    }
    """

    if isinstance(response, list):
        return response

    if not isinstance(response, dict):
        raise ValueError(
            "Unsupported API response structure."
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
            except ValueError:
                pass

    raise ValueError(
        "Could not locate records in the API response. "
        "Inspect the response JSON and adjust extract_records()."
    )


def get_total_records(response):

    if not isinstance(response, dict):
        return None

    for key in [
        "totalElements",
        "totalRecords",
        "totalCount",
        "total",
        "count",
    ]:

        value = response.get(key)

        if isinstance(value, int) and not isinstance(value, bool):
            return value

    for key in ["data", "pagination", "page"]:

        nested = response.get(key)

        if isinstance(nested, dict):

            result = get_total_records(nested)

            if result is not None:
                return result

    return None


def get_last_page(response):

    if not isinstance(response, dict):
        return None

    if response.get("last") is True:
        return True

    if response.get("hasNext") is False:
        return True

    for key in ["data", "pagination", "page"]:

        nested = response.get(key)

        if isinstance(nested, dict):

            result = get_last_page(nested)

            if result is not None:
                return result

    return None


# ============================================================
# 5. PAGINATION
# ============================================================

def fetch_all_records(
    module_config,
    page_size=100,
    pagination_mode="page",
    page_start=0,
    page_field="page",
    size_field="size",
    progress_callback=None,
):

    """
    Pagination modes:

    page:
        {"page": 0, "size": 100}

    offset:
        {"offset": 0, "limit": 100}

    none:
        Single API request.

    The exact mode must match the source API.
    """

    endpoint = module_config["endpoint"]

    method = module_config["method"]

    base_payload = module_config.get("payload", {})

    all_records = []

    seen_pages = set()

    total_expected = None

    max_pages = (
        1 if pagination_mode == "none"
        else MAX_API_PAGES
    )

    for page_index in range(max_pages):

        payload = dict(base_payload)

        if pagination_mode == "page":

            payload[page_field] = (
                page_start + page_index
            )

            payload[size_field] = page_size

        elif pagination_mode == "offset":

            payload["offset"] = (
                page_index * page_size
            )

            payload["limit"] = page_size

        response = api_request(
            endpoint=endpoint,
            method=method,
            payload=payload,
        )

        records = extract_records(response)

        if not records:
            break

        # Detect repeated pages to avoid infinite loops.
        page_signature = hashlib.sha256(
            json.dumps(
                records,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()

        if page_signature in seen_pages:
            raise RuntimeError(
                "The API returned a repeated page. "
                "Check the pagination configuration."
            )

        seen_pages.add(page_signature)

        all_records.extend(records)

        total_expected = get_total_records(response)

        if progress_callback:
            progress_callback(
                len(all_records),
                total_expected,
            )

        if len(all_records) >= MAX_API_RECORDS:
            raise RuntimeError(
                "Maximum API record limit reached. "
                "Use smaller extraction ranges."
            )

        if pagination_mode == "none":
            break

        if get_last_page(response) is True:
            break

        if (
            total_expected is not None
            and len(all_records) >= total_expected
        ):
            break

        if len(records) < page_size:
            break

    else:
        raise RuntimeError(
            "Maximum page limit reached before pagination "
            "was confirmed complete."
        )

    return all_records


# ============================================================
# 6. DATABASE STORAGE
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


def save_records(
    module,
    records,
    replace_existing=True,
):

    """
    Atomic replacement:
    Existing records remain available if the import fails.

    Exact duplicate JSON records are removed.
    Distinct rows with different JSON content are retained.

    For long-term incremental updates, replace the content
    hash with a stable business key from the source API.
    """

    engine, SessionLocal = get_database()

    prepared = {}

    now = datetime.now(timezone.utc)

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

    batch_size = 500

    with SessionLocal.begin() as session:

        if replace_existing:

            session.execute(
                delete(DataRecord).where(
                    DataRecord.module == module
                )
            )

        for start in range(0, len(values), batch_size):

            batch = values[
                start:start + batch_size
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

    load_records.clear()

    return len(values)


@st.cache_data(ttl=300, show_spinner=False)
def load_records(module):

    engine, SessionLocal = get_database()

    with SessionLocal() as session:

        result = session.execute(
            select(DataRecord.data).where(
                DataRecord.module == module
            )
        ).scalars().all()

    if not result:
        return pd.DataFrame()

    return pd.json_normalize(result, sep="_")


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
# 7. DATA CLEANING
# ============================================================

def clean_dataframe(df):

    if df.empty:
        return df

    df = df.copy()

    # Normalize column labels.
    df.columns = [
        str(column).strip()
        for column in df.columns
    ]

    # Convert nested objects to JSON strings.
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
        str(column).lower().replace(
            " ", ""
        ).replace(
            "_", ""
        ): column
        for column in df.columns
    }

    for candidate in candidates:

        key = candidate.lower().replace(
            " ", ""
        ).replace(
            "_", ""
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

    text = series.astype(str).str.strip()

    # Handles common comma-decimal values.
    comma_decimal = (
        text.str.contains(",", regex=False)
        & ~text.str.contains(".", regex=False)
    )

    text.loc[comma_decimal] = (
        text.loc[comma_decimal]
        .str.replace(",", ".", regex=False)
    )

    return pd.to_numeric(
        text,
        errors="coerce",
    ).fillna(0)


# ============================================================
# 8. FILTERS
# ============================================================

def apply_filters(df, module_key):

    if df.empty:
        return df

    filtered = df.copy()

    st.markdown("### Filters")

    search = st.text_input(
        "Search across all columns",
        key=f"search_{module_key}",
        placeholder="Material number, WO, plant, description...",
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
            available_columns.append(column)

    if available_columns:

        with st.expander(
            "Advanced filters",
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
# 9. KPI DASHBOARDS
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

            dead = (status == "dead").sum()

            slow = (status == "slow").sum()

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
            ["qty", "quantity"],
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
            "Total Planned Quantity",
            f"{qty.sum():,.0f}",
        )

        c3.metric(
            "Total Planned Order Value",
            f"{price.sum():,.2f}",
        )

    else:

        st.metric(
            "Total Records",
            f"{len(df):,}",
        )


# ============================================================
# 10. CHARTS
# ============================================================

def display_charts(df, module_key):

    if df.empty:
        return

    st.markdown("### Analysis")

    if module_key == "tracking_wo":

        plant_col = find_column(
            df,
            ["woSite", "site", "plant"],
        )

        status_col = find_column(
            df,
            ["systemStatus"],
        )

        c1, c2 = st.columns(2)

        if plant_col:

            with c1:

                st.subheader("WO Records by Site")

                chart_data = (
                    df[plant_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

                st.bar_chart(chart_data)

        if status_col:

            with c2:

                st.subheader("System Status")

                chart_data = (
                    df[status_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

                st.bar_chart(chart_data)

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

                st.subheader("Materials by Plant")

                chart_data = (
                    df[plant_col]
                    .fillna("Unknown")
                    .value_counts()
                    .head(15)
                )

                st.bar_chart(chart_data)

        if fasd_col:

            with c2:

                st.subheader("FASD Distribution")

                chart_data = (
                    df[fasd_col]
                    .fillna("Unknown")
                    .value_counts()
                )

                st.bar_chart(chart_data)

    elif module_key == "mrp_review":

        recommendation_col = find_column(
            df,
            ["recommendation"],
        )

        if recommendation_col:

            st.subheader("MRP Recommendations")

            chart_data = (
                df[recommendation_col]
                .fillna("Unknown")
                .value_counts()
                .head(15)
            )

            st.bar_chart(chart_data)


# ============================================================
# 11. EXCEL AND CSV EXPORT
# ============================================================

def dataframe_to_excel(df):

    output = io.BytesIO()

    with pd.ExcelWriter(
        output,
        engine="openpyxl",
    ) as writer:

        # Excel worksheet maximum: 1,048,576 rows.
        # Reserve one row for column headers.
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

                sheet_name = (
                    f"Data_{index + 1}"
                )

                chunk.to_excel(
                    writer,
                    sheet_name=sheet_name,
                    index=False,
                )

    return output.getvalue()


def display_export(df, module_key):

    if df.empty:
        return

    st.markdown("### Export")

    c1, c2 = st.columns(2)

    with c1:

        csv_data = df.to_csv(
            index=False
        ).encode("utf-8-sig")

        st.download_button(
            "Download CSV",
            data=csv_data,
            file_name=f"{module_key}.csv",
            mime="text/csv",
            use_container_width=True,
        )

    with c2:

        if st.button(
            "Prepare Excel Export",
            key=f"prepare_{module_key}",
            use_container_width=True,
        ):

            with st.spinner(
                "Generating Excel file..."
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


# ============================================================
# 12. DATA REFRESH
# ============================================================

def refresh_module(
    module_name,
    page_size,
    pagination_mode,
    page_start,
    page_field,
    size_field,
):

    config = MODULES[module_name]

    module_key = config["key"]

    if not config["endpoint"]:

        st.warning(
            f"The API endpoint for {module_name} "
            "has not been configured."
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
                page_size=page_size,
                pagination_mode=pagination_mode,
                page_start=page_start,
                page_field=page_field,
                size_field=size_field,
                progress_callback=update_progress,
            )

            saved = save_records(
                module=module_key,
                records=records,
                replace_existing=True,
            )

        progress.progress(1.0)

        status.success(
            f"{module_name} refreshed successfully. "
            f"{saved:,} records saved."
        )

        st.session_state.pop(
            f"excel_{module_key}",
            None,
        )

        st.cache_data.clear()

    except Exception as error:

        progress.empty()

        status.error(
            f"Refresh failed: {error}"
        )

        logger.exception(
            "Failed to refresh %s",
            module_name,
        )


# ============================================================
# 13. SIDEBAR
# ============================================================

def display_sidebar():

    st.sidebar.title(
        "⚙️ Configuration"
    )

    st.sidebar.markdown(
        "**Data Source:** Remote REST API"
    )

    st.sidebar.markdown(
        f"**Country:** {COUNTRY}"
    )

    st.sidebar.divider()

    st.sidebar.subheader(
        "API Pagination"
    )

    pagination_mode = st.sidebar.selectbox(
        "Pagination mode",
        ["page", "offset", "none"],
        index=0,
    )

    page_size = st.sidebar.selectbox(
        "Records per request",
        [25, 50, 100, 250, 500],
        index=2,
    )

    page_start = st.sidebar.number_input(
        "Starting page",
        min_value=0,
        max_value=1,
        value=0,
    )

    page_field = st.sidebar.text_input(
        "Page parameter",
        value="page",
    )

    size_field = st.sidebar.text_input(
        "Page size parameter",
        value="size",
    )

    st.sidebar.caption(
        "Match these settings to the actual API "
        "request payload."
    )

    st.sidebar.divider()

    st.sidebar.subheader(
        "Database Status"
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
            f"Database unavailable: {error}"
        )

    return {
        "page_size": page_size,
        "pagination_mode": pagination_mode,
        "page_start": page_start,
        "page_field": page_field,
        "size_field": size_field,
    }


# ============================================================
# 14. MODULE PAGE
# ============================================================

def display_module(
    module_name,
    settings,
):

    config = MODULES[module_name]

    module_key = config["key"]

    st.header(module_name)

    c1, c2 = st.columns(
        [1, 4]
    )

    with c1:

        if st.button(
            "🔄 Refresh Data",
            key=f"refresh_{module_key}",
            use_container_width=True,
        ):

            refresh_module(
                module_name=module_name,
                **settings,
            )

    with c2:

        st.caption(
            "Data is loaded from PostgreSQL. "
            "Use Refresh Data to synchronize with the API."
        )

    if not config["endpoint"]:

        st.info(
            "The endpoint for this module "
            "must be configured before API refresh."
        )

    try:

        df = load_records(module_key)

    except Exception as error:

        st.error(
            f"Could not load stored data: {error}"
        )

        return

    if df.empty:

        st.warning(
            "No data available for this module."
        )

        return

    df = clean_dataframe(df)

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
        f"Showing {len(filtered_df):,} "
        f"of {len(df):,} stored records"
    )

    st.dataframe(
        filtered_df,
        use_container_width=True,
        hide_index=True,
        height=550,
    )

    display_export(
        filtered_df,
        module_key,
    )


# ============================================================
# 15. API PAYLOAD CONFIGURATION
# ============================================================

def display_api_configuration():

    with st.sidebar.expander(
        "Advanced API Configuration",
        expanded=False,
    ):

        st.caption(
            "Use the JSON body from the browser's "
            "Network > Payload tab."
        )

        for name, config in MODULES.items():

            key = config["key"]

            endpoint = st.text_input(
                f"{name} endpoint",
                value=config["endpoint"],
                key=f"endpoint_{key}",
            )

            config["endpoint"] = endpoint

            method = st.selectbox(
                f"{name} method",
                ["POST", "GET"],
                index=(
                    0 if config["method"] == "POST"
                    else 1
                ),
                key=f"method_{key}",
            )

            config["method"] = method

            payload_text = st.text_area(
                f"{name} JSON payload",
                value=json.dumps(
                    config["payload"],
                    indent=2,
                ),
                key=f"payload_{key}",
                height=100,
            )

            try:

                parsed = json.loads(
                    payload_text
                )

                if not isinstance(parsed, dict):
                    raise ValueError(
                        "Payload must be a JSON object."
                    )

                config["payload"] = parsed

            except Exception as error:

                st.warning(
                    f"Invalid payload for {name}: {error}"
                )


# ============================================================
# 16. MAIN APPLICATION
# ============================================================

def main():

    st.title(
        "📊 Maintenance & Material Management"
    )

    st.caption(
        "Work Orders | Material Overview | "
        "MRP | Purchase Requisitions | Purchase Orders"
    )

    if not DATABASE_URL:

        st.error(
            "DATABASE_URL is not configured. "
            "Add a PostgreSQL connection string "
            "to Streamlit secrets."
        )

        st.stop()

    settings = display_sidebar()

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
                settings,
            )


if __name__ == "__main__":
    main()
