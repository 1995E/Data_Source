import streamlit as st
import pandas as pd
import requests

from io import BytesIO
from datetime import datetime, timezone


# ============================================================
# STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Tracking WO Overview",
    page_icon="🛠️",
    layout="wide"
)

st.title("🛠️ Tracking Work Orders")

st.caption(
    "SAP Work Order Tracking and Monitoring Dashboard"
)


# ============================================================
# API CONFIGURATION
# ============================================================

BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

API_ENDPOINT = "/api/v1/wo/tracking-for-wo"

API_URL = f"{BASE_URL}{API_ENDPOINT}"

TIMEOUT = 120


# ============================================================
# STREAMLIT SECRETS
# ============================================================

def get_secret(name, default=""):

    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


AUTH_METHOD = str(
    get_secret("AUTH_METHOD", "bearer")
).lower().strip()

API_TOKEN = get_secret("API_TOKEN", "")

API_KEY = get_secret("API_KEY", "")

API_KEY_HEADER = get_secret(
    "API_KEY_HEADER",
    "x-api-key"
)

SESSION_COOKIE = get_secret(
    "SESSION_COOKIE",
    ""
)

TENANT_ID = get_secret(
    "AZURE_TENANT_ID",
    ""
)

CLIENT_ID = get_secret(
    "AZURE_CLIENT_ID",
    ""
)

CLIENT_SECRET = get_secret(
    "AZURE_CLIENT_SECRET",
    ""
)

API_SCOPE = get_secret(
    "AZURE_API_SCOPE",
    ""
)


# ============================================================
# MICROSOFT ENTRA ID AUTHENTICATION
# ============================================================

@st.cache_data(
    ttl=300,
    show_spinner=False
)
def get_entra_token(
    tenant_id,
    client_id,
    client_secret,
    api_scope
):

    if not all([
        tenant_id,
        client_id,
        client_secret,
        api_scope
    ]):

        raise ValueError(
            "Microsoft Entra ID configuration is incomplete."
        )

    token_url = (
        "https://login.microsoftonline.com/"
        f"{tenant_id}/oauth2/v2.0/token"
    )

    payload = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": api_scope
    }

    response = requests.post(
        token_url,
        data=payload,
        timeout=30
    )

    if not response.ok:

        raise RuntimeError(
            "Microsoft Entra ID authentication failed. "
            f"HTTP {response.status_code}."
        )

    result = response.json()

    access_token = result.get("access_token")

    if not access_token:

        raise RuntimeError(
            "No access token was returned."
        )

    return access_token


# ============================================================
# AUTHENTICATION HEADERS
# ============================================================

def build_headers():

    headers = {
        "Accept": "application/json",
        "User-Agent": "Streamlit-Tracking-WO/1.0"
    }

    if AUTH_METHOD == "bearer":

        if not API_TOKEN:

            raise ValueError(
                "Missing API_TOKEN in Streamlit Secrets."
            )

        headers["Authorization"] = (
            f"Bearer {API_TOKEN}"
        )

    elif AUTH_METHOD == "entra":

        token = get_entra_token(
            TENANT_ID,
            CLIENT_ID,
            CLIENT_SECRET,
            API_SCOPE
        )

        headers["Authorization"] = (
            f"Bearer {token}"
        )

    elif AUTH_METHOD == "api_key":

        if not API_KEY:

            raise ValueError(
                "Missing API_KEY in Streamlit Secrets."
            )

        headers[API_KEY_HEADER] = API_KEY

    elif AUTH_METHOD == "cookie":

        if not SESSION_COOKIE:

            raise ValueError(
                "Missing SESSION_COOKIE in Streamlit Secrets."
            )

        headers["Cookie"] = SESSION_COOKIE

    elif AUTH_METHOD == "none":

        pass

    else:

        raise ValueError(
            f"Unsupported AUTH_METHOD: {AUTH_METHOD}"
        )

    return headers


# ============================================================
# TRACKING WO API REQUEST
# ============================================================

