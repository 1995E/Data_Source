import streamlit as st
import pandas as pd
import requests
import io
import json
import time
import hashlib
from datetime import datetime
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ============================================================
# STREAMLIT PAGE CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Angola Material Management",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="expanded"
)

# ============================================================
# CUSTOM CSS
# ============================================================

st.markdown("""
<style>
    .block-container {
        padding-top: 1rem;
        padding-bottom: 2rem;
        max-width: 100%;
    }

    div[data-testid="stMetric"] {
        background-color: rgba(128, 128, 128, 0.08);
        border: 1px solid rgba(128, 128, 128, 0.15);
        border-radius: 10px;
        padding: 15px;
    }

    div[data-testid="stMetricLabel"] {
        font-size: 14px;
        font-weight: 600;
    }

    .main-title {
        font-size: 28px;
        font-weight: 700;
        margin-bottom: 5px;
    }

    .subtitle {
        color: gray;
        font-size: 14px;
        margin-bottom: 20px;
    }
</style>
""", unsafe_allow_html=True)

# ============================================================
# CONFIGURATION
# ============================================================

DEFAULT_BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

API_ENDPOINT = "/api/v1/material/availability-on-stock"


def get_secret(name, default=None):
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


API_BASE_URL = str(
    get_secret("API_BASE_URL", DEFAULT_BASE_URL)
).rstrip("/")

API_COUNTRY = str(
    get_secret("API_COUNTRY", "Angola")
)

DEFAULT_API_TOKEN = str(
    get_secret("API_TOKEN", "") or ""
)

# ============================================================
# SESSION STATE
# ============================================================

DEFAULT_STATE = {
    "material_data": pd.DataFrame(),
    "raw_data": [],
    "last_update": None,
    "api_connected": False,
    "api_error": None,
    "request_count": 0,
    "total_records": 0,
    "download_incomplete": False,
}

for key, value in DEFAULT_STATE.items():
    if key not in st.session_state:
        st.session_state[key] = value


# ============================================================
# API SESSION
# ============================================================

def create_api_session():

    session = requests.Session()

    retry_strategy = Retry(
        total=3,
        connect=3,
        read=2,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["POST"],
        respect_retry_after_header=True
    )

    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=10,
        pool_maxsize=10
    )

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    return session


# ============================================================
# API HEADERS
# ============================================================

def build_headers(token):

    token = token.strip()

    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json"
    }


# ============================================================
# API REQUEST PAYLOAD
# ============================================================

def build_payload(
    country="Angola",
    count=100,
    offset=0,
    filters=None,
    sort_column=None,
    sort_direction=None
):

    return {
        "apiName": None,
        "count": count,
        "country": country,
        "currentFilters": filters or [],
        "offset": offset,
        "sortColumn": sort_column,
        "sortDirection": sort_direction,
        "viewName": None
    }


# ============================================================
# RESPONSE NORMALIZATION
# ============================================================

def extract_records(response_json):

    if isinstance(response_json, list):
        return response_json, None

    if not isinstance(response_json, dict):
        raise ValueError(
            "Unexpected API response format."
        )

    # Common response structures.
    # Adjust these keys if the actual API response differs.

    possible_keys = [
        "data",
        "items",
        "results",
        "records",
        "content",
        "materials",
        "rows",
        "list"
    ]

    records = None

    for key in possible_keys:

        value = response_json.get(key)

        if isinstance(value, list):
            records = value
            break

        if isinstance(value, dict):

            for nested_key in possible_keys:

                nested_value = value.get(nested_key)

                if isinstance(nested_value, list):
                    records = nested_value
                    break

            if records is not None:
                break

    if records is None:
        raise ValueError(
            "Unable to identify material records in API response. "
            f"Top-level keys: {list(response_json.keys())}"
        )

    total = None

    total_keys = [
        "total",
        "totalCount",
        "totalElements",
        "totalRecords",
        "count",
        "recordsTotal"
    ]

    for key in total_keys:

        value = response_json.get(key)

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total = int(value)
            break

        if isinstance(value, str) and value.isdigit():
            total = int(value)
            break

    if total is None:

        for parent_key in ["data", "pagination", "page"]:

            parent = response_json.get(parent_key)

            if isinstance(parent, dict):

                for key in total_keys:

                    value = parent.get(key)

                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        total = int(value)
                        break

                    if isinstance(value, str) and value.isdigit():
                        total = int(value)
                        break

                if total is not None:
                    break

    return records, total


