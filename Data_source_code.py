import streamlit as st
import pandas as pd
import requests
import json
import re
import time

from io import BytesIO
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ============================================================
# 1. STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Material Stock and Price Overview",
    page_icon="📦",
    layout="wide"
)

st.title("Material Stock and Price Overview")

st.caption(
    "Material availability, stock valuation, "
    "selected material prices and PostgreSQL integration"
)

# ============================================================
# 2. API CONFIGURATION
# ============================================================

BASE_URL = (
    "https://azrpscefappgwweb.scef.iasp.tgscloud.net"
)

AVAILABILITY_API = (
    f"{BASE_URL}/api/v1/material/availability-on-stock"
)

PRICE_API = (
    f"{BASE_URL}/api/v1/material/material-price"
)

FLOC_API = (
    f"{BASE_URL}/api/v1/material/floc-info"
)

TIMEOUT = 60

# ============================================================
# 3. STREAMLIT SECRETS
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

DATABASE_URL = get_secret(
    "DATABASE_URL",
    ""
)

# The exact POST body must match the successful browser request.
#
# Example Streamlit Secrets:
#
# AVAILABILITY_PAYLOAD = '{"country":"Angola"}'
#
# If the browser sends additional filters or pagination,
# include them in this JSON configuration.

AVAILABILITY_PAYLOAD = get_secret(
    "AVAILABILITY_PAYLOAD",
    '{"country":"Angola"}'
)

# ============================================================
# 4. MICROSOFT ENTRA ID AUTHENTICATION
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
            f"HTTP {response.status_code}."
        )

    token = response.json().get("access_token")

    if not token:

        raise RuntimeError(
            "Microsoft Entra ID did not return an access token."
        )

    return token


# ============================================================
# 5. AUTHENTICATION HEADERS
# ============================================================

def build_headers():

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Streamlit-Material-Overview/1.0"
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
# 6. HTTP SESSION
# ============================================================

def create_session():

    session = requests.Session()

    retry_strategy = Retry(
        total=2,
        backoff_factor=1,
        status_forcelist=[429, 502, 503, 504],
        allowed_methods=["GET"]
    )

    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=10,
        pool_maxsize=10
    )

    session.mount("https://", adapter)

    return session


# ============================================================
# 7. GENERIC API REQUEST
# ============================================================

def call_api(
    endpoint,
    method="GET",
    params=None,
    payload=None
):

    headers = build_headers()

    with create_session() as session:

        if method.upper() == "POST":

            response = session.post(
                endpoint,
                headers=headers,
                params=params,
                json=payload,
                timeout=TIMEOUT,
                allow_redirects=False
            )

        else:

            response = session.get(
                endpoint,
                headers=headers,
                params=params,
                timeout=TIMEOUT,
                allow_redirects=False
            )

    if response.status_code == 401:

        raise PermissionError(
            "HTTP 401: Authentication failed. "
            "Check the access token and API permissions."
        )

    if response.status_code == 403:

        raise PermissionError(
            "HTTP 403: API access forbidden. "
            "Check corporate network access, "
            "token permissions and API authorization."
        )

    if response.status_code in [
        301, 302, 303, 307, 308
    ]:

        raise PermissionError(
            "API redirected the request. "
            "Interactive corporate authentication may be required."
        )

    response.raise_for_status()

    content_type = response.headers.get(
        "Content-Type",
        ""
    ).lower()

    if "json" not in content_type:

        raise ValueError(
            "The API did not return JSON. "
            "Check the endpoint and authentication."
        )

    return response.json()


# ============================================================
# 8. MATERIAL AVAILABILITY API
# ============================================================

def get_material_availability():

    try:

        payload = json.loads(
            AVAILABILITY_PAYLOAD
        )

    except json.JSONDecodeError:

        raise ValueError(
            "AVAILABILITY_PAYLOAD is not valid JSON."
        )

    return call_api(
        endpoint=AVAILABILITY_API,
        method="POST",
        payload=payload
    )