def get_tracking_wo(country="Angola"):

    headers = build_headers()

    # IMPORTANT:
    # Do not send page or size parameters.
    # These parameters were not confirmed by the API.
    #
    # The browser screenshot showed the endpoint
    # returning HTTP 200.

    params = {
        "country": country
    }

    response = requests.get(
        API_URL,
        headers=headers,
        params=params,
        timeout=TIMEOUT,
        allow_redirects=False
    )

    status = response.status_code

    if status == 401:

        raise PermissionError(
            "HTTP 401 - Unauthorized. "
            "Check your authentication token."
        )

    if status == 403:

        raise PermissionError(
            "HTTP 403 - Forbidden. "
            "Check API permissions and network access."
        )

    if status in [301, 302, 303, 307, 308]:

        raise PermissionError(
            "The API redirected the request. "
            "Corporate SSO authentication may be required."
        )

    if status == 404:

        raise RuntimeError(
            "HTTP 404 - Tracking WO endpoint not found."
        )

    if status == 429:

        raise RuntimeError(
            "HTTP 429 - Too many requests."
        )

    if status >= 500:

        raise RuntimeError(
            f"Tracking WO API server error: HTTP {status}. "
            "The backend rejected or failed to process "
            "the request. Verify the endpoint parameters "
            "and server availability."
        )

    response.raise_for_status()

    content_type = response.headers.get(
        "Content-Type",
        ""
    ).lower()

    if "json" not in content_type:

        raise ValueError(
            "The API did not return JSON. "
            "It may have returned an authentication page."
        )

    return response.json()


# ============================================================
# JSON RECORD EXTRACTION
# ============================================================

def find_records(data):

    if isinstance(data, list):

        records = [
            item
            for item in data
            if isinstance(item, dict)
        ]

        return records

    if isinstance(data, dict):

        preferred_keys = [
            "data",
            "items",
            "results",
            "content",
            "records",
            "rows",
            "workOrders",
            "trackingWO",
            "trackingWo"
        ]

        for key in preferred_keys:

            if key in data:

                records = find_records(
                    data[key]
                )

                if records:
                    return records

        # Detect a direct Work Order record.

        record_fields = {
            "woNumber",
            "woNo",
            "workOrderNumber",
            "woDescription",
            "woItem",
            "orderNumber"
        }

        if record_fields.intersection(
            data.keys()
        ):

            return [data]

        for value in data.values():

            if isinstance(value, (list, dict)):

                records = find_records(value)

                if records:
                    return records

    return []


# ============================================================
# NORMALIZE TRACKING WO DATA
# ============================================================