# ============================================================
# FETCH SINGLE PAGE
# ============================================================

def fetch_material_page(
    session,
    token,
    country,
    count,
    offset,
    filters=None
):

    url = f"{API_BASE_URL}{API_ENDPOINT}"

    headers = build_headers(token)

    payload = build_payload(
        country=country,
        count=count,
        offset=offset,
        filters=filters
    )

    response = session.post(
        url,
        headers=headers,
        json=payload,
        timeout=(15, 90)
    )

    if response.status_code == 401:
        raise PermissionError(
            "HTTP 401: Unauthorized. Check your API_TOKEN."
        )

    if response.status_code == 403:
        raise PermissionError(
            "HTTP 403: Access forbidden. Check API permissions "
            "and corporate network restrictions."
        )

    response.raise_for_status()

    try:
        result = response.json()
    except ValueError:
        raise ValueError(
            "The API did not return valid JSON."
        )

    return extract_records(result)


# ============================================================
# FETCH ALL MATERIAL DATA
# ============================================================

def fetch_all_materials(
    token,
    country="Angola",
    page_size=100,
    max_records=200000,
    filters=None,
    progress_callback=None
):

    all_records = []

    offset = 0

    total_records = None

    request_count = 0

    incomplete = False

    session = create_api_session()

    try:

        while offset < max_records:

            remaining = max_records - offset

            current_count = min(
                page_size,
                remaining
            )

            records, total = fetch_material_page(
                session=session,
                token=token,
                country=country,
                count=current_count,
                offset=offset,
                filters=filters
            )

            request_count += 1

            if total is not None:
                total_records = total

            if not records:
                break

            all_records.extend(records)

            offset += len(records)

            if progress_callback:

                progress_callback(
                    len(all_records),
                    total_records,
                    request_count
                )

            if total_records is not None:

                if len(all_records) >= total_records:
                    break

            if len(records) < current_count:
                break

            if offset >= max_records:
                incomplete = (
                    total_records is None
                    or offset < total_records
                )
                break

            time.sleep(0.05)

    finally:
        session.close()

    return {
        "records": all_records,
        "total": total_records,
        "requests": request_count,
        "incomplete": incomplete
    }


# ============================================================
# DATA NORMALIZATION
# ============================================================

def normalize_material_data(records):

    if not records:
        return pd.DataFrame()

    df = pd.json_normalize(
        records,
        sep="_"
    )

    df.columns = [
        str(col).strip()
        for col in df.columns
    ]

    # Map API field names to readable labels.
    # Unknown columns are preserved.

    column_mapping = {
        "materialNumber": "Material N°",
        "materialNo": "Material N°",
        "materialNum": "Material N°",
        "materialDescription": "Material Description",
        "manufacturerName": "Manufacturer Name",
        "manufacturerPartNumber": "Manufacturer P/N",
        "manufacturerPN": "Manufacturer P/N",
        "materialGroup": "Material Group",
        "materialDiscipline": "Material Discipline",
        "unit": "Unit",
        "materialRegime": "Material Regime",
        "criticality": "Criticality",
        "plantCode": "Plant Code",
        "plant": "Plant",
        "criticalPart": "Critical Part",
        "storageBin": "Storage Bin",
        "fasd": "FASD",
        "availabilityStatus": "Availability Status",
        "blockingStatus": "Blocking Status"
    }

    rename_columns = {}

    for col in df.columns:

        if col in column_mapping:
            rename_columns[col] = column_mapping[col]

    df = df.rename(
        columns=rename_columns
    )

    # Prevent duplicate column names after renaming.

    if df.columns.duplicated().any():

        counts = {}
        new_columns = []

        for col in df.columns:

            counts[col] = counts.get(col, 0) + 1

            if counts[col] == 1:
                new_columns.append(col)
            else:
                new_columns.append(
                    f"{col}_{counts[col]}"
                )

        df.columns = new_columns

    return df


