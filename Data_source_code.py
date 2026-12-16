import streamlit as st
import pandas as pd
import requests
import re
from io import BytesIO
from datetime import datetime, timezone

# ============================================================
# STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Material Management Overview",
    page_icon="📦",
    layout="wide"
)

st.title("Material Management Overview")

# ============================================================
# API CONFIGURATION
# ============================================================

BASE_URL = "https://azrpscefappgwweb.scef.iasp.tgscloud.net"

FLOC_API = f"{BASE_URL}/api/v1/material/floc-info"

PRICE_API = f"{BASE_URL}/api/v1/material/material-price"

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
API_KEY_HEADER = get_secret("API_KEY_HEADER", "x-api-key")
SESSION_COOKIE = get_secret("SESSION_COOKIE", "")

TENANT_ID = get_secret("AZURE_TENANT_ID", "")
CLIENT_ID = get_secret("AZURE_CLIENT_ID", "")
CLIENT_SECRET = get_secret("AZURE_CLIENT_SECRET", "")
API_SCOPE = get_secret("AZURE_API_SCOPE", "")

# ============================================================
# MICROSOFT ENTRA ID AUTHENTICATION
# ============================================================

@st.cache_data(ttl=240, show_spinner=False)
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
        raise PermissionError(
            f"Microsoft Entra authentication failed: "
            f"HTTP {response.status_code}. "
            "Verify application permissions and API scope."
        )

    token = response.json().get("access_token")

    if not token:
        raise RuntimeError(
            "Microsoft Entra ID did not return an access token."
        )

    return token


# ============================================================
# AUTHENTICATION HEADERS
# ============================================================

def build_headers():

    headers = {
        "Accept": "application/json",
        "User-Agent": "Streamlit-Material-Management/1.0"
    }

    if AUTH_METHOD == "bearer":

        if not API_TOKEN:
            raise ValueError(
                "Missing API_TOKEN in Streamlit Secrets."
            )

        headers["Authorization"] = f"Bearer {API_TOKEN}"

    elif AUTH_METHOD == "entra":

        token = get_entra_token(
            TENANT_ID,
            CLIENT_ID,
            CLIENT_SECRET,
            API_SCOPE
        )

        headers["Authorization"] = f"Bearer {token}"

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
            f"Unsupported authentication method: {AUTH_METHOD}"
        )

    return headers


# ============================================================
# GENERIC API REQUEST
# ============================================================

def call_api(endpoint, params):

    response = requests.get(
        endpoint,
        headers=build_headers(),
        params=params,
        timeout=TIMEOUT,
        allow_redirects=False
    )

    if response.status_code == 401:
        raise PermissionError(
            "HTTP 401: Authentication failed. "
            "Check the token, expiry, audience and permissions."
        )

    if response.status_code == 403:
        raise PermissionError(
            "HTTP 403: Access forbidden. "
            "The API may require additional permissions "
            "or access from the corporate network."
        )

    if response.status_code in [301, 302, 303, 307, 308]:
        raise PermissionError(
            "The API redirected the request. "
            "Interactive corporate SSO may be required."
        )

    response.raise_for_status()

    content_type = response.headers.get(
        "Content-Type", ""
    ).lower()

    if "json" not in content_type:
        raise ValueError(
            "The API response is not JSON."
        )

    return response.json()


# ============================================================
# FUNCTIONAL LOCATION API
# ============================================================

def get_floc_data(material_number, country):

    params = {
        "materialNumber": material_number,
        "country": country
    }

    return call_api(FLOC_API, params)


# ============================================================
# MATERIAL PRICE API
# ============================================================

def get_material_price(
    material_number,
    country,
    plant_id
):

    params = {
        "materialNumber": material_number,
        "country": country,
        "plantId": plant_id
    }

    return call_api(PRICE_API, params)


# ============================================================
# JSON NORMALIZATION
# ============================================================