# ============================================================
# 9. MATERIAL PRICE API
# ============================================================

def get_material_price(
    material_number,
    country,
    plant_id
):

    params = {
        "materialNumber": str(material_number),
        "country": country,
        "plantId": str(plant_id)
    }

    return call_api(
        endpoint=PRICE_API,
        method="GET",
        params=params
    )


# ============================================================
# 10. JSON NORMALIZATION UTILITIES
# ============================================================

def normalize_key(value):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower()
    )


def find_records(data, expected_fields):

    expected = {
        normalize_key(field)
        for field in expected_fields
    }

    if isinstance(data, list):

        if not data:
            return []

        if all(
            isinstance(item, dict)
            for item in data
        ):

            matching = any(
                expected.intersection(
                    normalize_key(key)
                    for key in item.keys()
                )
                for item in data
            )

            if matching:
                return data

        for item in data:

            result = find_records(
                item,
                expected_fields
            )

            if result:
                return result

    elif isinstance(data, dict):

        keys = {
            normalize_key(key)
            for key in data.keys()
        }

        if expected.intersection(keys):
            return [data]

        preferred_keys = [
            "data",
            "items",
            "results",
            "content",
            "records",
            "materials",
            "materialList",
            "materialPrices"
        ]

        for key in preferred_keys:

            if key in data:

                result = find_records(
                    data[key],
                    expected_fields
                )

                if result:
                    return result

        for value in data.values():

            if isinstance(value, (dict, list)):

                result = find_records(
                    value,
                    expected_fields
                )

                if result:
                    return result

    return []


def standardize_columns(df, aliases):

    if df.empty:
        return df

    alias_map = {
        normalize_key(alias): target
        for alias, target in aliases.items()
    }

    rename_map = {}

    for column in df.columns:

        normalized = normalize_key(column)

        if normalized in alias_map:

            rename_map[column] = (
                alias_map[normalized]
            )

    df = df.rename(columns=rename_map)

    df = df.loc[
        :,
        ~df.columns.duplicated()
    ]

    return df


# ============================================================
# 11. NORMALIZE MATERIAL AVAILABILITY
# ============================================================

def normalize_availability(data):

    records = find_records(
        data,
        [
            "materialNumber",
            "materialNo",
            "material",
            "materialCode",
            "plantCode",
            "plantId"
        ]
    )

    if not records:

        return pd.DataFrame()

    df = pd.json_normalize(records)

    aliases = {

        "materialNumber": "Material Number",
        "materialNo": "Material Number",
        "materialCode": "Material Number",
        "material": "Material Number",
        "materialN": "Material Number",

        "materialDescription": "Material Description",
        "description": "Material Description",

        "manufacturerName": "Manufacturer Name",
        "manufacturer": "Manufacturer Name",

        "manufacturerPN": "Manufacturer P/N",
        "manufacturerPartNumber": "Manufacturer P/N",

        "materialGroup": "Material Group",

        "materialDiscipline": "Material Discipline",
        "discipline": "Material Discipline",

        "unit": "Unit",
        "baseUnit": "Unit",

        "materialRegime": "Material Regime",
        "regime": "Material Regime",

        "criticality": "Criticality",

        "plantCode": "Plant Code",
        "plantId": "Plant Code",

        "plant": "Plant",

        "criticalPart": "Critical Part",

        "storageBin": "Storage Bin",

        "fasd": "FASD",

        "availabilityStatus": "Availability Status",

        "blockingStatus": "Blocking Status"
    }

    df = standardize_columns(
        df,
        aliases
    )

    if "Material Number" not in df.columns:

        raise ValueError(
            "Material Number column not found "
            "in availability API response."
        )

    if "Plant Code" not in df.columns:

        raise ValueError(
            "Plant Code column not found "
            "in availability API response."
        )

    df["Material Number"] = (
        df["Material Number"]
        .astype("string")
        .str.strip()
    )

    df["Plant Code"] = (
        df["Plant Code"]
        .astype("string")
        .str.strip()
        .str.upper()
    )

    df = df.dropna(
        subset=[
            "Material Number",
            "Plant Code"
        ]
    )

    df = df[
        df["Material Number"].ne("") &
        df["Plant Code"].ne("")
    ]

    return df.reset_index(drop=True)