# ============================================================
# COLUMN DETECTION
# ============================================================

def find_column(df, candidates):

    if df.empty:
        return None

    normalized = {
        str(col).lower().replace("_", "").replace(" ", ""): col
        for col in df.columns
    }

    for candidate in candidates:

        key = (
            candidate.lower()
            .replace("_", "")
            .replace(" ", "")
        )

        if key in normalized:
            return normalized[key]

    return None


# ============================================================
# EXPORT FUNCTIONS
# ============================================================

def dataframe_to_excel(df):

    output = io.BytesIO()

    with pd.ExcelWriter(
        output,
        engine="openpyxl"
    ) as writer:

        # Excel worksheet maximum: 1,048,576 rows.
        max_rows = 1048575

        if df.empty:

            df.to_excel(
                writer,
                sheet_name="Material Overview",
                index=False
            )

        else:

            for i, start in enumerate(
                range(0, len(df), max_rows)
            ):

                chunk = df.iloc[
                    start:start + max_rows
                ].copy()

                # Excel cannot store nested Python objects directly.

                for col in chunk.columns:

                    chunk[col] = chunk[col].map(
                        lambda value:
                        json.dumps(value, ensure_ascii=False)
                        if isinstance(value, (dict, list))
                        else value
                    )

                sheet_name = (
                    "Material Overview"
                    if i == 0
                    else f"Material Overview {i + 1}"
                )

                chunk.to_excel(
                    writer,
                    sheet_name=sheet_name,
                    index=False
                )

                worksheet = writer.sheets[sheet_name]

                worksheet.freeze_panes = "A2"

                worksheet.auto_filter.ref = (
                    worksheet.dimensions
                )

    return output.getvalue()


def dataframe_to_csv(df):

    export_df = df.copy()

    for col in export_df.columns:

        export_df[col] = export_df[col].map(
            lambda value:
            json.dumps(value, ensure_ascii=False)
            if isinstance(value, (dict, list))
            else value
        )

    return export_df.to_csv(
        index=False
    ).encode("utf-8-sig")


# ============================================================
# SIDEBAR
# ============================================================