def normalize_wo_data(data):

    records = find_records(data)

    if not records:
        return pd.DataFrame()

    df = pd.json_normalize(records)

    mapping = {

        # WO NUMBER
        "woNumber": "WO Number",
        "woNo": "WO Number",
        "workOrderNumber": "WO Number",
        "workOrderNo": "WO Number",
        "orderNumber": "WO Number",

        # WO ITEM
        "woItem": "WO Item",
        "operationNumber": "WO Item",
        "operation": "WO Item",

        # DESCRIPTION
        "woDescription": "WO Description",
        "workOrderDescription": "WO Description",
        "description": "WO Description",

        # SITE
        "woSite": "WO Site",
        "site": "WO Site",
        "plant": "WO Site",

        # PRIORITY
        "priority": "Priority",
        "woPriority": "Priority",

        # TYPE
        "woType": "WO Type",
        "workOrderType": "WO Type",
        "orderType": "WO Type",

        # SYSTEM STATUS
        "systemStatus": "System Status",

        # USER STATUS
        "userStatus": "User Status",

        # SCE
        "sce": "SCE",
        "isSce": "SCE",

        # WORK CENTER
        "mainWorkCenter": "Main Work Center",
        "workCenter": "Main Work Center",

        # FLOC
        "floc": "FLOC",
        "functionalLocation": "FLOC",
        "flocLabel": "FLOC",

        # TAG
        "tag": "TAG",
        "equipmentTag": "TAG",

        # REVISION
        "revisionCode": "Revision Code",
        "revision": "Revision Code",

        # WBS
        "wbsCode": "WBS Code",
        "wbsElement": "WBS Code",

        # PLANNER GROUP
        "plannerGroup": "PlannerGrp",
        "plannerGrp": "PlannerGrp",

        # CREATION DATE
        "woCreatorDate": "WO Creator Date",
        "creationDate": "WO Creator Date",
        "createdAt": "WO Creator Date"
    }

    normalized_mapping = {
        str(key).lower().replace(
            "_", ""
        ).replace(
            " ", ""
        ).replace(
            "-", ""
        ): value
        for key, value in mapping.items()
    }

    rename = {}

    for column in df.columns:

        normalized = (
            str(column)
            .lower()
            .replace("_", "")
            .replace(" ", "")
            .replace("-", "")
        )

        if normalized in normalized_mapping:

            rename[column] = (
                normalized_mapping[normalized]
            )

    df = df.rename(columns=rename)

    df = df.loc[
        :,
        ~df.columns.duplicated()
    ]

    # Preserve SAP identifiers as strings.

    for column in [
        "WO Number",
        "WO Item",
        "FLOC",
        "TAG",
        "WBS Code"
    ]:

        if column in df.columns:

            df[column] = (
                df[column]
                .astype("string")
                .str.replace(
                    r"\.0$",
                    "",
                    regex=True
                )
            )

    # Derive site from FLOC if necessary.

    if (
        "WO Site" not in df.columns
        and "FLOC" in df.columns
    ):

        df["WO Site"] = (
            df["FLOC"]
            .fillna("")
            .astype(str)
            .str.split("/")
            .str[0]
            .str.upper()
            .str.strip()
        )

    preferred_columns = [
        "WO Number",
        "WO Item",
        "WO Description",
        "WO Site",
        "Priority",
        "WO Type",
        "System Status",
        "User Status",
        "SCE",
        "Main Work Center",
        "FLOC",
        "TAG",
        "Revision Code",
        "WBS Code",
        "PlannerGrp",
        "WO Creator Date"
    ]

    ordered = [
        col
        for col in preferred_columns
        if col in df.columns
    ]

    remaining = [
        col
        for col in df.columns
        if col not in ordered
    ]

    return df[
        ordered + remaining
    ]


# ============================================================
# EXCEL EXPORT
# ============================================================

def export_to_excel(df):

    output = BytesIO()

    with pd.ExcelWriter(
        output,
        engine="openpyxl"
    ) as writer:

        df.to_excel(
            writer,
            index=False,
            sheet_name="Tracking WO"
        )

        worksheet = writer.sheets[
            "Tracking WO"
        ]

        worksheet.freeze_panes = "A2"

        worksheet.auto_filter.ref = (
            worksheet.dimensions
        )

        for column_cells in worksheet.columns:

            column_letter = (
                column_cells[0].column_letter
            )

            max_length = max(
                len(str(cell.value or ""))
                for cell in column_cells
            )

            worksheet.column_dimensions[
                column_letter
            ].width = min(
                max(max_length + 3, 15),
                65
            )

    return output.getvalue()


# ============================================================
# SESSION STATE
# ============================================================

defaults = {

    "wo_data": None,

    "wo_refresh": None,

    "wo_country": None,

    "current_page": 1
}

for key, value in defaults.items():

    if key not in st.session_state:

        st.session_state[key] = value


# ============================================================
# SIDEBAR
# ============================================================

with st.sidebar:

    st.header("API Connection")

    st.write("Authentication Method")

    st.info(
        AUTH_METHOD.upper()
    )

    st.divider()

    st.subheader("API Endpoint")

    st.code(
        API_ENDPOINT
    )

    st.divider()

    st.subheader("Connection Status")

    if st.session_state["wo_refresh"]:

        st.success(
            "Last API request successful"
        )

        st.caption(
            st.session_state["wo_refresh"]
        )

    else:

        st.info(
            "No data retrieved yet."
        )

    st.divider()

    if st.button(
        "Clear Retrieved Data",
        use_container_width=True
    ):

        st.session_state["wo_data"] = None

        st.session_state["wo_refresh"] = None

        st.session_state["wo_country"] = None

        st.session_state["current_page"] = 1

        st.rerun()