def normalize_key(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def find_records(data, expected_fields):

    expected = {
        normalize_key(field)
        for field in expected_fields
    }

    if isinstance(data, list):

        if not data:
            return []

        if all(isinstance(item, dict) for item in data):

            if any(
                expected.intersection(
                    normalize_key(k) for k in item.keys()
                )
                for item in data
            ):
                return data

        for item in data:
            records = find_records(item, expected_fields)
            if records:
                return records

    elif isinstance(data, dict):

        keys = {
            normalize_key(k)
            for k in data.keys()
        }

        if expected.intersection(keys):
            return [data]

        for value in data.values():

            if isinstance(value, (dict, list)):

                records = find_records(
                    value,
                    expected_fields
                )

                if records:
                    return records

    return []


def standardize_columns(df, aliases):

    if df.empty:
        return df

    rename_map = {}

    normalized_aliases = {
        normalize_key(alias): target
        for alias, target in aliases.items()
    }

    for column in df.columns:

        normalized = normalize_key(column)

        if normalized in normalized_aliases:
            rename_map[column] = normalized_aliases[normalized]

    df = df.rename(columns=rename_map)

    # Avoid duplicate column names after renaming
    df = df.loc[:, ~df.columns.duplicated()]

    return df


# ============================================================
# FUNCTIONAL LOCATION NORMALIZATION
# ============================================================

def normalize_floc(data):

    records = find_records(
        data,
        [
            "FLOCLabel",
            "flocLabel",
            "floc_label"
        ]
    )

    if not records:
        return pd.DataFrame()

    df = pd.json_normalize(records)

    aliases = {
        "FLOCLabel": "FLOCLabel",
        "flocLabel": "FLOCLabel",
        "floc_label": "FLOCLabel",
        "FLOCCriticality": "FLOCCriticality",
        "flocCriticality": "FLOCCriticality",
        "floc_criticality": "FLOCCriticality"
    }

    df = standardize_columns(df, aliases)

    if "FLOCLabel" not in df.columns:
        return pd.DataFrame()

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

    if "FLOCCriticality" not in df.columns:
        df["FLOCCriticality"] = "Not specified"

    df["FLOCCriticality"] = (
        df["FLOCCriticality"]
        .fillna("Not specified")
        .astype(str)
    )

    return df


# ============================================================
# NUMERIC CONVERSION
# ============================================================

def parse_number(value):

    if pd.isna(value):
        return float("nan")

    if isinstance(value, (int, float)):
        return float(value)

    text_value = str(value).strip()

    if not text_value:
        return float("nan")

    text_value = re.sub(
        r"[^\d,.\-]",
        "",
        text_value
    )

    if not text_value:
        return float("nan")

    # Support both 1,234.56 and 1.234,56 formats
    if "," in text_value and "." in text_value:

        if text_value.rfind(",") > text_value.rfind("."):
            text_value = text_value.replace(".", "")
            text_value = text_value.replace(",", ".")
        else:
            text_value = text_value.replace(",", "")

    elif "," in text_value:

        parts = text_value.split(",")

        if len(parts) == 2 and len(parts[-1]) <= 2:
            text_value = text_value.replace(",", ".")
        elif len(parts) == 2 and len(parts[-1]) == 3:
            text_value = text_value.replace(",", "")
        else:
            text_value = text_value.replace(",", ".")

    elif "." in text_value:

        parts = text_value.split(".")

        if len(parts) > 2:
            text_value = "".join(parts[:-1]) + "." + parts[-1]

    try:
        return float(text_value)
    except ValueError:
        return float("nan")


# ============================================================
# MATERIAL PRICE NORMALIZATION
# ============================================================

def normalize_price(data):

    records = find_records(
        data,
        [
            "companyCode",
            "valuationType",
            "stockQuantity",
            "stockValue",
            "price",
            "prices",
            "priceController"
        ]
    )

    if not records:
        return pd.DataFrame()

    df = pd.json_normalize(records)

    aliases = {
        "companyCode": "Company Code",
        "company_code": "Company Code",
        "plant": "Plant",
        "plantId": "Plant",
        "valuationType": "Valuation Type",
        "valuation_type": "Valuation Type",
        "stockQuantity": "Stock Quantity",
        "stock_quantity": "Stock Quantity",
        "quantity": "Stock Quantity",
        "prices": "Price USD",
        "price": "Price USD",
        "priceUSD": "Price USD",
        "materialPrice": "Price USD",
        "priceController": "Price Controller",
        "priceControl": "Price Controller",
        "stockValue": "Stock Value USD",
        "stock_value": "Stock Value USD",
        "stockValueUSD": "Stock Value USD"
    }

    df = standardize_columns(df, aliases)

    numeric_columns = [
        "Stock Quantity",
        "Price USD",
        "Stock Value USD"
    ]

    for column in numeric_columns:

        if column not in df.columns:
            df[column] = float("nan")

        df[column] = df[column].apply(parse_number)

    return df


# ============================================================
# PRICE SELECTION LOGIC
# ============================================================

def select_material_price(df):

    if df.empty:
        return df

    df = df.copy()

    quantity = df["Stock Quantity"].fillna(0)
    stock_value = df["Stock Value USD"].fillna(0)

    df["Has Stock"] = (
        quantity.ne(0) |
        stock_value.ne(0)
    )

    # Do not treat missing stock information as confirmed zero
    missing_stock_data = (
        df["Stock Quantity"].isna() &
        df["Stock Value USD"].isna()
    )

    df["Price Selection"] = "Not Selected"

    # Select only records with non-zero quantity OR value
    df.loc[
        df["Has Stock"],
        "Price Selection"
    ] = "Selected"

    # If only one valuation exists, select it
    if len(df) == 1:
        df.loc[:, "Price Selection"] = "Selected"

    # If multiple valuations have no stock, do not guess
    elif not df["Has Stock"].any():

        df.loc[
            :,
            "Price Selection"
        ] = "No Stock - Review"

    # Flag unknown stock data
    df.loc[
        missing_stock_data & (len(df) > 1),
        "Price Selection"
    ] = "Stock Data Missing"

    return df


# ============================================================
# EXCEL EXPORT
# ============================================================

def export_excel(
    floc_df,
    price_df,
    selected_price_df
):

    output = BytesIO()

    with pd.ExcelWriter(
        output,
        engine="openpyxl"
    ) as writer:

        sheets = {
            "Functional Locations": floc_df,
            "All Material Prices": price_df,
            "Selected Prices": selected_price_df
        }

        for sheet_name, dataframe in sheets.items():

            dataframe.to_excel(
                writer,
                sheet_name=sheet_name,
                index=False
            )

            worksheet = writer.sheets[sheet_name]

            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = worksheet.dimensions

            for column_cells in worksheet.columns:

                column_letter = column_cells[0].column_letter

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
    "floc_df": pd.DataFrame(),
    "price_df": pd.DataFrame(),
    "last_material": None,
    "last_country": None,
    "last_plant": None,
    "last_refresh": None,
    "floc_error": None,
    "price_error": None
}