with st.sidebar:

    st.title("⚙️ API Configuration")

    st.caption(
        "Angola Material Management"
    )

    st.divider()

    st.subheader("Authentication")

    use_secret_token = st.toggle(
        "Use API_TOKEN from Streamlit Secrets",
        value=True
    )

    if use_secret_token:

        api_token = DEFAULT_API_TOKEN

        if api_token:
            st.success(
                "API_TOKEN loaded from Secrets"
            )
        else:
            st.warning(
                "API_TOKEN not configured in Secrets."
            )

    else:

        api_token = st.text_input(
            "API Bearer Token",
            type="password",
            placeholder="Enter your API token"
        )

    st.divider()

    st.subheader("API Settings")

    country = st.text_input(
        "Country",
        value=API_COUNTRY
    )

    page_size = st.selectbox(
        "Records per API request",
        options=[
            25,
            50,
            100,
            250,
            500,
            1000
        ],
        index=2
    )

    max_records = st.number_input(
        "Maximum records to retrieve",
        min_value=25,
        max_value=1000000,
        value=200000,
        step=1000
    )

    st.caption(
        "Your screenshot shows approximately "
        "195,339 material records."
    )

    st.divider()

    st.subheader("API Filters")

    use_availability_filter = st.checkbox(
        "Apply availability filter to API request",
        value=False
    )

    selected_availability = []

    if use_availability_filter:

        selected_availability = st.multiselect(
            "Availability Status",
            options=[
                "OK",
                "Missing",
                "At stock mini"
            ],
            default=[
                "OK",
                "Missing",
                "At stock mini"
            ]
        )

    # Filter structure inferred from screenshot.
    # Verify exact API filter schema if necessary.

    api_filters = []

    if (
        use_availability_filter
        and selected_availability
    ):

        api_filters = [
            {
                "name": "Availability status",
                "selected": selected_availability,
                "currentlyShown": 100
            }
        ]

    st.divider()

    load_button = st.button(
        "🔄 Load / Refresh API Data",
        type="primary",
        use_container_width=True
    )

    clear_button = st.button(
        "🗑️ Clear Loaded Data",
        use_container_width=True
    )

    if clear_button:

        st.session_state.material_data = pd.DataFrame()
        st.session_state.raw_data = []
        st.session_state.last_update = None
        st.session_state.api_connected = False
        st.session_state.api_error = None
        st.session_state.request_count = 0
        st.session_state.total_records = 0
        st.session_state.download_incomplete = False

        st.rerun()

    st.divider()

    st.subheader("Connection Status")

    if st.session_state.api_connected:

        st.success("Data loaded successfully")

        st.caption(
            f"Last update: "
            f"{st.session_state.last_update}"
        )

        st.caption(
            f"API requests: "
            f"{st.session_state.request_count}"
        )

    else:

        st.info("No API data loaded")


# ============================================================
# HEADER
# ============================================================

st.markdown(
    '<div class="main-title">'
    '📦 Angola Material Management Dashboard'
    '</div>',
    unsafe_allow_html=True
)

st.markdown(
    '<div class="subtitle">'
    'Material Overview | Inventory Monitoring | '
    'Availability Status | Stock Analysis'
    '</div>',
    unsafe_allow_html=True
)


# ============================================================
# API DATA LOADING
# ============================================================

if load_button:

    if not api_token:

        st.error(
            "Please configure API_TOKEN in Streamlit Secrets "
            "or enter a token manually."
        )

    else:

        progress_bar = st.progress(0)

        status_text = st.empty()

        def update_progress(
            loaded,
            total,
            requests
        ):

            if total and total > 0:

                progress = min(
                    loaded / min(total, max_records),
                    1.0
                )

                progress_bar.progress(progress)

                status_text.info(
                    f"Loading materials: "
                    f"{loaded:,} / {total:,} "
                    f"| Requests: {requests}"
                )

            else:

                status_text.info(
                    f"Loaded {loaded:,} records "
                    f"| Requests: {requests}"
                )

        try:

            with st.spinner(
                "Connecting to Material Overview API..."
            ):

                result = fetch_all_materials(
                    token=api_token,
                    country=country,
                    page_size=page_size,
                    max_records=int(max_records),
                    filters=api_filters,
                    progress_callback=update_progress
                )

                df = normalize_material_data(
                    result["records"]
                )

                st.session_state.material_data = df

                st.session_state.raw_data = (
                    result["records"]
                )

                st.session_state.last_update = (
                    datetime.now().strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                )

                st.session_state.api_connected = True

                st.session_state.api_error = None

                st.session_state.request_count = (
                    result["requests"]
                )

                st.session_state.total_records = (
                    result["total"] or len(df)
                )

                st.session_state.download_incomplete = (
                    result["incomplete"]
                )

            progress_bar.progress(1.0)

            status_text.success(
                f"Successfully loaded {len(df):,} records."
            )

            if result["incomplete"]:

                st.warning(
                    "The configured maximum record limit "
                    "was reached. Some records may not "
                    "have been downloaded."
                )

        except requests.exceptions.RequestException as e:

            st.session_state.api_error = (
                type(e).__name__
            )

            st.error(
                "API request failed. Check the token, "
                "endpoint, network access and API availability."
            )

            with st.expander("Technical details"):
                st.code(
                    f"{type(e).__name__}: {str(e)[:500]}"
                )

        except Exception as e:

            st.session_state.api_error = str(e)

            st.error(
                f"Unable to load API data: {e}"
            )