# ============================================================
# TRACKING WO PARAMETERS
# ============================================================

st.subheader(
    "Retrieve Tracking WO Data"
)

col1, col2 = st.columns([2, 1])

with col1:

    country = st.selectbox(
        "Country",
        ["Angola"],
        index=0
    )

with col2:

    page_size = st.selectbox(
        "Records per Page",
        [25, 50, 100, 250, 500],
        index=2
    )

st.caption(
    "Pagination is applied locally after retrieving "
    "data from the API."
)

retrieve = st.button(
    "Retrieve Tracking WO",
    type="primary",
    use_container_width=True
)


# ============================================================
# EXECUTE API REQUEST
# ============================================================

if retrieve:

    try:

        with st.spinner(
            "Retrieving Tracking WO information..."
        ):

            response_data = get_tracking_wo(
                country=country
            )

            df = normalize_wo_data(
                response_data
            )

        if df.empty:

            st.session_state["wo_data"] = None

            st.warning(
                "The API returned no Work Order records."
            )

            with st.expander(
                "Inspect JSON Structure"
            ):

                st.json(response_data)

        else:

            st.session_state["wo_data"] = df

            st.session_state["wo_country"] = country

            st.session_state["wo_refresh"] = (
                datetime.now(
                    timezone.utc
                ).strftime(
                    "%Y-%m-%d %H:%M:%S UTC"
                )
            )

            st.session_state["current_page"] = 1

            st.success(
                f"Successfully retrieved "
                f"{len(df):,} Work Order records."
            )

    except PermissionError as error:

        st.error(str(error))

    except requests.exceptions.Timeout:

        st.error(
            "The API request timed out. "
            "The server may be processing a large dataset."
        )

    except requests.exceptions.ConnectionError:

        st.error(
            "Unable to connect to the Tracking WO API. "
            "Check network access and corporate restrictions."
        )

    except Exception as error:

        st.error(
            f"Tracking WO API Error: {error}"
        )


# ============================================================
# DISPLAY TRACKING WO DATA
# ============================================================