# ============================================================
# 12. NUMERIC CONVERSION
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

    if "," in text_value and "." in text_value:

        if text_value.rfind(",") > text_value.rfind("."):

            text_value = (
                text_value
                .replace(".", "")
                .replace(",", ".")
            )

        else:

            text_value = text_value.replace(",", "")

    elif "," in text_value:

        parts = text_value.split(",")

        if (
            len(parts) == 2
            and len(parts[-1]) <= 2
        ):

            text_value = text_value.replace(",", ".")

        elif (
            len(parts) == 2
            and len(parts[-1]) == 3
        ):

            text_value = text_value.replace(",", "")

        else:

            text_value = text_value.replace(",", ".")

    elif text_value.count(".") > 1:

        parts = text_value.split(".")

        text_value = (
            "".join(parts[:-1])
            + "."
            + parts[-1]
        )

    try:
        return float(text_value)

    except ValueError:
        return float("nan")


# ============================================================
# 13. NORMALIZE MATERIAL PRICE
# ============================================================

def normalize_price(data):

    records = find_records(
        data,
        [
            "valuationType",
            "stockQuantity",
            "stockValue",
            "materialPrice",
            "prices",
            "priceController"
        ]
    )

    if not records:

        return pd.DataFrame()

    df = pd.json_normalize(records)

    aliases = {

        "companyCode": "Company Code",

        "plant": "Plant",
        "plantId": "Plant",
        "plantCode": "Plant",

        "valuationType": "Valuation Type",

        "stockQuantity": "Stock Quantity",

        "prices": "Material Price USD",
        "price": "Material Price USD",
        "priceUSD": "Material Price USD",
        "materialPrice": "Material Price USD",

        "priceController": "Price Controller",
        "priceControl": "Price Controller",

        "stockValue": "Stock Value USD",
        "stockValueUSD": "Stock Value USD"
    }

    df = standardize_columns(
        df,
        aliases
    )

    numeric_columns = [
        "Stock Quantity",
        "Material Price USD",
        "Stock Value USD"
    ]

    for column in numeric_columns:

        if column not in df.columns:
            df[column] = float("nan")

        df[column] = df[column].apply(
            parse_number
        )

    if "Valuation Type" not in df.columns:
        df["Valuation Type"] = None

    if "Company Code" not in df.columns:
        df["Company Code"] = None

    if "Price Controller" not in df.columns:
        df["Price Controller"] = None

    return df


# ============================================================
# 14. PRICE SELECTION RULE
# ============================================================

def select_price(df):

    if df.empty:

        return {
            "Material Price USD": None,
            "Valuation Type": None,
            "Stock Quantity": None,
            "Stock Value USD": None,
            "Company Code": None,
            "Price Controller": None,
            "Price Selection Status": "No Price Data",
            "Selected Valuation Count": 0
        }

    df = df.copy()

    # Rule:
    # Stock Quantity != 0 OR Stock Value != 0

    quantity = df[
        "Stock Quantity"
    ].fillna(0)

    stock_value = df[
        "Stock Value USD"
    ].fillna(0)

    df["Has Stock"] = (
        quantity.ne(0)
        |
        stock_value.ne(0)
    )

    # If only one valuation exists, select it.
    if len(df) == 1:

        selected = df.iloc[0]

        status = "Single Valuation"

        count = 1

    else:

        eligible = df[
            df["Has Stock"]
        ].copy()

        if len(eligible) == 1:

            selected = eligible.iloc[0]

            status = "Selected - Stock Available"

            count = 1

        elif len(eligible) > 1:

            # Multiple qualifying valuations:
            # do not arbitrarily choose one price.

            return {
                "Material Price USD": None,
                "Valuation Type": None,
                "Stock Quantity": None,
                "Stock Value USD": None,
                "Company Code": None,
                "Price Controller": None,
                "Price Selection Status": (
                    "Multiple Active Valuations - Review"
                ),
                "Selected Valuation Count": len(eligible)
            }

        else:

            return {
                "Material Price USD": None,
                "Valuation Type": None,
                "Stock Quantity": None,
                "Stock Value USD": None,
                "Company Code": None,
                "Price Controller": None,
                "Price Selection Status": (
                    "No Non-Zero Stock - Review"
                ),
                "Selected Valuation Count": 0
            }

    return {

        "Material Price USD": selected.get(
            "Material Price USD"
        ),

        "Valuation Type": selected.get(
            "Valuation Type"
        ),

        "Stock Quantity": selected.get(
            "Stock Quantity"
        ),

        "Stock Value USD": selected.get(
            "Stock Value USD"
        ),

        "Company Code": selected.get(
            "Company Code"
        ),

        "Price Controller": selected.get(
            "Price Controller"
        ),

        "Price Selection Status": status,

        "Selected Valuation Count": count
    }