# ============================================================
# NAVIGATION TABS
# ============================================================

tabs = st.tabs([
    "📦 Material Overview",
    "📊 Stock Analysis",
    "🏭 Plant Overview",
    "📋 Raw API Data",
    "🔧 API Diagnostics"
])


# ============================================================
# MATERIAL OVERVIEW
# ============================================================

with tabs[0]:

    df = st.session_state.material_data.copy()

    if df.empty:

        st.info(
            "Click 'Load / Refresh API Data' "
            "to retrieve material information."
        )

    else:

        material_col = find_column(
            df,
            [
                "Material N°",
                "materialNumber",
                "materialNo",
                "material"
            ]
        )

        plant_col = find_column(
            df,
            [
                "Plant",
                "plantName"
            ]
        )

        plant_code_col = find_column(
            df,
            [
                "Plant Code",
                "plantCode"
            ]
        )

        fasd_col = find_column(
            df,
            [
                "FASD",
                "fasdStatus"
            ]
        )

        criticality_col = find_column(
            df,
            [
                "Criticality"
            ]
        )

        availability_col = find_column(
            df,
            [
                "Availability Status",
                "availabilityStatus"
            ]
        )

        manufacturer_col = find_column(
            df,
            [
                "Manufacturer Name",
                "manufacturerName"
            ]
        )

        st.subheader("Material Overview")

        # ====================================================
        # KPI CARDS
        # ====================================================

        k1, k2, k3, k4 = st.columns(4)

        with k1:

            st.metric(
                "Total Records",
                f"{len(df):,}"
            )

        with k2:

            unique_materials = (
                df[material_col].nunique()
                if material_col
                else len(df)
            )

            st.metric(
                "Unique Materials",
                f"{unique_materials:,}"
            )

        with k3:

            unique_plants = (
                df[plant_col].nunique()
                if plant_col
                else 0
            )

            st.metric(
                "Plants",
                f"{unique_plants:,}"
            )

        with k4:

            if availability_col:

                missing_count = (
                    df[availability_col]
                    .astype(str)
                    .str.lower()
                    .eq("missing")
                    .sum()
                )

            else:
                missing_count = 0

            st.metric(
                "Missing Availability",
                f"{missing_count:,}"
            )

        st.divider()

        # ====================================================
        # FILTERS
        # ====================================================

        st.subheader("Filters")

        filtered_df = df.copy()

        filter_cols = st.columns(3)

        with filter_cols[0]:

            search_material = st.text_input(
                "Search Material",
                placeholder="Material number or description"
            )

            if search_material:

                searchable_cols = [
                    col for col in [
                        material_col,
                        find_column(
                            df,
                            ["Material Description"]
                        )
                    ]
                    if col
                ]

                if searchable_cols:

                    mask = pd.Series(
                        False,
                        index=filtered_df.index
                    )

                    for col in searchable_cols:

                        mask |= (
                            filtered_df[col]
                            .astype(str)
                            .str.contains(
                                search_material,
                                case=False,
                                regex=False,
                                na=False
                            )
                        )

                    filtered_df = filtered_df[mask]

        with filter_cols[1]:

            if plant_col:

                plant_options = sorted(
                    df[plant_col]
                    .dropna()
                    .astype(str)
                    .unique()
                )

                selected_plants = st.multiselect(
                    "Plant",
                    options=plant_options
                )

                if selected_plants:

                    filtered_df = filtered_df[
                        filtered_df[plant_col]
                        .astype(str)
                        .isin(selected_plants)
                    ]

        with filter_cols[2]:

            if plant_code_col:

                plant_codes = sorted(
                    df[plant_code_col]
                    .dropna()
                    .astype(str)
                    .unique()
                )

                selected_codes = st.multiselect(
                    "Plant Code",
                    options=plant_codes
                )

                if selected_codes:

                    filtered_df = filtered_df[
                        filtered_df[plant_code_col]
                        .astype(str)
                        .isin(selected_codes)
                    ]

        filter_cols2 = st.columns(3)

        with filter_cols2[0]:

            if fasd_col:

                fasd_options = sorted(
                    df[fasd_col]
                    .dropna()
                    .astype(str)
                    .unique()
                )

                selected_fasd = st.multiselect(
                    "FASD",
                    options=fasd_options
                )

                if selected_fasd:

                    filtered_df = filtered_df[
                        filtered_df[fasd_col]
                        .astype(str)
                        .isin(selected_fasd)
                    ]

        with filter_cols2[1]:

            if criticality_col:

                criticality_options = sorted(
                    df[criticality_col]
                    .dropna()
                    .astype(str)
                    .unique()
                )

                selected_criticality = st.multiselect(
                    "Criticality",
                    options=criticality_options
                )

                if selected_criticality:

                    filtered_df = filtered_df[
                        filtered_df[criticality_col]
                        .astype(str)
                        .isin(selected_criticality)
                    ]

        with filter_cols2[2]:

            if availability_col:

                availability_options = sorted(
                    df[availability_col]
                    .dropna()
                    .astype(str)
                    .unique()
                )

                selected_status = st.multiselect(
                    "Availability Status",
                    options=availability_options
                )

                if selected_status:

                    filtered_df = filtered_df[
                        filtered_df[availability_col]
                        .astype(str)
                        .isin(selected_status)
                    ]

        if manufacturer_col:

            manufacturers = sorted(
                df[manufacturer_col]
                .dropna()
                .astype(str)
                .unique()
            )

            selected_manufacturers = st.multiselect(
                "Manufacturer",
                options=manufacturers
            )

            if selected_manufacturers:

                filtered_df = filtered_df[
                    filtered_df[manufacturer_col]
                    .astype(str)
                    .isin(selected_manufacturers)
                ]

        st.divider()

        # ====================================================
        # RESULTS
        # ====================================================

        st.subheader("Material Records")

        st.caption(
            f"Displaying {len(filtered_df):,} "
            f"of {len(df):,} loaded records"
        )

        preferred_columns = [
            "Material N°",
            "Material Description",
            "Manufacturer Name",
            "Manufacturer P/N",
            "Material Group",
            "Material Discipline",
            "Unit",
            "Material Regime",
            "Criticality",
            "Plant Code",
            "Plant",
            "Critical Part",
            "Storage Bin",
            "FASD",
            "Availability Status",
            "Blocking Status"
        ]

        available_columns = [
            col for col in preferred_columns
            if col in filtered_df.columns
        ]

        other_columns = [
            col for col in filtered_df.columns
            if col not in available_columns
        ]

        display_columns = (
            available_columns + other_columns
        )

        st.dataframe(
            filtered_df[display_columns],
            use_container_width=True,
            hide_index=True,
            height=550
        )

        # ====================================================
        # EXPORT
        # ====================================================

        st.subheader("Export Material Data")

        export_col1, export_col2 = st.columns(2)

        with export_col1:

            st.download_button(
                label="📥 Download Excel",
                data=dataframe_to_excel(
                    filtered_df
                ),
                file_name=(
                    "Angola_Material_Overview_"
                    f"{datetime.now():%Y%m%d}.xlsx"
                ),
                mime=(
                    "application/vnd.openxmlformats-"
                    "officedocument.spreadsheetml.sheet"
                ),
                use_container_width=True
            )

        with export_col2:

            st.download_button(
                label="📥 Download CSV",
                data=dataframe_to_csv(
                    filtered_df
                ),
                file_name=(
                    "Angola_Material_Overview_"
                    f"{datetime.now():%Y%m%d}.csv"
                ),
                mime="text/csv",
                use_container_width=True
            )