if st.session_state["wo_data"] is not None:

    df = st.session_state[
        "wo_data"
    ].copy()

    st.divider()

    st.subheader(
        "Work Order Overview"
    )

    st.caption(
        f"Country: {st.session_state['wo_country']} | "
        f"Last Refresh: {st.session_state['wo_refresh']}"
    )

    # ========================================================
    # SEARCH
    # ========================================================

    search_text = st.text_input(
        "Search Work Orders",
        placeholder=(
            "Search WO Number, Description, "
            "FLOC, TAG or WBS Code"
        )
    )

    if search_text:

        search_columns = [
            col
            for col in [
                "WO Number",
                "WO Description",
                "FLOC",
                "TAG",
                "WBS Code"
            ]
            if col in df.columns
        ]

        if search_columns:

            mask = pd.Series(
                False,
                index=df.index
            )

            for column in search_columns:

                mask |= (
                    df[column]
                    .astype(str)
                    .str.contains(
                        search_text,
                        case=False,
                        na=False,
                        regex=False
                    )
                )

            df = df[mask]

    # ========================================================
    # FILTERS
    # ========================================================

    st.subheader("Filters")

    filter_columns = st.columns(4)

    filter_config = [
        ("WO Site", "Site"),
        ("Priority", "Priority"),
        ("WO Type", "WO Type"),
        ("System Status", "System Status")
    ]

    for index, (column, label) in enumerate(
        filter_config
    ):

        if column in df.columns:

            with filter_columns[index]:

                options = sorted(
                    df[column]
                    .dropna()
                    .astype(str)
                    .unique()
                    .tolist()
                )

                selected = st.multiselect(
                    label,
                    options=options,
                    default=options,
                    key=f"filter_{column}"
                )

                df = df[
                    df[column]
                    .astype(str)
                    .isin(selected)
                ]

    # ========================================================
    # KPI CARDS
    # ========================================================

    st.divider()

    kpi1, kpi2, kpi3, kpi4 = st.columns(4)

    with kpi1:

        st.metric(
            "Total WO Records",
            f"{len(df):,}"
        )

    with kpi2:

        unique_wo = (
            df["WO Number"].nunique()
            if "WO Number" in df.columns
            else 0
        )

        st.metric(
            "Unique Work Orders",
            f"{unique_wo:,}"
        )

    with kpi3:

        total_sites = (
            df["WO Site"].nunique()
            if "WO Site" in df.columns
            else 0
        )

        st.metric(
            "Total Sites",
            total_sites
        )

    with kpi4:

        total_floc = (
            df["FLOC"].nunique()
            if "FLOC" in df.columns
            else 0
        )

        st.metric(
            "Functional Locations",
            f"{total_floc:,}"
        )

    # ========================================================
    # CLIENT-SIDE PAGINATION
    # ========================================================

    st.divider()

    st.subheader(
        "Tracking WO Details"
    )

    total_records = len(df)

    total_pages = max(
        1,
        (total_records + page_size - 1) // page_size
    )

    current_page = min(
        st.session_state["current_page"],
        total_pages
    )

    current_page = max(
        1,
        current_page
    )

    page_col1, page_col2, page_col3 = (
        st.columns([1, 2, 1])
    )

    with page_col1:

        if st.button(
            "◀ Previous",
            disabled=current_page <= 1
        ):

            st.session_state["current_page"] = (
                current_page - 1
            )

            st.rerun()

    with page_col2:

        st.markdown(
            f"**Page {current_page:,} of "
            f"{total_pages:,}**"
        )

    with page_col3:

        if st.button(
            "Next ▶",
            disabled=current_page >= total_pages
        ):

            st.session_state["current_page"] = (
                current_page + 1
            )

            st.rerun()

    start_index = (
        current_page - 1
    ) * page_size

    end_index = start_index + page_size

    page_df = df.iloc[
        start_index:end_index
    ]

    st.dataframe(
        page_df,
        use_container_width=True,
        hide_index=True,
        height=550
    )

    st.caption(
        f"Displaying "
        f"{start_index + 1 if total_records else 0:,} - "
        f"{min(end_index, total_records):,} "
        f"of {total_records:,} records"
    )

    # ========================================================
    # WORK ORDERS BY SITE
    # ========================================================

    if (
        "WO Site" in df.columns
        and not df.empty
    ):

        st.subheader(
            "Work Orders by Site"
        )

        if "WO Number" in df.columns:

            site_summary = (
                df.groupby("WO Site")[
                    "WO Number"
                ]
                .nunique()
                .reset_index(
                    name="Total Work Orders"
                )
                .sort_values(
                    "Total Work Orders",
                    ascending=False
                )
            )

        else:

            site_summary = (
                df.groupby("WO Site")
                .size()
                .reset_index(
                    name="Total Records"
                )
            )

        st.bar_chart(
            site_summary.set_index("WO Site")
        )

    # ========================================================
    # WORK ORDERS BY PRIORITY
    # ========================================================

    if (
        "Priority" in df.columns
        and not df.empty
    ):

        st.subheader(
            "Work Orders by Priority"
        )

        priority_summary = (
            df.groupby("Priority")
            .size()
            .reset_index(
                name="Total Records"
            )
        )

        st.bar_chart(
            priority_summary.set_index(
                "Priority"
            )
        )

    # ========================================================
    # EXCEL EXPORT
    # ========================================================

    st.divider()

    st.subheader(
        "Export Tracking WO Data"
    )

    excel_data = export_to_excel(df)

    st.download_button(
        label="Download Tracking WO Excel",
        data=excel_data,
        file_name=(
            "Tracking_WO_"
            f"{datetime.now().strftime('%Y%m%d')}.xlsx"
        ),
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        use_container_width=True
    )

    # ========================================================
    # DATASET INFORMATION
    # ========================================================

    with st.expander(
        "Dataset Information"
    ):

        st.write(
            "Total Records:",
            len(df)
        )

        st.write(
            "Total Columns:",
            len(df.columns)
        )

        st.write(
            "Available Columns:"
        )

        st.write(
            df.columns.tolist()
        )
