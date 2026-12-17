import io
import json
import os
import re
import time
import hashlib
from datetime import datetime, timezone
from urllib.parse import urlparse

import pandas as pd
import requests
import streamlit as st

from sqlalchemy import (
    create_engine,
    text,
    inspect,
)
from sqlalchemy.engine import URL
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ============================================================
# 1. STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Material Price & Valuation API",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.title("📦 Material Overview per Price and Valuation Type")

st.caption(
    "API extraction | Excel processing | PostgreSQL storage"
)


# ============================================================
# 2. APPLICATION CONSTANTS
# ============================================================

DEFAULT_API_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
    "/api/v1/material/availability-on-stock/export"
    "?country=Angola"
)

TABLE_NAME = "material_price_valuation"

HISTORY_TABLE = "material_price_extraction_history"

REQUEST_TIMEOUT = (30, 300)

MAX_RESPONSE_MB = 250

CHUNK_SIZE = 1024 * 1024

# These column titles are visible in the captured payload.
# The API may support additional columns.
DEFAULT_COLUMNS = [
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
    "Price Controller",
]

# This is an editable starting payload, not a verified
# reproduction of the full browser request.
DEFAULT_PAYLOAD = {
    "columnTitlesToExport": DEFAULT_COLUMNS,
    "currentFilters": [],
    "materialPrice": True,
}


# ============================================================
# 3. SESSION STATE
# ============================================================

SESSION_DEFAULTS = {
    "data": None,
    "excel_bytes": None,
    "filename": None,
    "last_extraction": None,
    "last_payload": None,
    "extraction_id": None,
}

for key, value in SESSION_DEFAULTS.items():
    if key not in st.session_state:
        st.session_state[key] = value


# ============================================================
# 4. SECRETS
# ============================================================

def get_secret(name, default=""):
    try:
        return st.secrets.get(name, default)
    except Exception:
        return os.environ.get(name, default)


DATABASE_URL = get_secret("DATABASE_URL")

SAVED_TOKEN = get_secret("API_BEARER_TOKEN")

SAVED_API_URL = get_secret(
    "MATERIAL_PRICE_API_URL",
    DEFAULT_API_URL,
)


# ============================================================
# 5. DATABASE CONNECTION
# ============================================================

@st.cache_resource(show_spinner=False)
def get_engine(database_url):

    if not database_url:
        return None

    engine = create_engine(
        database_url,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_size=3,
        max_overflow=2,
        connect_args={
            "connect_timeout": 15,
        },
    )

    return engine