# ============================================================
# STOCK ANALYSIS
# ============================================================

with tabs[1]:

    df = st.session_state.material_data.copy()

    st.subheader("Stock Availability Analysis")

    if df.empty:

        st.info("Load API data first.")

    else:

        availability_col = find_column(
            df,
            [
                "Availability Status",
                "availabilityStatus"
            ]
        )

        fasd_col = find_column(
            df,
            [
                "FASD",
                "fasdStatus"
            ]
        )

        criticality_col = find_column(
            df,
            [
                "Criticality"
            ]
        )

        c1, c2 = st.columns(2)

        with c1:

            if availability_col:

                status_summary = (
                    df[availability_col]
                    .fillna("Unknown")
                    .astype(str)
                    .value_counts()
                )

                st.markdown(
                    "#### Availability Status Distribution"
                )

                st.bar_chart(
                    status_summary
                )

                st.dataframe(
                    status_summary
                    .rename("Records")
                    .reset_index(),
                    use_container_width=True,
                    hide_index=True
                )

        with c2:

            if fasd_col:

                fasd_summary = (
                    df[fasd_col]
                    .fillna("Unknown")
                    .astype(str)
                    .value_counts()
                )

                st.markdown(
                    "#### FASD Distribution"
                )

                st.bar_chart(
                    fasd_summary
                )

        st.divider()

        if criticality_col:

            st.markdown(
                "#### Material Criticality"
            )

            criticality_summary = (
                df[criticality_col]
                .fillna("Unknown")
                .astype(str)
                .value_counts()
            )

            st.bar_chart(
                criticality_summary
            )

        # ====================================================
        # MISSING MATERIALS
        # ====================================================

        if availability_col:

            st.divider()

            st.markdown(
                "#### Materials with Missing Availability"
            )

            missing_df = df[
                df[availability_col]
                .astype(str)
                .str.lower()
                .eq("missing")
            ]

            st.metric(
                "Missing Availability Records",
                f"{len(missing_df):,}"
            )

            st.dataframe(
                missing_df,
                use_container_width=True,
                hide_index=True,
                height=400
            )


