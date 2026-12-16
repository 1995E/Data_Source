import streamlit as st
import pandas as pd
import requests

from io import BytesIO
from datetime import datetime, timezone


# ============================================================
# STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Material & Work Order Overview",
    page_icon="📊",
    layout="wide"
)

st.title("Material & Work Order Overview")


# ============================================================
# API CONFIGURATION
# ============================================================

BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

FLOC_ENDPOINT = "/api/v1/material/floc-info"

WO_ENDPOINT = "/api/v1/wo/tracking-for-wo"

FLOC_API_URL = f"{BASE_URL}{FLOC_ENDPOINT}"

WO_API_URL = f"{BASE_URL}{WO_ENDPOINT}"

TIMEOUT = 60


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
        timeout=TIMEOUT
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
        "User-Agent": "Streamlit-Material-WO/1.0"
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
                "Missing API_KEY."
            )

        headers[API_KEY_HEADER] = API_KEY

    elif AUTH_METHOD == "cookie":

        if not SESSION_COOKIE:

            raise ValueError(
                "Missing SESSION_COOKIE."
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
# GENERIC API REQUEST
# ============================================================

def api_get(url, params=None):

    headers = build_headers()

    response = requests.get(
        url,
        headers=headers,
        params=params,
        timeout=TIMEOUT,
        allow_redirects=False
    )

    status = response.status_code

    if status == 401:

        raise PermissionError(
            "HTTP 401: Unauthorized. "
            "Check authentication credentials."
        )

    if status == 403:

        raise PermissionError(
            "HTTP 403: Forbidden. "
            "Check API permissions or network restrictions."
        )

    if status in [301, 302, 303, 307, 308]:

        raise PermissionError(
            "The API redirected the request. "
            "Corporate SSO authentication may be required."
        )

    if status == 404:

        raise RuntimeError(
            "HTTP 404: API endpoint not found."
        )

    if status == 429:

        raise RuntimeError(
            "HTTP 429: API rate limit exceeded."
        )

    if status >= 500:

        raise RuntimeError(
            f"API server error: HTTP {status}"
        )

    response.raise_for_status()

    content_type = response.headers.get(
        "Content-Type",
        ""
    ).lower()

    if "json" not in content_type:

        raise ValueError(
            "The API did not return JSON."
        )

    return response.json()


# ============================================================
# JSON NORMALIZATION
# ============================================================

def find_records(data):

    if isinstance(data, list):

        if all(
            isinstance(item, dict)
            for item in data
        ):

            return data

        return []

    if isinstance(data, dict):

        preferred_keys = [
            "data",
            "items",
            "results",
            "content",
            "records",
            "rows",
            "functionalLocations",
            "flocInfo",
            "locations",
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

        for value in data.values():

            if isinstance(value, (dict, list)):

                records = find_records(value)

                if records:
                    return records

        return [data]

    return []


def normalize_json(data):

    records = find_records(data)

    if not records:
        return pd.DataFrame()

    return pd.json_normalize(records)


# ============================================================
# COLUMN STANDARDIZATION
# ============================================================

def standardize_columns(df, mapping):

    if df.empty:
        return df

    df = df.copy()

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

    # Avoid duplicate columns caused by aliases.
    df = df.loc[
        :,
        ~df.columns.duplicated()
    ]

    return df


# ============================================================
# FUNCTIONAL LOCATION DATA
# ============================================================

def get_floc_data(material_number, country):

    params = {
        "materialNumber": str(material_number).strip(),
        "country": country
    }

    return api_get(
        FLOC_API_URL,
        params
    )


def normalize_floc_data(data):

    df = normalize_json(data)

    mapping = {
        "flocLabel": "FLOCLabel",
        "floc_label": "FLOCLabel",
        "flocCriticality": "FLOCCriticality",
        "floc_criticality": "FLOCCriticality"
    }

    df = standardize_columns(
        df,
        mapping
    )

    if "FLOCLabel" in df.columns:

        df["FLOCLabel"] = (
            df["FLOCLabel"]
            .fillna("")
            .astype(str)
        )

        df["Site"] = (
            df["FLOCLabel"]
            .str.split("/")
            .str[0]
            .str.upper()
            .str.strip()
        )

    if "FLOCCriticality" in df.columns:

        df["FLOCCriticality"] = (
            df["FLOCCriticality"]
            .fillna("Not specified")
            .astype(str)
        )

    return df


# ============================================================
# TRACKING WO DATA
# ============================================================

def get_wo_data(
    country,
    page=0,
    page_size=100,
    use_pagination=False
):

    params = {
        "country": country
    }

    # Pagination parameters are optional because the
    # screenshot does not confirm their API names.
    #
    # Enable only if supported by the backend.

    if use_pagination:

        params.update({
            "page": page,
            "size": page_size
        })

    return api_get(
        WO_API_URL,
        params
    )


def normalize_wo_data(data):

    df = normalize_json(data)

    mapping = {

        # Work Order Number
        "woNumber": "WO Number",
        "woNo": "WO Number",
        "workOrder": "WO Number",
        "workOrderNumber": "WO Number",
        "workOrderNo": "WO Number",
        "orderNumber": "WO Number",

        # Work Order Item
        "woItem": "WO Item",
        "operationNumber": "WO Item",
        "operation": "WO Item",

        # Description
        "woDescription": "WO Description",
        "workOrderDescription": "WO Description",
        "description": "WO Description",

        # Site
        "woSite": "WO Site",
        "site": "WO Site",
        "plant": "WO Site",

        # Priority
        "priority": "Priority",
        "woPriority": "Priority",

        # WO Type
        "woType": "WO Type",
        "workOrderType": "WO Type",
        "orderType": "WO Type",

        # System Status
        "systemStatus": "System Status",
        "system_status": "System Status",

        # User Status
        "userStatus": "User Status",
        "user_status": "User Status",

        # SCE
        "sce": "SCE",
        "isSce": "SCE",

        # Main Work Center
        "mainWorkCenter": "Main Work Center",
        "workCenter": "Main Work Center",

        # Functional Location
        "floc": "FLOC",
        "functionalLocation": "FLOC",
        "functionalLocationLabel": "FLOC",
        "flocLabel": "FLOC",

        # Equipment TAG
        "tag": "TAG",
        "equipmentTag": "TAG",

        # Revision Code
        "revisionCode": "Revision Code",
        "revision": "Revision Code",

        # WBS
        "wbsCode": "WBS Code",
        "wbs": "WBS Code",
        "wbsElement": "WBS Code",

        # Planner Group
        "plannerGrp": "PlannerGrp",
        "plannerGroup": "PlannerGrp",

        # Creator Date
        "woCreatorDate": "WO Creator Date",
        "creationDate": "WO Creator Date",
        "createdDate": "WO Creator Date",
        "createdAt": "WO Creator Date"
    }

    df = standardize_columns(
        df,
        mapping
    )

    if df.empty:
        return df

    if "WO Number" in df.columns:

        df["WO Number"] = (
            df["WO Number"]
            .astype("string")
            .str.replace(
                r"\.0$",
                "",
                regex=True
            )
        )

    if "WO Item" in df.columns:

        df["WO Item"] = (
            df["WO Item"]
            .astype("string")
            .str.replace(
                r"\.0$",
                "",
                regex=True
            )
        )

    if "WO Site" not in df.columns:

        if "FLOC" in df.columns:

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

def export_to_excel(df, sheet_name="Data"):

    output = BytesIO()

    with pd.ExcelWriter(
        output,
        engine="openpyxl"
    ) as writer:

        df.to_excel(
            writer,
            index=False,
            sheet_name=sheet_name
        )

        worksheet = writer.sheets[
            sheet_name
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

    "floc_data": None,

    "wo_data": None,

    "last_material": None,

    "last_country": None,

    "floc_refresh": None,

    "wo_refresh": None,

    "wo_country": None,

    "wo_page": 0,

    "wo_page_size": 100,

    "wo_pagination": False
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

    st.subheader("API Endpoints")

    st.caption("Functional Location")

    st.code(
        FLOC_ENDPOINT
    )

    st.caption("Tracking Work Orders")

    st.code(
        WO_ENDPOINT
    )

    st.divider()

    st.subheader("Connection Status")

    if st.session_state["floc_refresh"]:

        st.success(
            "Functional Location API: Connected"
        )

        st.caption(
            st.session_state["floc_refresh"]
        )

    if st.session_state["wo_refresh"]:

        st.success(
            "Tracking WO API: Connected"
        )

        st.caption(
            st.session_state["wo_refresh"]
        )

    st.divider()

    if st.button(
        "Clear All Retrieved Data",
        use_container_width=True
    ):

        for key, value in defaults.items():

            st.session_state[key] = value

        st.rerun()


# ============================================================
# MAIN TABS
# ============================================================

tab_floc, tab_wo = st.tabs([

    "📍 Material Functional Location",

    "🛠️ Tracking WO"

])


# ============================================================
# TAB 1 - MATERIAL FUNCTIONAL LOCATION
# ============================================================

with tab_floc:

    st.header(
        "Material Functional Location Overview"
    )

    col1, col2 = st.columns([2, 1])

    with col1:

        material_number = st.text_input(
            "Material Number",
            value="1300019",
            placeholder="Enter SAP Material Number"
        )

    with col2:

        country = st.selectbox(
            "Country",
            ["Angola"],
            key="floc_country"
        )

    retrieve_floc = st.button(
        "Retrieve Functional Locations",
        type="primary",
        key="retrieve_floc"
    )

    if retrieve_floc:

        material_number = (
            material_number.strip()
        )

        if not material_number:

            st.warning(
                "Please enter a material number."
            )

        else:

            try:

                with st.spinner(
                    "Retrieving functional locations..."
                ):

                    response_data = get_floc_data(
                        material_number,
                        country
                    )

                    df = normalize_floc_data(
                        response_data
                    )

                if df.empty:

                    st.session_state[
                        "floc_data"
                    ] = None

                    st.warning(
                        "No functional-location records found."
                    )

                    with st.expander(
                        "Inspect JSON Response"
                    ):

                        st.json(response_data)

                else:

                    st.session_state[
                        "floc_data"
                    ] = df

                    st.session_state[
                        "last_material"
                    ] = material_number

                    st.session_state[
                        "last_country"
                    ] = country

                    st.session_state[
                        "floc_refresh"
                    ] = datetime.now(
                        timezone.utc
                    ).strftime(
                        "%Y-%m-%d %H:%M:%S UTC"
                    )

                    st.success(
                        f"Retrieved {len(df):,} "
                        "functional locations."
                    )

            except Exception as error:

                st.error(
                    f"Functional Location API Error: {error}"
                )

    # --------------------------------------------------------
    # DISPLAY FLOC DATA
    # --------------------------------------------------------

    if st.session_state["floc_data"] is not None:

        df = st.session_state[
            "floc_data"
        ].copy()

        st.divider()

        st.subheader(
            "Functional Location Information"
        )

        st.caption(
            f"Material: "
            f"{st.session_state['last_material']} | "
            f"Country: "
            f"{st.session_state['last_country']}"
        )

        col1, col2 = st.columns(2)

        if "Site" in df.columns:

            with col1:

                site_options = sorted(
                    df["Site"]
                    .dropna()
                    .unique()
                    .tolist()
                )

                selected_sites = st.multiselect(
                    "Filter by Site",
                    options=site_options,
                    default=site_options,
                    key="floc_site_filter"
                )

                df = df[
                    df["Site"].isin(
                        selected_sites
                    )
                ]

        if "FLOCCriticality" in df.columns:

            with col2:

                criticality_options = sorted(
                    df["FLOCCriticality"]
                    .dropna()
                    .unique()
                    .tolist()
                )

                selected_criticalities = st.multiselect(
                    "Filter by Criticality",
                    options=criticality_options,
                    default=criticality_options,
                    key="floc_criticality_filter"
                )

                df = df[
                    df["FLOCCriticality"].isin(
                        selected_criticalities
                    )
                ]

        kpi1, kpi2, kpi3 = st.columns(3)

        with kpi1:

            st.metric(
                "Total Functional Locations",
                len(df)
            )

        with kpi2:

            total_sites = (
                df["Site"].nunique()
                if "Site" in df.columns
                else 0
            )

            st.metric(
                "Total Sites",
                total_sites
            )

        with kpi3:

            vital_count = (
                df["FLOCCriticality"]
                .astype(str)
                .str.strip()
                .str.lower()
                .eq("vital")
                .sum()

                if "FLOCCriticality" in df.columns

                else 0
            )

            st.metric(
                "Vital Functional Locations",
                int(vital_count)
            )

        st.subheader(
            "Functional Location Details"
        )

        preferred_columns = [
            "Site",
            "FLOCLabel",
            "FLOCCriticality"
        ]

        ordered_columns = [
            column
            for column in preferred_columns
            if column in df.columns
        ]

        other_columns = [
            column
            for column in df.columns
            if column not in ordered_columns
        ]

        df = df[
            ordered_columns + other_columns
        ]

        st.dataframe(
            df,
            use_container_width=True,
            hide_index=True
        )

        if "Site" in df.columns and not df.empty:

            st.subheader(
                "Functional Locations by Site"
            )

            site_summary = (
                df.groupby("Site")
                .size()
                .reset_index(
                    name="Total FLOC"
                )
                .sort_values(
                    "Total FLOC",
                    ascending=False
                )
            )

            st.bar_chart(
                site_summary.set_index("Site")
            )

        st.divider()

        excel_data = export_to_excel(
            df,
            "Functional Locations"
        )

        st.download_button(
            "Download Functional Locations",
            data=excel_data,
            file_name=(
                f"FLOC_"
                f"{st.session_state['last_material']}.xlsx"
            ),
            mime=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
            use_container_width=True
        )


# ============================================================
# TAB 2 - TRACKING WORK ORDERS
# ============================================================

with tab_wo:

    st.header(
        "Tracking Work Orders"
    )

    st.caption(
        "Retrieve and analyze SAP Work Order information."
    )

    # --------------------------------------------------------
    # API PARAMETERS
    # --------------------------------------------------------

    col1, col2, col3 = st.columns([2, 1, 1])

    with col1:

        wo_country = st.selectbox(
            "Country",
            ["Angola"],
            key="wo_country_selection"
        )

    with col2:

        page_size = st.selectbox(
            "Items per Page",
            [25, 50, 100, 250, 500],
            index=2,
            key="wo_page_size_selection"
        )

    with col3:

        use_pagination = st.checkbox(
            "API Pagination",
            value=False,
            help=(
                "Enable only if the API supports "
                "page and size parameters."
            )
        )

    if use_pagination:

        page_number = st.number_input(
            "API Page Number (starting at 0)",
            min_value=0,
            value=0,
            step=1
        )

    else:

        page_number = 0

    retrieve_wo = st.button(
        "Retrieve Tracking WO",
        type="primary",
        key="retrieve_wo",
        use_container_width=True
    )

    # --------------------------------------------------------
    # EXECUTE TRACKING WO REQUEST
    # --------------------------------------------------------

    if retrieve_wo:

        try:

            with st.spinner(
                "Connecting to Tracking WO API..."
            ):

                response_data = get_wo_data(
                    country=wo_country,
                    page=page_number,
                    page_size=page_size,
                    use_pagination=use_pagination
                )

                wo_df = normalize_wo_data(
                    response_data
                )

            if wo_df.empty:

                st.session_state[
                    "wo_data"
                ] = None

                st.warning(
                    "The API returned no Work Order records."
                )

                with st.expander(
                    "Inspect JSON Response"
                ):

                    st.json(response_data)

            else:

                st.session_state[
                    "wo_data"
                ] = wo_df

                st.session_state[
                    "wo_country"
                ] = wo_country

                st.session_state[
                    "wo_refresh"
                ] = datetime.now(
                    timezone.utc
                ).strftime(
                    "%Y-%m-%d %H:%M:%S UTC"
                )

                st.success(
                    f"Successfully retrieved "
                    f"{len(wo_df):,} Work Order records."
                )

        except PermissionError as error:

            st.error(str(error))

            st.warning(
                "Check API authentication, permissions, "
                "and corporate network access."
            )

        except requests.exceptions.Timeout:

            st.error(
                "Tracking WO API request timed out."
            )

        except requests.exceptions.ConnectionError:

            st.error(
                "Unable to connect to Tracking WO API."
            )

        except Exception as error:

            st.error(
                f"Tracking WO API Error: {error}"
            )

    # --------------------------------------------------------
    # DISPLAY TRACKING WO DATA
    # --------------------------------------------------------

    if st.session_state["wo_data"] is not None:

        wo_df = st.session_state[
            "wo_data"
        ].copy()

        st.divider()

        st.subheader(
            "Work Order Overview"
        )

        st.caption(
            f"Country: "
            f"{st.session_state['wo_country']} | "
            f"Last Refresh: "
            f"{st.session_state['wo_refresh']}"
        )

        # ====================================================
        # SEARCH FILTER
        # ====================================================

        search_text = st.text_input(
            "Search Work Orders",
            placeholder=(
                "Search WO Number, Description, "
                "FLOC or TAG"
            ),
            key="wo_search"
        )

        if search_text:

            search_columns = [
                col
                for col in [
                    "WO Number",
                    "WO Description",
                    "FLOC",
                    "TAG"
                ]
                if col in wo_df.columns
            ]

            if search_columns:

                search_mask = pd.Series(
                    False,
                    index=wo_df.index
                )

                for column in search_columns:

                    search_mask |= (
                        wo_df[column]
                        .astype(str)
                        .str.contains(
                            search_text,
                            case=False,
                            na=False,
                            regex=False
                        )
                    )

                wo_df = wo_df[
                    search_mask
                ]

        # ====================================================
        # FILTERS
        # ====================================================

        st.subheader(
            "Filters"
        )

        filter_col1, filter_col2, filter_col3 = (
            st.columns(3)
        )

        # SITE FILTER

        if "WO Site" in wo_df.columns:

            with filter_col1:

                site_options = sorted(
                    wo_df["WO Site"]
                    .dropna()
                    .astype(str)
                    .unique()
                    .tolist()
                )

                selected_sites = st.multiselect(
                    "WO Site",
                    options=site_options,
                    default=site_options,
                    key="wo_site_filter"
                )

                wo_df = wo_df[
                    wo_df["WO Site"]
                    .astype(str)
                    .isin(selected_sites)
                ]

        # PRIORITY FILTER

        if "Priority" in wo_df.columns:

            with filter_col2:

                priority_options = sorted(
                    wo_df["Priority"]
                    .dropna()
                    .astype(str)
                    .unique()
                    .tolist()
                )

                selected_priorities = st.multiselect(
                    "Priority",
                    options=priority_options,
                    default=priority_options,
                    key="wo_priority_filter"
                )

                wo_df = wo_df[
                    wo_df["Priority"]
                    .astype(str)
                    .isin(selected_priorities)
                ]

        # SYSTEM STATUS FILTER

        if "System Status" in wo_df.columns:

            with filter_col3:

                status_options = sorted(
                    wo_df["System Status"]
                    .dropna()
                    .astype(str)
                    .unique()
                    .tolist()
                )

                selected_statuses = st.multiselect(
                    "System Status",
                    options=status_options,
                    default=status_options,
                    key="wo_status_filter"
                )

                wo_df = wo_df[
                    wo_df["System Status"]
                    .astype(str)
                    .isin(selected_statuses)
                ]

        # ====================================================
        # KPI CARDS
        # ====================================================

        st.divider()

        kpi1, kpi2, kpi3, kpi4 = st.columns(4)

        with kpi1:

            total_records = len(wo_df)

            st.metric(
                "Total WO Records",
                f"{total_records:,}"
            )

        with kpi2:

            unique_wo = (
                wo_df["WO Number"].nunique()

                if "WO Number" in wo_df.columns

                else 0
            )

            st.metric(
                "Unique Work Orders",
                f"{unique_wo:,}"
            )

        with kpi3:

            total_sites = (
                wo_df["WO Site"].nunique()

                if "WO Site" in wo_df.columns

                else 0
            )

            st.metric(
                "Total Sites",
                total_sites
            )

        with kpi4:

            total_floc = (
                wo_df["FLOC"].nunique()

                if "FLOC" in wo_df.columns

                else 0
            )

            st.metric(
                "Functional Locations",
                f"{total_floc:,}"
            )

        # ====================================================
        # WORK ORDER TABLE
        # ====================================================

        st.subheader(
            "Tracking WO Details"
        )

        st.dataframe(
            wo_df,
            use_container_width=True,
            hide_index=True,
            height=550
        )

        # ====================================================
        # WO BY SITE
        # ====================================================

        if (
            "WO Site" in wo_df.columns
            and not wo_df.empty
        ):

            st.subheader(
                "Work Orders by Site"
            )

            if "WO Number" in wo_df.columns:

                site_summary = (
                    wo_df.groupby("WO Site")[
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
                    wo_df.groupby("WO Site")
                    .size()
                    .reset_index(
                        name="Total Records"
                    )
                    .sort_values(
                        "Total Records",
                        ascending=False
                    )
                )

            st.bar_chart(
                site_summary.set_index("WO Site")
            )

        # ====================================================
        # WO BY PRIORITY
        # ====================================================

        if (
            "Priority" in wo_df.columns
            and not wo_df.empty
        ):

            st.subheader(
                "Work Orders by Priority"
            )

            priority_summary = (
                wo_df.groupby("Priority")
                .size()
                .reset_index(
                    name="Total Records"
                )
                .sort_values(
                    "Total Records",
                    ascending=False
                )
            )

            st.bar_chart(
                priority_summary.set_index(
                    "Priority"
                )
            )

        # ====================================================
        # EXCEL EXPORT
        # ====================================================

        st.divider()

        excel_data = export_to_excel(
            wo_df,
            "Tracking WO"
        )

        st.download_button(
            label="Download Tracking WO",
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

        # ====================================================
        # DATA INFORMATION
        # ====================================================

        with st.expander(
            "Dataset Information"
        ):

            st.write(
                "Total Records:",
                len(wo_df)
            )

            st.write(
                "Total Columns:",
                len(wo_df.columns)
            )

            st.write(
                "Available Columns:"
            )

            st.write(
                wo_df.columns.tolist()
            )

            st.write(
                "Column Data Types:"
            )

            st.dataframe(
                pd.DataFrame({
                    "Column": wo_df.columns,
                    "Data Type": [
                        str(dtype)
                        for dtype in wo_df.dtypes
                    ]
                }),
                hide_index=True,
                use_container_width=True
            )
