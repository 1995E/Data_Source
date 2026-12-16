import streamlit as st
import pandas as pd
import requests
from io import BytesIO
from datetime import datetime, timezone
from urllib.parse import urlparse

# ============================================================
# STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Material Functional Location Overview",
    page_icon="📍",
    layout="wide"
)

st.title("Material Functional Location Overview")

# ============================================================
# API CONFIGURATION
# ============================================================

BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

API_ENDPOINT = "/api/v1/material/floc-info"

API_URL = f"{BASE_URL}{API_ENDPOINT}"

TIMEOUT = 30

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

@st.cache_data(ttl=300, show_spinner=False)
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
        f"https://login.microsoftonline.com/"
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
            f"HTTP {response.status_code}. "
            "Check the app registration, API permissions, "
            "client secret, and scope."
        )

    result = response.json()

    access_token = result.get("access_token")

    if not access_token:
        raise RuntimeError(
            "No access token was returned by Microsoft Entra ID."
        )

    return access_token


# ============================================================
# AUTHENTICATION HEADERS
# ============================================================

def build_headers():

    headers = {
        "Accept": "application/json",
        "User-Agent": "Streamlit-Material-FLOC/1.0"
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
# API REQUEST
# ============================================================

def get_floc_data(material_number, country):

    headers = build_headers()

    params = {
        "materialNumber": str(material_number).strip(),
        "country": country
    }

    response = requests.get(
        API_URL,
        headers=headers,
        params=params,
        timeout=TIMEOUT,
        allow_redirects=False
    )

    # Avoid displaying sensitive response content.

    if response.status_code == 401:

        raise PermissionError(
            "HTTP 401 - Unauthorized. "
            "The API did not accept the authentication credentials. "
            "Check the token, token expiry, audience, and permissions."
        )

    if response.status_code == 403:

        raise PermissionError(
            "HTTP 403 - Forbidden. "
            "The API rejected this request. "
            "Possible causes include missing API permissions, "
            "incorrect token audience, corporate network restrictions, "
            "IP allowlisting, or unsupported authentication."
        )

    if response.status_code in [301, 302, 303, 307, 308]:

        raise PermissionError(
            "The API redirected the request. "
            "This may indicate an interactive corporate SSO login "
            "that cannot be completed by a backend requests call."
        )

    if response.status_code == 404:

        raise RuntimeError(
            "HTTP 404 - API endpoint not found. "
            "Check the endpoint path."
        )

    if response.status_code == 429:

        raise RuntimeError(
            "HTTP 429 - API rate limit exceeded. "
            "Please retry later."
        )

    if response.status_code >= 500:

        raise RuntimeError(
            f"API server error: HTTP {response.status_code}"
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
# NORMALIZE JSON RESPONSE
# ============================================================

def find_records(data):

    if isinstance(data, list):

        if not data:
            return []

        if all(isinstance(item, dict) for item in data):

            return data

        return []

    if isinstance(data, dict):

        # Direct functional-location record
        if any(
            key in data
            for key in [
                "FLOCLabel",
                "flocLabel",
                "FLOCCriticality",
                "flocCriticality"
            ]
        ):
            return [data]

        # Search nested API response structures
        preferred_keys = [
            "data",
            "items",
            "results",
            "content",
            "functionalLocations",
            "flocInfo",
            "locations",
            "records"
        ]

        for key in preferred_keys:

            if key in data:

                records = find_records(data[key])

                if records:
                    return records

        # Search remaining nested objects
        for value in data.values():

            if isinstance(value, (dict, list)):

                records = find_records(value)

                if records:
                    return records

    return []


def normalize_data(data):

    records = find_records(data)

    if not records:
        return pd.DataFrame()

    df = pd.json_normalize(records)

    # Normalize common field-name variations
    rename_map = {
        "flocLabel": "FLOCLabel",
        "flocCriticality": "FLOCCriticality",
        "floc_label": "FLOCLabel",
        "floc_criticality": "FLOCCriticality"
    }

    df = df.rename(columns=rename_map)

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
            sheet_name="Functional Locations"
        )

        worksheet = writer.sheets[
            "Functional Locations"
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
# INITIALIZE SESSION STATE
# ============================================================

if "floc_data" not in st.session_state:
    st.session_state["floc_data"] = None

if "last_material" not in st.session_state:
    st.session_state["last_material"] = None

if "last_country" not in st.session_state:
    st.session_state["last_country"] = None

if "last_refresh" not in st.session_state:
    st.session_state["last_refresh"] = None


# ============================================================
# SIDEBAR
# ============================================================

with st.sidebar:

    st.header("API Connection")

    st.write("Authentication method")

    st.info(AUTH_METHOD.upper())

    st.write("API Endpoint")

    st.code(API_ENDPOINT)

    st.write("Connection Status")

    st.caption(
        "Connection is tested when material data is requested."
    )

    if st.session_state["last_refresh"]:

        st.success("Last request successful")

        st.caption(
            st.session_state["last_refresh"]
        )

    st.divider()

    if st.button(
        "Clear Retrieved Data",
        use_container_width=True
    ):

        st.session_state["floc_data"] = None
        st.session_state["last_material"] = None
        st.session_state["last_country"] = None
        st.session_state["last_refresh"] = None

        st.rerun()


# ============================================================
# MATERIAL SEARCH
# ============================================================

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
        index=0
    )


retrieve = st.button(
    "Retrieve Functional Locations",
    type="primary"
)


# ============================================================
# EXECUTE REQUEST
# ============================================================

if retrieve:

    material_number = material_number.strip()

    if not material_number:

        st.warning(
            "Please enter a material number."
        )

    else:

        try:

            with st.spinner(
                "Connecting to the material API..."
            ):

                response_data = get_floc_data(
                    material_number,
                    country
                )

                df = normalize_data(
                    response_data
                )

            if df.empty:

                st.session_state["floc_data"] = None

                st.warning(
                    "The API responded successfully, "
                    "but no functional-location records "
                    "were identified in the JSON response."
                )

                with st.expander(
                    "Inspect JSON structure"
                ):

                    st.json(response_data)

            else:

                st.session_state["floc_data"] = df

                st.session_state[
                    "last_material"
                ] = material_number

                st.session_state[
                    "last_country"
                ] = country

                st.session_state[
                    "last_refresh"
                ] = datetime.now(
                    timezone.utc
                ).strftime(
                    "%Y-%m-%d %H:%M:%S UTC"
                )

                st.success(
                    f"Successfully retrieved "
                    f"{len(df)} functional locations."
                )

        except PermissionError as error:

            st.error(str(error))

            st.warning(
                "The request was rejected by the API. "
                "Changing Streamlit display settings "
                "will not resolve an authentication "
                "or corporate network restriction."
            )

            with st.expander(
                "How to resolve API access"
            ):

                st.markdown(
                    """
                    **1. Check browser authentication**

                    Open Chrome DevTools:

                    - Network
                    - Select `floc-info`
                    - Headers
                    - Request Headers

                    Identify whether the API uses:

                    - Authorization Bearer token
                    - API key
                    - Corporate session cookie
                    - Microsoft Entra ID

                    Do not share token or cookie values.

                    **2. Check token permissions**

                    Confirm that the token is:

                    - Valid
                    - Not expired
                    - Issued for the correct API audience
                    - Authorized to read material information

                    **3. Check network access**

                    If the API is restricted to the
                    corporate network, Streamlit Community
                    Cloud may not be authorized to access it.

                    Ask the API owner whether an approved
                    service-to-service connection is available.

                    **4. Recommended authentication**

                    For production, use an approved
                    Microsoft Entra ID application identity
                    if the API supports client credentials.
                    """
                )

        except requests.exceptions.Timeout:

            st.error(
                "Connection timeout. "
                "The API did not respond within "
                f"{TIMEOUT} seconds."
            )

        except requests.exceptions.ConnectionError:

            st.error(
                "Unable to connect to the API. "
                "Check DNS resolution, network access, "
                "firewall rules, and corporate VPN requirements."
            )

        except requests.exceptions.RequestException as error:

            st.error(
                f"API request failed: {error}"
            )

        except Exception as error:

            st.error(str(error))


# ============================================================
# DISPLAY RETRIEVED DATA
# ============================================================

if st.session_state["floc_data"] is not None:

    df = st.session_state["floc_data"].copy()

    st.divider()

    st.subheader(
        "Functional Location Information"
    )

    st.caption(
        f"Material: {st.session_state['last_material']} | "
        f"Country: {st.session_state['last_country']}"
    )

    # ========================================================
    # FILTERS
    # ========================================================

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
                default=site_options
            )

            df = df[
                df["Site"].isin(selected_sites)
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
                default=criticality_options
            )

            df = df[
                df["FLOCCriticality"].isin(
                    selected_criticalities
                )
            ]

    # ========================================================
    # KPI CARDS
    # ========================================================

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

    # ========================================================
    # DATA TABLE
    # ========================================================

    st.subheader("Functional Location Details")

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

    # ========================================================
    # SITE SUMMARY
    # ========================================================

    if "Site" in df.columns and not df.empty:

        st.subheader(
            "Functional Locations by Site"
        )

        site_summary = (
            df.groupby("Site")
            .size()
            .reset_index(name="Total FLOC")
            .sort_values(
                "Total FLOC",
                ascending=False
            )
        )

        st.bar_chart(
            site_summary.set_index("Site")
        )

    # ========================================================
    # EXCEL DOWNLOAD
    # ========================================================

    st.divider()

    excel_data = export_to_excel(df)

    st.download_button(
        label="Download Functional Locations",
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