# ============================================================
# PLANT OVERVIEW
# ============================================================

with tabs[2]:

    df = st.session_state.material_data.copy()

    st.subheader("Plant Material Overview")

    if df.empty:

        st.info("Load API data first.")

    else:

        plant_col = find_column(
            df,
            [
                "Plant",
                "plantName"
            ]
        )

        material_col = find_column(
            df,
            [
                "Material N°",
                "materialNumber"
            ]
        )

        availability_col = find_column(
            df,
            [
                "Availability Status"
            ]
        )

        if plant_col:

            plant_summary = (
                df.groupby(
                    plant_col,
                    dropna=False
                )
                .size()
                .reset_index(
                    name="Total Records"
                )
            )

            if material_col:

                unique_summary = (
                    df.groupby(
                        plant_col,
                        dropna=False
                    )[material_col]
                    .nunique()
                    .reset_index(
                        name="Unique Materials"
                    )
                )

                plant_summary = plant_summary.merge(
                    unique_summary,
                    on=plant_col,
                    how="left"
                )

            if availability_col:

                missing_summary = (
                    df.assign(
                        Missing=(
                            df[availability_col]
                            .astype(str)
                            .str.lower()
                            .eq("missing")
                        )
                    )
                    .groupby(
                        plant_col,
                        dropna=False
                    )["Missing"]
                    .sum()
                    .reset_index(
                        name="Missing Records"
                    )
                )

                plant_summary = plant_summary.merge(
                    missing_summary,
                    on=plant_col,
                    how="left"
                )

            st.dataframe(
                plant_summary,
                use_container_width=True,
                hide_index=True
            )

            st.markdown(
                "#### Material Records by Plant"
            )

            chart_data = plant_summary.set_index(
                plant_col
            )["Total Records"]

            st.bar_chart(chart_data)

            st.divider()

            selected_plant = st.selectbox(
                "Select Plant",
                options=sorted(
                    df[plant_col]
                    .dropna()
                    .astype(str)
                    .unique()
                )
            )

            plant_df = df[
                df[plant_col]
                .astype(str)
                .eq(selected_plant)
            ]

            st.metric(
                "Selected Plant Records",
                f"{len(plant_df):,}"
            )

            st.dataframe(
                plant_df,
                use_container_width=True,
                hide_index=True,
                height=450
            )