for key, value in defaults.items():

    if key not in st.session_state:
        st.session_state[key] = value


# ============================================================
# SIDEBAR
# ============================================================

with st.sidebar:

    st.header("API Connection")

    st.info(
        f"Authentication: {AUTH_METHOD.upper()}"
    )

    st.caption("Functional Location API")
    st.code("/api/v1/material/floc-info")

    st.caption("Material Price API")
    st.code("/api/v1/material/material-price")

    if st.session_state["last_refresh"]:

        st.success("Last retrieval completed")

        st.caption(
            st.session_state["last_refresh"]
        )

    st.divider()

    if st.button(
        "Clear Retrieved Data",
        use_container_width=True
    ):

        for key, value in defaults.items():
            st.session_state[key] = value

        st.rerun()


# ============================================================
# MATERIAL SEARCH
# ============================================================

col1, col2, col3 = st.columns([2, 1, 1])

with col1:

    material_number = st.text_input(
        "Material Number",
        value="1300035"
    )

with col2:

    country = st.selectbox(
        "Country",
        ["Angola"]
    )

with col3:

    plant_id = st.text_input(
        "Plant ID",
        value="AO60"
    )


retrieve = st.button(
    "Retrieve Material Information",
    type="primary"
)


# ============================================================
# RETRIEVE API DATA
# ============================================================

if retrieve:

    material_number = material_number.strip()
    plant_id = plant_id.strip().upper()

    if not material_number or not plant_id:

        st.warning(
            "Please enter Material Number and Plant ID."
        )

    else:

        st.session_state["floc_df"] = pd.DataFrame()
        st.session_state["price_df"] = pd.DataFrame()
        st.session_state["floc_error"] = None
        st.session_state["price_error"] = None

        st.session_state["last_material"] = material_number
        st.session_state["last_country"] = country
        st.session_state["last_plant"] = plant_id

        # Functional Location
        try:

            with st.spinner(
                "Retrieving Functional Locations..."
            ):

                floc_data = get_floc_data(
                    material_number,
                    country
                )

                st.session_state["floc_df"] = (
                    normalize_floc(floc_data)
                )

        except Exception as error:

            st.session_state["floc_error"] = str(error)

        # Material Price
        try:

            with st.spinner(
                "Retrieving Material Prices..."
            ):

                price_data = get_material_price(
                    material_number,
                    country,
                    plant_id
                )

                price_df = normalize_price(price_data)

                if not price_df.empty:

                    price_df = select_material_price(
                        price_df
                    )

                st.session_state["price_df"] = price_df

        except Exception as error:

            st.session_state["price_error"] = str(error)

        st.session_state["last_refresh"] = (
            datetime.now(timezone.utc)
            .strftime("%Y-%m-%d %H:%M:%S UTC")
        )


# ============================================================
# DATA TABS
# ============================================================

tab1, tab2, tab3 = st.tabs([
    "Functional Locations",
    "Material Prices",
    "Combined Overview"
])


# ============================================================
# TAB 1 - FUNCTIONAL LOCATIONS
# ============================================================