def initialize_database(engine):

    if engine is None:
        return

    with engine.begin() as conn:

        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS
                {HISTORY_TABLE} (

                    extraction_id VARCHAR(64)
                        PRIMARY KEY,

                    extraction_time TIMESTAMPTZ,

                    record_count BIGINT,

                    column_count INTEGER,

                    file_size_bytes BIGINT,

                    status VARCHAR(30),

                    source_endpoint TEXT

                )
                """
            )
        )


def normalize_column_name(column):

    value = str(column).strip().lower()

    value = re.sub(
        r"[^a-z0-9]+",
        "_",
        value,
    )

    value = value.strip("_")

    return value or "unnamed_column"


def normalize_dataframe(df):

    df = df.copy()

    new_columns = []

    used = set()

    for column in df.columns:

        base = normalize_column_name(column)

        candidate = base

        counter = 2

        while candidate in used:

            candidate = f"{base}_{counter}"

            counter += 1

        used.add(candidate)

        new_columns.append(candidate)

    df.columns = new_columns

    return df


def prepare_database_dataframe(df, extraction_id):

    result = normalize_dataframe(df)

    # Preserve material identifiers and mixed-format
    # valuation fields as text.
    for column in result.columns:

        result[column] = result[column].astype(
            "string"
        )

        result[column] = result[column].replace(
            {
                "": pd.NA,
                "nan": pd.NA,
                "None": pd.NA,
            }
        )

    result["extraction_id"] = extraction_id

    result["extraction_time"] = datetime.now(
        timezone.utc
    )

    return result


def save_to_postgresql(
    engine,
    df,
    extraction_id,
    endpoint,
    file_size,
    replace_existing=True,
):

    if engine is None:
        raise ValueError(
            "PostgreSQL is not configured."
        )

    db_df = prepare_database_dataframe(
        df,
        extraction_id,
    )

    initialize_database(engine)

    # Use a staging table so the existing snapshot is
    # not deleted before the new dataset is uploaded.
    staging_table = (
        f"material_price_stage_{extraction_id[:12]}"
    )

    db_df.to_sql(
        staging_table,
        engine,
        if_exists="fail",
        index=False,
        chunksize=1000,
        method="multi",
    )

    try:

        with engine.begin() as conn:

            inspector = inspect(conn)

            target_exists = inspector.has_table(
                TABLE_NAME
            )

            if replace_existing or not target_exists:

                conn.execute(
                    text(
                        f'DROP TABLE IF EXISTS "{TABLE_NAME}"'
                    )
                )

                conn.execute(
                    text(
                        f'ALTER TABLE "{staging_table}" '
                        f'RENAME TO "{TABLE_NAME}"'
                    )
                )

            else:

                # Append mode requires compatible schemas.
                existing_columns = {
                    col["name"]
                    for col in inspector.get_columns(
                        TABLE_NAME
                    )
                }

                incoming_columns = set(
                    db_df.columns
                )

                if existing_columns != incoming_columns:

                    raise ValueError(
                        "The new dataset has different "
                        "columns from the existing table. "
                        "Use Replace snapshot instead."
                    )

                column_list = ", ".join(
                    f'"{col}"'
                    for col in db_df.columns
                )

                conn.execute(
                    text(
                        f'INSERT INTO "{TABLE_NAME}" '
                        f'({column_list}) '
                        f'SELECT {column_list} '
                        f'FROM "{staging_table}"'
                    )
                )

                conn.execute(
                    text(
                        f'DROP TABLE "{staging_table}"'
                    )
                )

            conn.execute(
                text(
                    f"""
                    INSERT INTO {HISTORY_TABLE} (

                        extraction_id,
                        extraction_time,
                        record_count,
                        column_count,
                        file_size_bytes,
                        status,
                        source_endpoint

                    )

                    VALUES (

                        :extraction_id,
                        :extraction_time,
                        :record_count,
                        :column_count,
                        :file_size_bytes,
                        :status,
                        :source_endpoint

                    )

                    ON CONFLICT (extraction_id)
                    DO UPDATE SET

                        extraction_time =
                            EXCLUDED.extraction_time,

                        record_count =
                            EXCLUDED.record_count,

                        column_count =
                            EXCLUDED.column_count,

                        file_size_bytes =
                            EXCLUDED.file_size_bytes,

                        status =
                            EXCLUDED.status,

                        source_endpoint =
                            EXCLUDED.source_endpoint
                    """
                ),
                {
                    "extraction_id": extraction_id,
                    "extraction_time": datetime.now(
                        timezone.utc
                    ),
                    "record_count": len(df),
                    "column_count": len(df.columns),
                    "file_size_bytes": file_size,
                    "status": "SUCCESS",
                    "source_endpoint": endpoint,
                },
            )

    finally:

        # Remove staging data if a transaction fails.
        with engine.begin() as conn:

            conn.execute(
                text(
                    f'DROP TABLE IF EXISTS "{staging_table}"'
                )
            )


def load_from_postgresql(engine, limit=50000):

    if engine is None:
        return None

    inspector = inspect(engine)

    if not inspector.has_table(TABLE_NAME):
        return None

    query = text(
        f"""
        SELECT *
        FROM "{TABLE_NAME}"
        LIMIT :limit
        """
    )

    return pd.read_sql(
        query,
        engine,
        params={"limit": limit},
    )


def load_extraction_history(engine):

    if engine is None:
        return pd.DataFrame()

    initialize_database(engine)

    return pd.read_sql(
        text(
            f"""
            SELECT *
            FROM {HISTORY_TABLE}
            ORDER BY extraction_time DESC
            LIMIT 100
            """
        ),
        engine,
    )


# ============================================================
# 6. API SESSION
# ============================================================

def create_api_session():

    session = requests.Session()

    retry = Retry(
        total=3,
        connect=3,
        read=0,
        backoff_factor=1,
        status_forcelist=[
            429,
            502,
            503,
            504,
        ],
        allowed_methods=[
            "GET",
        ],
    )

    adapter = HTTPAdapter(
        max_retries=retry
    )

    session.mount(
        "https://",
        adapter,
    )

    session.mount(
        "http://",
        adapter,
    )

    return session


# ============================================================
# 7. API EXTRACTION
# ============================================================

def validate_endpoint(url):

    parsed = urlparse(url)

    if parsed.scheme != "https":
        raise ValueError(
            "The API endpoint must use HTTPS."
        )

    if not parsed.netloc:
        raise ValueError(
            "Invalid API endpoint."
        )

    # Prevent accidental credential transmission
    # to an unrelated host.
    expected_host = (
        "azrpscefappgwweb.scef.iasp.tgscloud.net"
    )

    if parsed.hostname != expected_host:

        raise ValueError(
            "Unexpected API hostname. "
            "Verify the endpoint before continuing."
        )


def download_excel(
    api_url,
    token,
    payload,
    extra_headers=None,
):

    validate_endpoint(api_url)

    headers = {
        "Accept": (
            "application/vnd.openxmlformats-"
            "officedocument.spreadsheetml.sheet"
        ),
        "Content-Type": "application/json",
    }

    if token:

        token = token.strip()

        if token.lower().startswith("bearer "):
            token = token[7:].strip()

        headers["Authorization"] = (
            f"Bearer {token}"
        )

    if extra_headers:

        # Do not allow a custom header to silently
        # replace the authorization configured above.
        forbidden = {
            "authorization",
            "cookie",
            "host",
            "content-length",
        }

        for key, value in extra_headers.items():

            if key.lower() in forbidden:
                raise ValueError(
                    f"Header '{key}' must not be "
                    "supplied through extra headers."
                )

            headers[key] = str(value)

    session = create_api_session()

    buffer = io.BytesIO()

    total_bytes = 0

    max_bytes = (
        MAX_RESPONSE_MB * 1024 * 1024
    )

    try:

        with session.post(
            api_url,
            json=payload,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            stream=True,
            allow_redirects=False,
        ) as response:

            if 300 <= response.status_code < 400:

                raise ValueError(
                    "The API returned a redirect. "
                    "This may indicate an expired "
                    "authentication session."
                )

            if response.status_code == 401:

                raise ValueError(
                    "HTTP 401: Authentication failed. "
                    "Check the bearer token."
                )

            if response.status_code == 403:

                raise ValueError(
                    "HTTP 403: Access denied. "
                    "Check your API permissions."
                )

            if response.status_code >= 400:

                error_text = response.text[:500]

                raise ValueError(
                    f"API error {response.status_code}: "
                    f"{error_text}"
                )

            content_type = response.headers.get(
                "Content-Type",
                "",
            ).lower()

            if (
                "text/html" in content_type
                or "application/json" in content_type
            ):

                raise ValueError(
                    "The API did not return an Excel "
                    f"file. Content-Type: {content_type}"
                )

            for chunk in response.iter_content(
                chunk_size=CHUNK_SIZE
            ):

                if not chunk:
                    continue

                total_bytes += len(chunk)

                if total_bytes > max_bytes:

                    raise ValueError(
                        "The downloaded file exceeds "
                        f"{MAX_RESPONSE_MB} MB."
                    )

                buffer.write(chunk)

    finally:

        session.close()

    excel_bytes = buffer.getvalue()

    # XLSX files are ZIP containers.
    if not excel_bytes.startswith(b"PK"):

        raise ValueError(
            "The response does not appear to "
            "be an XLSX file."
        )

    return excel_bytes


# ============================================================
# 8. EXCEL PROCESSING
# ============================================================

def read_excel_response(excel_bytes):

    excel_file = pd.ExcelFile(
        io.BytesIO(excel_bytes),
        engine="openpyxl",
    )

    sheets = {}

    for sheet_name in excel_file.sheet_names:

        df = pd.read_excel(
            excel_file,
            sheet_name=sheet_name,
            dtype=str,
        )

        # Remove completely empty rows.
        df = df.dropna(
            how="all"
        )

        # Preserve the sheet name if the workbook
        # contains multiple worksheets.
        if len(excel_file.sheet_names) > 1:

            df.insert(
                0,
                "Source Sheet",
                sheet_name,
            )

        sheets[sheet_name] = df

    if not sheets:

        raise ValueError(
            "No worksheets were found."
        )

    combined_df = pd.concat(
        sheets.values(),
        ignore_index=True,
        sort=False,
    )

    return combined_df, sheets


# ============================================================
# 9. PAYLOAD VALIDATION
# ============================================================

def parse_payload(payload_text):

    try:

        payload = json.loads(
            payload_text
        )

    except json.JSONDecodeError as exc:

        raise ValueError(
            f"Invalid JSON payload: {exc}"
        )

    if not isinstance(payload, dict):

        raise ValueError(
            "The payload must be a JSON object."
        )

    if "currentFilters" not in payload:

        raise ValueError(
            "Missing 'currentFilters'."
        )

    if not isinstance(
        payload["currentFilters"],
        list,
    ):

        raise ValueError(
            "'currentFilters' must be a list."
        )

    if "columnTitlesToExport" not in payload:

        raise ValueError(
            "Missing 'columnTitlesToExport'."
        )

    if not isinstance(
        payload["columnTitlesToExport"],
        list,
    ):

        raise ValueError(
            "'columnTitlesToExport' must be a list."
        )

    if not all(
        isinstance(item, str)
        for item in payload["columnTitlesToExport"]
    ):

        raise ValueError(
            "Export column titles must be strings."
        )

    return payload


# ============================================================
# 10. SIDEBAR
# ============================================================

st.sidebar.header("⚙️ API Configuration")

api_url = st.sidebar.text_input(
    "API Endpoint",
    value=SAVED_API_URL,
)

api_token = st.sidebar.text_input(
    "Bearer Token",
    value=SAVED_TOKEN,
    type="password",
    help=(
        "Leave blank only if the API supports "
        "authentication without a bearer token."
    ),
)

st.sidebar.divider()

st.sidebar.subheader("PostgreSQL")

if DATABASE_URL:

    st.sidebar.success(
        "DATABASE_URL configured"
    )

else:

    st.sidebar.warning(
        "DATABASE_URL not configured"
    )

save_to_db = st.sidebar.checkbox(
    "Save extracted data to PostgreSQL",
    value=bool(DATABASE_URL),
    disabled=not bool(DATABASE_URL),
)

replace_snapshot = st.sidebar.checkbox(
    "Replace previous database snapshot",
    value=True,
    disabled=not save_to_db,
)

st.sidebar.divider()

st.sidebar.info(
    "The browser's full request payload "
    "should be used for accurate extraction."
)


# ============================================================
# 11. DATABASE INITIALIZATION
# ============================================================

engine = None

if DATABASE_URL:

    try:

        engine = get_engine(
            DATABASE_URL
        )

        initialize_database(
            engine
        )

    except Exception as exc:

        st.sidebar.error(
            f"Database connection failed: {exc}"
        )

        engine = None


# ============================================================
# 12. APPLICATION TABS
# ============================================================

tab_api, tab_data, tab_database, tab_history = st.tabs(
    [
        "🔄 API Extraction",
        "📊 Material Price Data",
        "🗄️ PostgreSQL",
        "📋 Extraction History",
    ]
)


# ============================================================
# TAB 1: API EXTRACTION
# ============================================================

with tab_api:

    st.subheader(
        "Extract Material Overview per Price "
        "and Valuation Type"
    )

    st.info(
        "The screenshots confirm the POST endpoint "
        "and XLSX response. The complete request "
        "payload must still be verified."
    )

    st.markdown(
        "### Request Payload"
    )

    payload_text = st.text_area(
        "JSON Payload",
        value=json.dumps(
            DEFAULT_PAYLOAD,
            indent=2,
            ensure_ascii=False,
        ),
        height=350,
        help=(
            "Paste the complete JSON from "
            "Developer Tools > Network > "
            "Payload > View source."
        ),
    )

    st.markdown(
        "### Optional Request Headers"
    )

    extra_headers_text = st.text_area(
        "Additional headers (JSON)",
        value="{}",
        height=100,
        help=(
            "Only add non-sensitive headers "
            "required by the API. "
            "Do not paste cookies or tokens here."
        ),
    )

    col1, col2 = st.columns(2)

    with col1:

        validate_button = st.button(
            "✅ Validate Payload",
            use_container_width=True,
        )

    with col2:

        extract_button = st.button(
            "🚀 Extract Material Prices",
            type="primary",
            use_container_width=True,
        )

    if validate_button:

        try:

            payload = parse_payload(
                payload_text
            )

            st.success(
                "JSON payload is structurally valid."
            )

            st.json(
                {
                    "number_of_columns": len(
                        payload["columnTitlesToExport"]
                    ),
                    "number_of_filters": len(
                        payload["currentFilters"]
                    ),
                    "materialPrice": payload.get(
                        "materialPrice",
                        "Not specified",
                    ),
                }
            )

        except Exception as exc:

            st.error(str(exc))

    if extract_button:

        try:

            payload = parse_payload(
                payload_text
            )

            extra_headers = json.loads(
                extra_headers_text
            )

            if not isinstance(
                extra_headers,
                dict,
            ):

                raise ValueError(
                    "Additional headers must "
                    "be a JSON object."
                )

            start_time = time.time()

            with st.spinner(
                "Downloading material pricing report..."
            ):

                excel_bytes = download_excel(
                    api_url=api_url,
                    token=api_token,
                    payload=payload,
                    extra_headers=extra_headers,
                )

            with st.spinner(
                "Processing Excel workbook..."
            ):

                df, sheets = read_excel_response(
                    excel_bytes
                )

            extraction_id = hashlib.sha256(
                excel_bytes
                + str(time.time_ns()).encode()
            ).hexdigest()

            extraction_time = datetime.now(
                timezone.utc
            )

            filename = (
                "Material_Price_Valuation_"
                + extraction_time.strftime(
                    "%Y%m%d_%H%M%S"
                )
                + ".xlsx"
            )

            st.session_state.data = df

            st.session_state.excel_bytes = (
                excel_bytes
            )

            st.session_state.filename = (
                filename
            )

            st.session_state.last_extraction = (
                extraction_time
            )

            st.session_state.last_payload = (
                payload
            )

            st.session_state.extraction_id = (
                extraction_id
            )

            if save_to_db:

                with st.spinner(
                    "Saving data to PostgreSQL..."
                ):

                    save_to_postgresql(
                        engine=engine,
                        df=df,
                        extraction_id=extraction_id,
                        endpoint=api_url,
                        file_size=len(excel_bytes),
                        replace_existing=replace_snapshot,
                    )

                st.success(
                    "Data saved to PostgreSQL."
                )

            elapsed = round(
                time.time() - start_time,
                2,
            )

            st.success(
                "Material pricing extraction completed."
            )

            metric1, metric2, metric3, metric4 = (
                st.columns(4)
            )

            metric1.metric(
                "Records",
                f"{len(df):,}",
            )

            metric2.metric(
                "Columns",
                len(df.columns),
            )

            metric3.metric(
                "File Size",
                f"{len(excel_bytes) / 1024**2:.2f} MB",
            )

            metric4.metric(
                "Duration",
                f"{elapsed:.1f} sec",
            )

            st.write(
                "Worksheets:",
                ", ".join(sheets.keys()),
            )

        except Exception as exc:

            st.error(
                f"Extraction failed: {exc}"
            )

    if st.session_state.excel_bytes:

        st.divider()

        st.download_button(
            "📥 Download Original Excel",
            data=st.session_state.excel_bytes,
            file_name=st.session_state.filename,
            mime=(
                "application/vnd.openxmlformats-"
                "officedocument.spreadsheetml.sheet"
            ),
            use_container_width=True,
        )


# ============================================================
# TAB 2: MATERIAL PRICE DATA
# ============================================================

with tab_data:

    st.subheader(
        "Material Pricing and Valuation Data"
    )

    df = st.session_state.data

    if df is None:

        st.info(
            "Run an API extraction or load "
            "existing data from PostgreSQL."
        )

    else:

        st.write(
            f"Total records: {len(df):,}"
        )

        st.write(
            f"Total columns: {len(df.columns)}"
        )

        search_text = st.text_input(
            "Search across all columns",
            placeholder=(
                "Enter material number, "
                "plant, manufacturer..."
            ),
        )

        filtered_df = df

        if search_text:

            mask = (
                df.astype(str)
                .apply(
                    lambda col: col.str.contains(
                        search_text,
                        case=False,
                        na=False,
                        regex=False,
                    )
                )
                .any(axis=1)
            )

            filtered_df = df[mask]

        available_columns = list(
            filtered_df.columns
        )

        selected_columns = st.multiselect(
            "Select columns to display",
            options=available_columns,
            default=available_columns,
        )

        if selected_columns:

            display_df = filtered_df[
                selected_columns
            ]

        else:

            display_df = filtered_df

        st.dataframe(
            display_df,
            use_container_width=True,
            hide_index=True,
            height=500,
        )

        st.caption(
            f"Showing {len(display_df):,} records"
        )

        csv_data = display_df.to_csv(
            index=False
        ).encode("utf-8-sig")

        st.download_button(
            "📥 Download Filtered CSV",
            data=csv_data,
            file_name="Material_Price_Filtered.csv",
            mime="text/csv",
        )


# ============================================================
# TAB 3: POSTGRESQL
# ============================================================

with tab_database:

    st.subheader(
        "PostgreSQL Material Price Database"
    )

    if engine is None:

        st.warning(
            "Configure DATABASE_URL in "
            "Streamlit Secrets."
        )

    else:

        st.success(
            "PostgreSQL connection configured."
        )

        load_limit = st.number_input(
            "Maximum records to load",
            min_value=100,
            max_value=500000,
            value=50000,
            step=1000,
        )

        if st.button(
            "📂 Load Stored Material Prices"
        ):

            try:

                with st.spinner(
                    "Loading database records..."
                ):

                    stored_df = load_from_postgresql(
                        engine,
                        limit=int(load_limit),
                    )

                if stored_df is None:

                    st.warning(
                        "No material pricing table "
                        "exists yet."
                    )

                else:

                    st.session_state.data = (
                        stored_df
                    )

                    st.success(
                        f"Loaded {len(stored_df):,} "
                        "records."
                    )

                    st.dataframe(
                        stored_df.head(1000),
                        use_container_width=True,
                        hide_index=True,
                    )

            except Exception as exc:

                st.error(
                    f"Database load failed: {exc}"
                )


# ============================================================
# TAB 4: EXTRACTION HISTORY
# ============================================================

with tab_history:

    st.subheader(
        "Material Price Extraction History"
    )

    if engine is None:

        st.info(
            "Configure PostgreSQL to enable "
            "persistent extraction history."
        )

    else:

        if st.button(
            "🔄 Refresh Extraction History"
        ):

            try:

                history_df = (
                    load_extraction_history(
                        engine
                    )
                )

                if history_df.empty:

                    st.info(
                        "No previous extractions found."
                    )

                else:

                    st.dataframe(
                        history_df,
                        use_container_width=True,
                        hide_index=True,
                    )

            except Exception as exc:

                st.error(
                    f"Unable to load history: {exc}"
                )


# ============================================================
# 13. FOOTER
# ============================================================

st.divider()

st.caption(
    "Material Price & Valuation Integration | "
    "Angola | Streamlit + PostgreSQL"
)