# ============================================================
# RAW API DATA
# ============================================================

with tabs[3]:

    st.subheader("Raw API Data")

    df = st.session_state.material_data.copy()

    if df.empty:

        st.info("No API data available.")

    else:

        st.caption(
            "This tab displays the normalized API response "
            "without removing any returned columns."
        )

        st.write(
            f"Total columns: {len(df.columns)}"
        )

        with st.expander("Available API Columns"):

            st.write(
                df.columns.tolist()
            )

        st.dataframe(
            df,
            use_container_width=True,
            hide_index=True,
            height=550
        )

        st.download_button(
            "Download Complete API Dataset",
            data=dataframe_to_csv(df),
            file_name="Material_API_Full_Data.csv",
            mime="text/csv"
        )

        with st.expander(
            "View First 5 Raw JSON Records"
        ):

            st.json(
                st.session_state.raw_data[:5]
            )


# ============================================================
# API DIAGNOSTICS
# ============================================================

with tabs[4]:

    st.subheader("API Diagnostics")

    st.markdown("#### API Configuration")

    st.write(
        "**Base URL:**",
        API_BASE_URL
    )

    st.write(
        "**Endpoint:**",
        API_ENDPOINT
    )

    st.write(
        "**HTTP Method:**",
        "POST"
    )

    st.write(
        "**Country:**",
        country
    )

    st.write(
        "**Page Size:**",
        page_size
    )

    st.write(
        "**Maximum Records:**",
        max_records
    )

    st.write(
        "**Authentication:**",
        "Bearer Token"
    )

    st.write(
        "**Token Configured:**",
        bool(api_token)
    )

    st.divider()

    st.markdown(
        "#### Request Payload Example"
    )

    example_payload = build_payload(
        country=country,
        count=page_size,
        offset=0,
        filters=api_filters
    )

    st.json(example_payload)

    st.divider()

    st.markdown(
        "#### Data Retrieval Status"
    )

    st.write(
        "**Connection Status:**",
        (
            "Connected"
            if st.session_state.api_connected
            else "Not Connected"
        )
    )

    st.write(
        "**Loaded Records:**",
        len(st.session_state.material_data)
    )

    st.write(
        "**API Total Records:**",
        st.session_state.total_records
    )

    st.write(
        "**API Requests:**",
        st.session_state.request_count
    )

    st.write(
        "**Last Update:**",
        st.session_state.last_update
    )

    st.write(
        "**Download Incomplete:**",
        st.session_state.download_incomplete
    )

    if st.session_state.api_error:

        st.error(
            st.session_state.api_error
        )

    st.divider()

    st.markdown(
        "#### Connection Test"
    )

    if st.button(
        "Test API Connection"
    ):

        if not api_token:

            st.error(
                "API_TOKEN is not configured."
            )

        else:

            try:

                session = create_api_session()

                try:

                    records, total = fetch_material_page(
                        session=session,
                        token=api_token,
                        country=country,
                        count=1,
                        offset=0,
                        filters=[]
                    )

                finally:
                    session.close()

                st.success(
                    "API connection successful."
                )

                st.write(
                    "Records returned:",
                    len(records)
                )

                st.write(
                    "Total records reported:",
                    total
                )

                if records:

                    st.markdown(
                        "#### Sample API Record"
                    )

                    st.json(
                        records[0]
                    )

            except Exception as e:

                st.error(
                    f"Connection test failed: {e}"
                )


# ============================================================
# FOOTER
# ============================================================

st.divider()

st.caption(
    "Angola Material Management Dashboard | "
    "Material Overview API Integration"
)