# ============================================================
# 15. RETRIEVE PRICE FOR ONE MATERIAL + PLANT
# ============================================================

def process_material_price(
    material_number,
    plant_code,
    country
):

    result = {
        "Material Number": str(material_number),
        "Plant Code": str(plant_code)
    }

    try:

        raw_data = get_material_price(
            material_number,
            country,
            plant_code
        )

        price_df = normalize_price(raw_data)

        selected = select_price(price_df)

        result.update(selected)

        # Preserve every valuation for audit/review
        if not price_df.empty:

            price_df["Material Number"] = str(
                material_number
            )

            price_df["Plant Code"] = str(
                plant_code
            )

        return result, price_df, None

    except Exception as error:

        result.update({
            "Material Price USD": None,
            "Valuation Type": None,
            "Stock Quantity": None,
            "Stock Value USD": None,
            "Company Code": None,
            "Price Controller": None,
            "Price Selection Status": "API Error",
            "Selected Valuation Count": 0
        })

        error_info = {
            "Material Number": str(material_number),
            "Plant Code": str(plant_code),
            "Error": str(error)
        }

        return result, pd.DataFrame(), error_info


# ============================================================
# 16. BATCH MATERIAL PRICE RETRIEVAL
# ============================================================

def retrieve_all_material_prices(
    availability_df,
    country,
    max_workers=3
):

    # One API request per unique Material + Plant combination

    unique_materials = (
        availability_df[
            [
                "Material Number",
                "Plant Code"
            ]
        ]
        .drop_duplicates()
        .reset_index(drop=True)
    )

    total = len(unique_materials)

    results = []

    all_valuations = []

    errors = []

    progress = st.progress(0)

    status = st.empty()

    completed = 0

    with ThreadPoolExecutor(
        max_workers=max_workers
    ) as executor:

        futures = {}

        for _, row in unique_materials.iterrows():

            future = executor.submit(
                process_material_price,
                row["Material Number"],
                row["Plant Code"],
                country
            )

            futures[future] = (
                row["Material Number"],
                row["Plant Code"]
            )

        for future in as_completed(futures):

            try:

                result, valuation_df, error = (
                    future.result()
                )

                results.append(result)

                if not valuation_df.empty:

                    all_valuations.append(
                        valuation_df
                    )

                if error:
                    errors.append(error)

            except Exception as error:

                material, plant = futures[future]

                errors.append({
                    "Material Number": material,
                    "Plant Code": plant,
                    "Error": str(error)
                })

            completed += 1

            progress.progress(
                completed / max(total, 1)
            )

            status.write(
                f"Processed {completed:,} "
                f"of {total:,} material/plant combinations"
            )

    price_results = pd.DataFrame(results)

    if all_valuations:

        valuation_results = pd.concat(
            all_valuations,
            ignore_index=True
        )

    else:

        valuation_results = pd.DataFrame()

    error_results = pd.DataFrame(errors)

    return (
        price_results,
        valuation_results,
        error_results
    )