with tab1:

    st.subheader("Functional Location Information")

    if st.session_state["floc_error"]:

        st.error(st.session_state["floc_error"])

    floc_df = st.session_state["floc_df"].copy()

    if not floc_df.empty:

        col1, col2, col3 = st.columns(3)

        with col1:

            st.metric(
                "Total Functional Locations",
                len(floc_df)
            )

        with col2:

            st.metric(
                "Total Sites",
                floc_df["Site"].nunique()
            )

        with col3:

            vital_count = (
                floc_df["FLOCCriticality"]
                .str.lower()
                .str.strip()
                .eq("vital")
                .sum()
            )

            st.metric(
                "Vital Locations",
                int(vital_count)
            )

        sites = sorted(
            floc_df["Site"].dropna().unique()
        )

        selected_sites = st.multiselect(
            "Filter by Site",
            sites,
            default=sites
        )

        filtered_floc = floc_df[
            floc_df["Site"].isin(selected_sites)
        ]

        st.dataframe(
            filtered_floc,
            use_container_width=True,
            hide_index=True
        )

        if not filtered_floc.empty:

            site_summary = (
                filtered_floc.groupby("Site")
                .size()
                .reset_index(name="Total FLOC")
            )

            st.bar_chart(
                site_summary.set_index("Site")
            )

    elif not st.session_state["floc_error"]:

        st.info(
            "Retrieve a material to display Functional Locations."
        )


# ============================================================
# TAB 2 - MATERIAL PRICES
# ============================================================

with tab2:

    st.subheader("Material Price Information")

    if st.session_state["price_error"]:

        st.error(st.session_state["price_error"])

    price_df = st.session_state["price_df"].copy()

    if not price_df.empty:

        selected_df = price_df[
            price_df["Price Selection"] == "Selected"
        ].copy()

        col1, col2, col3 = st.columns(3)

        with col1:

            st.metric(
                "Total Valuation Records",
                len(price_df)
            )

        with col2:

            st.metric(
                "Selected Price Records",
                len(selected_df)
            )

        with col3:

            st.metric(
                "Total Selected Stock Value USD",
                f"{selected_df['Stock Value USD'].sum():,.2f}"
            )

        st.markdown("### Selected Material Price")

        if not selected_df.empty:

            st.dataframe(
                selected_df,
                use_container_width=True,
                hide_index=True
            )

            if len(selected_df) == 1:

                selected_price = selected_df[
                    "Price USD"
                ].iloc[0]

                if pd.notna(selected_price):

                    st.metric(
                        "Selected Material Price USD",
                        f"{selected_price:,.2f}"
                    )

            else:

                st.warning(
                    "Multiple valuation records have non-zero "
                    "stock quantity or stock value. "
                    "All qualifying records are retained."
                )

        else:

            st.warning(
                "No material price was selected. "
                "Review stock quantities and values."
            )

        st.markdown("### All Material Valuations")

        st.dataframe(
            price_df,
            use_container_width=True,
            hide_index=True
        )

    elif not st.session_state["price_error"]:

        st.info(
            "Retrieve a material to display Material Prices."
        )


# ============================================================
# TAB 3 - COMBINED OVERVIEW
# ============================================================

with tab3:

    st.subheader("Material Combined Overview")

    floc_df = st.session_state["floc_df"].copy()
    price_df = st.session_state["price_df"].copy()

    if (
        not floc_df.empty
        or not price_df.empty
    ):

        st.markdown(
            f"**Material Number:** "
            f"{st.session_state['last_material']}"
        )

        st.markdown(
            f"**Country:** "
            f"{st.session_state['last_country']}"
        )

        st.markdown(
            f"**Plant:** "
            f"{st.session_state['last_plant']}"
        )

        selected_df = pd.DataFrame()

        if not price_df.empty:

            selected_df = price_df[
                price_df["Price Selection"] == "Selected"
            ].copy()

        col1, col2, col3 = st.columns(3)

        with col1:

            st.metric(
                "Functional Locations",
                len(floc_df)
            )

        with col2:

            st.metric(
                "Selected Valuations",
                len(selected_df)
            )

        with col3:

            st.metric(
                "Selected Stock Value USD",
                f"{selected_df['Stock Value USD'].sum():,.2f}"
                if not selected_df.empty
                else "0.00"
            )

        st.markdown("### Selected Material Prices")

        if not selected_df.empty:

            st.dataframe(
                selected_df,
                use_container_width=True,
                hide_index=True
            )

        st.markdown("### Functional Locations")

        if not floc_df.empty:

            st.dataframe(
                floc_df,
                use_container_width=True,
                hide_index=True
            )

        st.divider()

        excel_data = export_excel(
            floc_df,
            price_df,
            selected_df
        )

        st.download_button(
            label="Download Complete Material Information",
            data=excel_data,
            file_name=(
                f"Material_"
                f"{st.session_state['last_material']}_Overview.xlsx"
            ),
            mime=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
            use_container_width=True
        )

    else:

        st.info(
            "Retrieve material information to display "
            "the combined overview."
        )