# ============================================================
# 17. MERGE MATERIAL LIST WITH PRICES
# ============================================================

def merge_material_prices(
    availability_df,
    price_results
):

    if price_results.empty:

        return availability_df.copy()

    merged = availability_df.merge(
        price_results,
        on=[
            "Material Number",
            "Plant Code"
        ],
        how="left",
        validate="many_to_one"
    )

    return merged


# ============================================================
# 18. POSTGRESQL CONNECTION
# ============================================================

@st.cache_resource
def get_database_engine(database_url):

    from sqlalchemy import create_engine

    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_recycle=1800
    )


# ============================================================
# 19. SAVE MATERIAL DATA TO POSTGRESQL
# ============================================================

def save_to_postgresql(
    material_df,
    valuation_df
):

    if not DATABASE_URL:

        raise ValueError(
            "DATABASE_URL is not configured."
        )

    from sqlalchemy import text

    engine = get_database_engine(
        DATABASE_URL
    )

    # Store the complete material rows as JSONB.
    # This preserves additional fields returned by the API
    # without requiring a schema change for every new column.

    material_records = []

    for _, row in material_df.iterrows():

        record = row.to_dict()

        material_records.append({

            "material_number": str(
                row["Material Number"]
            ),

            "plant_code": str(
                row["Plant Code"]
            ),

            "record_json": json.dumps(
                record,
                default=str,
                allow_nan=False
            ) if not any(
                pd.isna(v)
                for v in record.values()
                if not isinstance(v, (list, dict))
            ) else json.dumps(
                {
                    k: (
                        None
                        if (
                            not isinstance(v, (list, dict))
                            and pd.isna(v)
                        )
                        else v
                    )
                    for k, v in record.items()
                },
                default=str
            )
        })

    with engine.begin() as conn:

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS material_overview (
                id BIGSERIAL PRIMARY KEY,
                material_number TEXT NOT NULL,
                plant_code TEXT NOT NULL,
                record_json JSONB NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS material_valuations (
                id BIGSERIAL PRIMARY KEY,
                material_number TEXT NOT NULL,
                plant_code TEXT NOT NULL,
                valuation_json JSONB NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """))

        # Replace current snapshot atomically.
        # This prevents duplicates after refreshing data.

        conn.execute(
            text("DELETE FROM material_overview")
        )

        conn.execute(
            text("DELETE FROM material_valuations")
        )

        if material_records:

            conn.execute(
                text("""
                    INSERT INTO material_overview (
                        material_number,
                        plant_code,
                        record_json
                    )
                    VALUES (
                        :material_number,
                        :plant_code,
                        CAST(:record_json AS JSONB)
                    )
                """),
                material_records
            )

        if not valuation_df.empty:

            valuation_records = []

            for _, row in valuation_df.iterrows():

                record = {
                    k: (
                        None
                        if (
                            not isinstance(v, (list, dict))
                            and pd.isna(v)
                        )
                        else v
                    )
                    for k, v in row.to_dict().items()
                }

                valuation_records.append({

                    "material_number": str(
                        row["Material Number"]
                    ),

                    "plant_code": str(
                        row["Plant Code"]
                    ),

                    "valuation_json": json.dumps(
                        record,
                        default=str
                    )
                })

            conn.execute(
                text("""
                    INSERT INTO material_valuations (
                        material_number,
                        plant_code,
                        valuation_json
                    )
                    VALUES (
                        :material_number,
                        :plant_code,
                        CAST(:valuation_json AS JSONB)
                    )
                """),
                valuation_records
            )


# ============================================================
# 20. READ MATERIAL DATA FROM POSTGRESQL
# ============================================================

def read_postgresql():

    if not DATABASE_URL:

        raise ValueError(
            "DATABASE_URL is not configured."
        )

    from sqlalchemy import text

    engine = get_database_engine(
        DATABASE_URL
    )

    query = text("""
        SELECT
            record_json
        FROM material_overview
        ORDER BY id
    """)

    with engine.connect() as conn:

        rows = conn.execute(query).fetchall()

    records = [
        row[0]
        for row in rows
    ]

    return pd.json_normalize(records)


# ============================================================
# 21. EXCEL EXPORT
# ============================================================

def export_excel(
    material_df,
    valuation_df,
    error_df
):

    output = BytesIO()

    sheets = {
        "Material Overview": material_df,
        "All Valuations": valuation_df,
        "API Errors": error_df
    }

    with pd.ExcelWriter(
        output,
        engine="openpyxl"
    ) as writer:

        for sheet_name, df in sheets.items():

            df.to_excel(
                writer,
                sheet_name=sheet_name,
                index=False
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
# 22. SESSION STATE
# ============================================================

defaults = {

    "availability_df": pd.DataFrame(),

    "material_df": pd.DataFrame(),

    "valuation_df": pd.DataFrame(),

    "error_df": pd.DataFrame(),

    "last_refresh": None
}

for key, value in defaults.items():

    if key not in st.session_state:

        st.session_state[key] = value


# ============================================================
# 23. SIDEBAR
# ============================================================

with st.sidebar:

    st.header("Configuration")

    country = st.selectbox(
        "Country",
        ["Angola"]
    )

    max_workers = st.slider(
        "Parallel API Requests",
        min_value=1,
        max_value=5,
        value=2
    )

    st.caption(
        "Use low concurrency to avoid "
        "overloading the corporate API."
    )

    st.divider()

    st.info(
        f"Authentication: {AUTH_METHOD.upper()}"
    )

    st.caption("Availability API")

    st.code(
        "/api/v1/material/availability-on-stock"
    )

    st.caption("Material Price API")

    st.code(
        "/api/v1/material/material-price"
    )

    st.divider()

    if st.session_state["last_refresh"]:

        st.success("Last synchronization")

        st.caption(
            st.session_state["last_refresh"]
        )

    if st.button(
        "Clear Session Data",
        use_container_width=True
    ):

        for key, value in defaults.items():

            st.session_state[key] = value

        st.rerun()


# ============================================================
# 24. APPLICATION TABS
# ============================================================

tab1, tab2, tab3, tab4 = st.tabs([

    "Material Overview",

    "Material Prices",

    "PostgreSQL Database",

    "API Errors"

])


# ============================================================
# TAB 1 - MATERIAL OVERVIEW
# ============================================================

with tab1:

    st.subheader(
        "Material Availability and Price Overview"
    )

    col1, col2 = st.columns(2)

    with col1:

        retrieve = st.button(
            "Retrieve All Materials and Prices",
            type="primary",
            use_container_width=True
        )

    with col2:

        load_availability = st.button(
            "Retrieve Material List Only",
            use_container_width=True
        )

    # ========================================================
    # RETRIEVE MATERIAL LIST
    # ========================================================

    if retrieve or load_availability:

        try:

            with st.spinner(
                "Retrieving material availability..."
            ):

                raw_data = get_material_availability()

                availability_df = (
                    normalize_availability(raw_data)
                )

            if availability_df.empty:

                st.warning(
                    "No material records were returned. "
                    "Check the availability API payload."
                )

            else:

                st.session_state[
                    "availability_df"
                ] = availability_df

                st.success(
                    f"Retrieved {len(availability_df):,} "
                    "material availability rows."
                )

                # =================================================
                # RETRIEVE PRICES
                # =================================================

                if retrieve:

                    with st.spinner(
                        "Retrieving material prices..."
                    ):

                        (
                            price_results,
                            valuation_df,
                            error_df
                        ) = retrieve_all_material_prices(
                            availability_df,
                            country,
                            max_workers
                        )

                    material_df = merge_material_prices(
                        availability_df,
                        price_results
                    )

                    st.session_state[
                        "material_df"
                    ] = material_df

                    st.session_state[
                        "valuation_df"
                    ] = valuation_df

                    st.session_state[
                        "error_df"
                    ] = error_df

                else:

                    st.session_state[
                        "material_df"
                    ] = availability_df

                    st.session_state[
                        "valuation_df"
                    ] = pd.DataFrame()

                    st.session_state[
                        "error_df"
                    ] = pd.DataFrame()

                st.session_state[
                    "last_refresh"
                ] = datetime.now(
                    timezone.utc
                ).strftime(
                    "%Y-%m-%d %H:%M:%S UTC"
                )

        except Exception as error:

            st.error(
                f"Material retrieval failed: {error}"
            )

    # ========================================================
    # DISPLAY MATERIAL OVERVIEW
    # ========================================================

    material_df = st.session_state[
        "material_df"
    ].copy()

    if not material_df.empty:

        st.divider()

        # ====================================================
        # FILTERS
        # ====================================================

        col1, col2, col3 = st.columns(3)

        with col1:

            material_search = st.text_input(
                "Search Material Number"
            )

        with col2:

            plant_options = sorted(
                material_df[
                    "Plant Code"
                ].dropna().unique()
            )

            selected_plants = st.multiselect(
                "Plant Code",
                plant_options,
                default=plant_options
            )

        with col3:

            if "Price Selection Status" in material_df.columns:

                status_options = sorted(
                    material_df[
                        "Price Selection Status"
                    ].dropna().unique()
                )

                selected_status = st.multiselect(
                    "Price Selection Status",
                    status_options,
                    default=status_options
                )

            else:

                selected_status = []

        filtered_df = material_df.copy()

        if material_search:

            filtered_df = filtered_df[
                filtered_df[
                    "Material Number"
                ].astype(str).str.contains(
                    material_search,
                    case=False,
                    regex=False
                )
            ]

        filtered_df = filtered_df[
            filtered_df[
                "Plant Code"
            ].isin(selected_plants)
        ]

        if (
            selected_status
            and "Price Selection Status" in filtered_df.columns
        ):

            filtered_df = filtered_df[
                filtered_df[
                    "Price Selection Status"
                ].isin(selected_status)
            ]

        # ====================================================
        # KPI CARDS
        # ====================================================

        kpi1, kpi2, kpi3, kpi4 = st.columns(4)

        with kpi1:

            st.metric(
                "Material Rows",
                f"{len(filtered_df):,}"
            )

        with kpi2:

            st.metric(
                "Unique Materials",
                f"{filtered_df['Material Number'].nunique():,}"
            )

        with kpi3:

            if "Material Price USD" in filtered_df.columns:

                priced_count = (
                    filtered_df[
                        "Material Price USD"
                    ].notna().sum()
                )

            else:

                priced_count = 0

            st.metric(
                "Rows With Price",
                f"{priced_count:,}"
            )

        with kpi4:

            if "Stock Value USD" in filtered_df.columns:

                # Sum distinct Material + Plant combinations
                # to avoid multiplying stock value by storage bins.

                stock_summary = (
                    filtered_df
                    .drop_duplicates(
                        subset=[
                            "Material Number",
                            "Plant Code"
                        ]
                    )
                )

                total_stock_value = (
                    stock_summary[
                        "Stock Value USD"
                    ].sum()
                )

            else:

                total_stock_value = 0

            st.metric(
                "Stock Value USD",
                f"{total_stock_value:,.2f}"
            )

        # ====================================================
        # MATERIAL TABLE
        # ====================================================

        preferred_columns = [

            "Material Number",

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

            "Blocking Status",

            "Material Price USD",

            "Valuation Type",

            "Stock Quantity",

            "Stock Value USD",

            "Price Controller",

            "Company Code",

            "Price Selection Status",

            "Selected Valuation Count"
        ]

        ordered_columns = [
            column
            for column in preferred_columns
            if column in filtered_df.columns
        ]

        remaining_columns = [
            column
            for column in filtered_df.columns
            if column not in ordered_columns
        ]

        filtered_df = filtered_df[
            ordered_columns + remaining_columns
        ]

        st.dataframe(
            filtered_df,
            use_container_width=True,
            hide_index=True,
            height=650
        )

        # ====================================================
        # EXPORT
        # ====================================================

        excel_data = export_excel(
            filtered_df,
            st.session_state["valuation_df"],
            st.session_state["error_df"]
        )

        st.download_button(
            "Download Material Overview With Prices",
            data=excel_data,
            file_name="Material_Stock_Price_Overview.xlsx",
            mime=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
            use_container_width=True
        )

    else:

        st.info(
            "Click 'Retrieve All Materials and Prices' "
            "to load the material database."
        )


# ============================================================
# TAB 2 - MATERIAL PRICES
# ============================================================

with tab2:

    st.subheader(
        "Material Price Valuation Details"
    )

    valuation_df = st.session_state[
        "valuation_df"
    ].copy()

    if not valuation_df.empty:

        material_options = sorted(
            valuation_df[
                "Material Number"
            ].dropna().unique()
        )

        selected_material = st.selectbox(
            "Select Material Number",
            material_options
        )

        selected_df = valuation_df[
            valuation_df[
                "Material Number"
            ] == selected_material
        ].copy()

        if "Stock Quantity" in selected_df.columns:

            selected_df["Has Stock"] = (
                selected_df[
                    "Stock Quantity"
                ].fillna(0).ne(0)
                |
                selected_df[
                    "Stock Value USD"
                ].fillna(0).ne(0)
            )

        st.dataframe(
            selected_df,
            use_container_width=True,
            hide_index=True
        )

        if "Has Stock" in selected_df.columns:

            active_valuations = selected_df[
                selected_df["Has Stock"]
            ]

            st.metric(
                "Valuations With Stock",
                len(active_valuations)
            )

    else:

        st.info(
            "No valuation records loaded."
        )


# ============================================================
# TAB 3 - POSTGRESQL DATABASE
# ============================================================

with tab3:

    st.subheader(
        "PostgreSQL Material Database"
    )

    if not DATABASE_URL:

        st.warning(
            "DATABASE_URL is not configured "
            "in Streamlit Secrets."
        )

    else:

        col1, col2 = st.columns(2)

        with col1:

            save_sql = st.button(
                "Save Current Data to PostgreSQL",
                use_container_width=True
            )

        with col2:

            read_sql = st.button(
                "Read Material Data From PostgreSQL",
                use_container_width=True
            )

        if save_sql:

            material_df = st.session_state[
                "material_df"
            ]

            valuation_df = st.session_state[
                "valuation_df"
            ]

            if material_df.empty:

                st.warning(
                    "Retrieve material information first."
                )

            else:

                try:

                    with st.spinner(
                        "Saving material data..."
                    ):

                        save_to_postgresql(
                            material_df,
                            valuation_df
                        )

                    st.success(
                        "Material data saved successfully "
                        "to PostgreSQL."
                    )

                except Exception as error:

                    st.error(str(error))

        if read_sql:

            try:

                with st.spinner(
                    "Reading PostgreSQL database..."
                ):

                    sql_df = read_postgresql()

                st.session_state[
                    "sql_material_df"
                ] = sql_df

            except Exception as error:

                st.error(str(error))

        if "sql_material_df" in st.session_state:

            sql_df = st.session_state[
                "sql_material_df"
            ]

            st.metric(
                "SQL Material Rows",
                len(sql_df)
            )

            st.dataframe(
                sql_df,
                use_container_width=True,
                hide_index=True
            )


# ============================================================
# TAB 4 - API ERRORS
# ============================================================

with tab4:

    st.subheader(
        "Material Price API Errors"
    )

    error_df = st.session_state[
        "error_df"
    ]

    if not error_df.empty:

        st.warning(
            f"{len(error_df)} material/plant requests failed."
        )

        st.dataframe(
            error_df,
            use_container_width=True,
            hide_index=True
        )

        st.download_button(
            "Download API Errors",
            data=error_df.to_csv(
                index=False
            ).encode("utf-8"),
            file_name="Material_Price_API_Errors.csv",
            mime="text/csv"
        )

    else:

        st.success(
            "No API errors recorded in the current session."
        )
