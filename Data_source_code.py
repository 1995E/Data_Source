import streamlit as st
import pandas as pd
import requests
import json
import re
import hashlib
import time

from io import BytesIO
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from sqlalchemy import create_engine, text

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
    "Material availability, stock valuation, material prices "
    "and PostgreSQL database integration"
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

# ============================================================
# 4. DEFAULT AVAILABILITY FILTERS
# ============================================================

# Reconstructed from the visible Chrome DevTools payload.
# For exact compatibility, configure AVAILABILITY_FILTERS_JSON
# using the complete currentFilters array from DevTools.

DEFAULT_FILTERS = [
    {
        "name": "Availability status",
        "selected": [
            "At stock mini",
            "Missing",
            "OK"
        ],
        "currentlyShown": 100
    }
]


def get_availability_filters():

    configured = get_secret(
        "AVAILABILITY_FILTERS_JSON",
        ""
    )

    if not configured:
        return DEFAULT_FILTERS

    if isinstance(configured, list):
        filters = configured
    else:
        try:
            filters = json.loads(configured)
        except json.JSONDecodeError:
            raise ValueError(
                "AVAILABILITY_FILTERS_JSON must be valid JSON."
            )

    if not isinstance(filters, list):
        raise ValueError(
            "AVAILABILITY_FILTERS_JSON must contain a JSON array."
        )

    return filters


# ============================================================
# 5. MICROSOFT ENTRA ID AUTHENTICATION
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
            f"Microsoft Entra ID authentication failed: "
            f"HTTP {response.status_code}."
        )

    token = response.json().get("access_token")

    if not token:
        raise RuntimeError(
            "Microsoft Entra ID did not return an access token."
        )

    return token


# ============================================================
# 6. AUTHENTICATION HEADERS
# ============================================================

def build_headers():

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Streamlit-Material-Overview/4.0"
    }

    if AUTH_METHOD == "bearer":

        if not API_TOKEN:
            raise ValueError(
                "API_TOKEN is missing from Streamlit Secrets."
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
                "API_KEY is missing from Streamlit Secrets."
            )

        headers[API_KEY_HEADER] = API_KEY

    elif AUTH_METHOD == "cookie":

        if not SESSION_COOKIE:
            raise ValueError(
                "SESSION_COOKIE is missing from Streamlit Secrets."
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
# 7. API ERROR HANDLING
# ============================================================

class APIError(Exception):

    def __init__(
        self,
        message,
        status_code=None
    ):
        super().__init__(message)
        self.status_code = status_code


def call_api(
    endpoint,
    method="GET",
    params=None,
    payload=None
):

    headers = build_headers()

    kwargs = {
        "headers": headers,
        "params": params,
        "timeout": TIMEOUT,
        "allow_redirects": False
    }

    if method.upper() == "POST":

        response = requests.post(
            endpoint,
            json=payload,
            **kwargs
        )

    else:

        response = requests.get(
            endpoint,
            **kwargs
        )

    status = response.status_code

    if status == 400:
        raise APIError(
            "HTTP 400: Invalid request payload or parameters.",
            status
        )

    if status == 401:
        raise APIError(
            "HTTP 401: Authentication failed. "
            "Check your token and API permissions.",
            status
        )

    if status == 403:
        raise APIError(
            "HTTP 403: Access forbidden. "
            "Check API permissions and corporate network access.",
            status
        )

    if status == 404:
        raise APIError(
            "HTTP 404: API endpoint not found.",
            status
        )

    if status == 429:
        raise APIError(
            "HTTP 429: API rate limit exceeded.",
            status
        )

    if status >= 500:
        raise APIError(
            f"HTTP {status}: API server error. "
            "Verify the exact request payload and contact "
            "the API owner if the request is valid.",
            status
        )

    if status in [301, 302, 303, 307, 308]:
        raise APIError(
            "The API redirected the request. "
            "Interactive corporate SSO may be required.",
            status
        )

    response.raise_for_status()

    content_type = response.headers.get(
        "Content-Type",
        ""
    ).lower()

    if "json" not in content_type:
        raise APIError(
            "The API did not return JSON."
        )

    return response.json()


# ============================================================
# 8. AVAILABILITY API PAYLOAD
# ============================================================

def build_availability_payload(
    country,
    offset,
    count
):

    return {
        "apiName": None,
        "count": int(count),
        "country": country,
        "currentFilters": get_availability_filters(),
        "offset": int(offset),
        "sortColumn": None,
        "sortDirection": None,
        "viewName": None
    }


def get_availability_page(
    country,
    offset=0,
    count=25
):

    payload = build_availability_payload(
        country,
        offset,
        count
    )

    return call_api(
        endpoint=AVAILABILITY_API,
        method="POST",
        payload=payload
    )


# ============================================================
# 9. JSON NORMALIZATION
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
            "materialPrices",
            "rows"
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

        key = normalize_key(column)

        if key in alias_map:
            rename_map[column] = alias_map[key]

    df = df.rename(columns=rename_map)

    df = df.loc[
        :,
        ~df.columns.duplicated()
    ]

    return df


# ============================================================
# 10. NORMALIZE MATERIAL AVAILABILITY
# ============================================================

def normalize_availability(data):

    if isinstance(data, pd.DataFrame):
        df = data.copy()

    else:

        records = find_records(
            data,
            [
                "materialNumber",
                "materialNo",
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

    required = [
        "Material Number",
        "Plant Code"
    ]

    missing = [
        col
        for col in required
        if col not in df.columns
    ]

    if missing:
        raise ValueError(
            "Required availability columns missing: "
            + ", ".join(missing)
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
        subset=required
    )

    df = df[
        df["Material Number"].ne("")
        &
        df["Plant Code"].ne("")
    ]

    return df.reset_index(drop=True)


# ============================================================
# 11. AUTOMATIC PAGINATION
# ============================================================

def get_all_materials(
    country="Angola",
    page_size=25,
    max_pages=1000
):

    all_frames = []

    offset = 0

    seen_pages = set()

    progress = st.progress(0)

    status = st.empty()

    for page in range(max_pages):

        response_data = get_availability_page(
            country=country,
            offset=offset,
            count=page_size
        )

        page_df = normalize_availability(
            response_data
        )

        if page_df.empty:
            break

        # Prevent repeated pages and infinite loops.

        signature_data = page_df.to_json(
            orient="records",
            date_format="iso"
        )

        signature = hashlib.sha256(
            signature_data.encode("utf-8")
        ).hexdigest()

        if signature in seen_pages:

            st.warning(
                "Repeated API page detected. "
                "Pagination stopped to prevent duplicates."
            )

            break

        seen_pages.add(signature)

        all_frames.append(page_df)

        records_received = len(page_df)

        # Advance using the requested page size.
        # This avoids overlapping pages if the API returns
        # fewer usable rows after normalization.

        offset += page_size

        total_rows = sum(
            len(frame)
            for frame in all_frames
        )

        status.caption(
            f"Retrieved {total_rows:,} material rows "
            f"across {page + 1:,} pages."
        )

        progress.progress(
            min(
                (page + 1) / max_pages,
                1.0
            )
        )

        if records_received < page_size:
            break

    else:

        st.warning(
            "Maximum pagination limit reached. "
            "The material dataset may be incomplete."
        )

    progress.empty()
    status.empty()

    if not all_frames:
        return pd.DataFrame()

    return pd.concat(
        all_frames,
        ignore_index=True
    )


# ============================================================
# 12. MATERIAL PRICE API
# ============================================================

def get_material_price(
    material_number,
    country,
    plant_code
):

    params = {
        "materialNumber": str(material_number),
        "country": country,
        "plantId": str(plant_code)
    }

    return call_api(
        endpoint=PRICE_API,
        method="GET",
        params=params
    )


# ============================================================
# 13. NUMERIC CONVERSION
# ============================================================

def parse_number(value):

    if pd.isna(value):
        return float("nan")

    if isinstance(value, (int, float)):
        return float(value)

    value = str(value).strip()

    if not value:
        return float("nan")

    value = re.sub(
        r"[^\d,.\-]",
        "",
        value
    )

    if not value:
        return float("nan")

    if "," in value and "." in value:

        if value.rfind(",") > value.rfind("."):

            value = (
                value.replace(".", "")
                .replace(",", ".")
            )

        else:
            value = value.replace(",", "")

    elif "," in value:

        parts = value.split(",")

        if len(parts) == 2 and len(parts[-1]) <= 2:
            value = value.replace(",", ".")

        elif len(parts) == 2 and len(parts[-1]) == 3:
            value = value.replace(",", "")

        else:
            value = value.replace(",", ".")

    elif value.count(".") > 1:

        parts = value.split(".")

        value = (
            "".join(parts[:-1])
            + "."
            + parts[-1]
        )

    try:
        return float(value)

    except ValueError:
        return float("nan")


# ============================================================
# 14. NORMALIZE MATERIAL PRICES
# ============================================================

def normalize_price(data):

    records = find_records(
        data,
        [
            "valuationType",
            "stockQuantity",
            "stockValue",
            "prices",
            "materialPrice"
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

    for column in [
        "Valuation Type",
        "Company Code",
        "Price Controller"
    ]:

        if column not in df.columns:
            df[column] = None

    return df


# ============================================================
# 15. MATERIAL PRICE SELECTION
# ============================================================

def empty_price_result(status):

    return {
        "Material Price USD": None,
        "Valuation Type": None,
        "Stock Quantity": None,
        "Stock Value USD": None,
        "Company Code": None,
        "Price Controller": None,
        "Price Selection Status": status,
        "Selected Valuation Count": 0
    }


def select_price(df):

    if df.empty:
        return empty_price_result(
            "No Price Data"
        )

    df = df.copy()

    df["Has Stock"] = (
        df["Stock Quantity"].fillna(0).ne(0)
        |
        df["Stock Value USD"].fillna(0).ne(0)
    )

    # If only one valuation exists, retain its price.

    if len(df) == 1:

        selected = df.iloc[0]

        status = "Single Valuation"

        count = 1

    else:

        eligible = df[
            df["Has Stock"]
        ]

        if len(eligible) == 1:

            selected = eligible.iloc[0]

            status = "Selected - Stock Available"

            count = 1

        elif len(eligible) > 1:

            result = empty_price_result(
                "Multiple Active Valuations - Review"
            )

            result["Selected Valuation Count"] = (
                len(eligible)
            )

            return result

        else:

            if (
                df["Stock Quantity"].isna().all()
                and df["Stock Value USD"].isna().all()
            ):

                return empty_price_result(
                    "Stock Data Missing"
                )

            return empty_price_result(
                "No Non-Zero Stock - Review"
            )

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
# 16. PROCESS MATERIAL PRICE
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

        price_df = normalize_price(
            raw_data
        )

        selected = select_price(
            price_df
        )

        result.update(selected)

        if not price_df.empty:

            price_df["Material Number"] = (
                str(material_number)
            )

            price_df["Plant Code"] = (
                str(plant_code)
            )

        return result, price_df, None

    except Exception as error:

        result.update(
            empty_price_result("API Error")
        )

        error_info = {
            "Material Number": str(material_number),
            "Plant Code": str(plant_code),
            "Error": str(error)
        }

        return (
            result,
            pd.DataFrame(),
            error_info
        )


# ============================================================
# 17. BATCH MATERIAL PRICE RETRIEVAL
# ============================================================

def retrieve_all_prices(
    availability_df,
    country,
    max_workers=2
):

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
    valuations = []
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
                    valuations.append(valuation_df)

                if error:
                    errors.append(error)

            except Exception as error:

                material, plant = futures[future]

                result = {
                    "Material Number": str(material),
                    "Plant Code": str(plant)
                }

                result.update(
                    empty_price_result("API Error")
                )

                results.append(result)

                errors.append({
                    "Material Number": str(material),
                    "Plant Code": str(plant),
                    "Error": str(error)
                })

            completed += 1

            progress.progress(
                completed / max(total, 1)
            )

            status.caption(
                f"Processed {completed:,} "
                f"of {total:,} material/plant combinations"
            )

    price_results = pd.DataFrame(results)

    valuation_results = (
        pd.concat(
            valuations,
            ignore_index=True
        )
        if valuations
        else pd.DataFrame()
    )

    error_results = pd.DataFrame(errors)

    return (
        price_results,
        valuation_results,
        error_results
    )


# ============================================================
# 18. MERGE MATERIAL PRICES
# ============================================================

def merge_prices(
    availability_df,
    price_results
):

    if price_results.empty:
        return availability_df.copy()

    return availability_df.merge(
        price_results,
        on=[
            "Material Number",
            "Plant Code"
        ],
        how="left",
        validate="many_to_one"
    )


# ============================================================
# 19. POSTGRESQL CONNECTION
# ============================================================

@st.cache_resource
def get_engine(database_url):

    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_recycle=1800
    )


def json_safe(value):

    if isinstance(value, dict):

        return {
            str(k): json_safe(v)
            for k, v in value.items()
        }

    if isinstance(value, (list, tuple)):

        return [
            json_safe(v)
            for v in value
        ]

    if isinstance(value, (datetime, pd.Timestamp)):
        return value.isoformat()

    if value is None:
        return None

    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass

    if hasattr(value, "item"):
        return value.item()

    return value


# ============================================================
# 20. SAVE TO POSTGRESQL
# ============================================================

def save_to_postgresql(
    material_df,
    valuation_df
):

    if not DATABASE_URL:
        raise ValueError(
            "DATABASE_URL is not configured."
        )

    engine = get_engine(DATABASE_URL)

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

        # These are dedicated snapshot tables.
        # Existing rows are replaced when saving.

        conn.execute(
            text("DELETE FROM material_overview")
        )

        conn.execute(
            text("DELETE FROM material_valuations")
        )

        if not material_df.empty:

            records = []

            for row in material_df.to_dict(
                orient="records"
            ):

                clean = json_safe(row)

                records.append({

                    "material_number": str(
                        clean["Material Number"]
                    ),

                    "plant_code": str(
                        clean["Plant Code"]
                    ),

                    "record_json": json.dumps(clean)
                })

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
                records
            )

        if not valuation_df.empty:

            records = []

            for row in valuation_df.to_dict(
                orient="records"
            ):

                clean = json_safe(row)

                records.append({

                    "material_number": str(
                        clean["Material Number"]
                    ),

                    "plant_code": str(
                        clean["Plant Code"]
                    ),

                    "valuation_json": json.dumps(clean)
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
                records
            )


# ============================================================
# 21. READ POSTGRESQL
# ============================================================

def read_postgresql():

    if not DATABASE_URL:
        raise ValueError(
            "DATABASE_URL is not configured."
        )

    engine = get_engine(DATABASE_URL)

    with engine.connect() as conn:

        rows = conn.execute(text("""
            SELECT record_json
            FROM material_overview
            ORDER BY id
        """)).fetchall()

    return pd.json_normalize(
        [row[0] for row in rows]
    )


# ============================================================
# 22. EXCEL EXPORT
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

            ws = writer.sheets[sheet_name]

            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions

            for column_cells in ws.columns:

                letter = column_cells[0].column_letter

                max_length = max(
                    len(str(cell.value or ""))
                    for cell in column_cells
                )

                ws.column_dimensions[
                    letter
                ].width = min(
                    max(max_length + 3, 15),
                    65
                )

    return output.getvalue()


# ============================================================
# 23. SESSION STATE
# ============================================================

defaults = {
    "availability_df": pd.DataFrame(),
    "material_df": pd.DataFrame(),
    "valuation_df": pd.DataFrame(),
    "error_df": pd.DataFrame(),
    "sql_df": pd.DataFrame(),
    "last_refresh": None,
    "last_country": None
}

for key, value in defaults.items():

    if key not in st.session_state:
        st.session_state[key] = value


# ============================================================
# 24. SIDEBAR
# ============================================================

with st.sidebar:

    st.header("Configuration")

    country = st.selectbox(
        "Country",
        ["Angola"]
    )

    page_size = st.number_input(
        "Records Per API Page",
        min_value=1,
        max_value=500,
        value=25,
        step=25
    )

    max_pages = st.number_input(
        "Maximum Pages",
        min_value=1,
        max_value=10000,
        value=1000,
        step=100
    )

    max_workers = st.slider(
        "Parallel Price API Requests",
        min_value=1,
        max_value=5,
        value=2
    )

    st.caption(
        "Recommended initial settings: "
        "25 records per page and 2 parallel requests."
    )

    st.divider()

    st.info(
        f"Authentication: {AUTH_METHOD.upper()}"
    )

    st.caption("Availability API")
    st.code("/api/v1/material/availability-on-stock")

    st.caption("Material Price API")
    st.code("/api/v1/material/material-price")

    if st.session_state["last_refresh"]:

        st.success("Last synchronization")

        st.caption(
            st.session_state["last_refresh"]
        )

    st.divider()

    if st.button(
        "Clear Session Data",
        use_container_width=True
    ):

        for key, value in defaults.items():
            st.session_state[key] = value

        st.rerun()


# ============================================================
# 25. APPLICATION TABS
# ============================================================

tab1, tab2, tab3, tab4 = st.tabs([
    "Material Overview",
    "Material Prices",
    "PostgreSQL Database",
    "API Diagnostics"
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

        retrieve_all = st.button(
            "Retrieve All Materials and Prices",
            type="primary",
            use_container_width=True
        )

    with col2:

        retrieve_list = st.button(
            "Retrieve Material List Only",
            use_container_width=True
        )

    if retrieve_all or retrieve_list:

        try:

            with st.spinner(
                "Retrieving material availability..."
            ):

                availability_df = get_all_materials(
                    country=country,
                    page_size=int(page_size),
                    max_pages=int(max_pages)
                )

            if availability_df.empty:

                st.warning(
                    "No material records returned. "
                    "Check the API response and filters."
                )

            else:

                st.session_state[
                    "availability_df"
                ] = availability_df

                st.success(
                    f"Retrieved {len(availability_df):,} "
                    "material availability rows."
                )

                if retrieve_all:

                    with st.spinner(
                        "Retrieving material prices..."
                    ):

                        (
                            price_results,
                            valuation_df,
                            error_df
                        ) = retrieve_all_prices(
                            availability_df,
                            country,
                            max_workers
                        )

                    material_df = merge_prices(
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

                st.session_state[
                    "last_country"
                ] = country

        except APIError as error:

            st.error(str(error))

            st.warning(
                "Check the complete currentFilters JSON "
                "in Chrome DevTools > Payload > View source."
            )

        except Exception as error:

            st.error(
                f"Material retrieval failed: {error}"
            )

    # ========================================================
    # MATERIAL TABLE
    # ========================================================

    material_df = st.session_state[
        "material_df"
    ].copy()

    if not material_df.empty:

        st.divider()

        col1, col2, col3 = st.columns(3)

        with col1:

            material_search = st.text_input(
                "Search Material Number"
            )

        with col2:

            plant_options = sorted(
                material_df[
                    "Plant Code"
                ].dropna().unique().tolist()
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
                    ].dropna().unique().tolist()
                )

                selected_statuses = st.multiselect(
                    "Price Selection Status",
                    status_options,
                    default=status_options
                )

            else:
                selected_statuses = []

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

        if "Price Selection Status" in filtered_df.columns:

            filtered_df = filtered_df[
                filtered_df[
                    "Price Selection Status"
                ].isin(selected_statuses)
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

            priced_count = (
                filtered_df[
                    "Material Price USD"
                ].notna().sum()
                if "Material Price USD" in filtered_df.columns
                else 0
            )

            st.metric(
                "Rows With Price",
                f"{priced_count:,}"
            )

        with kpi4:

            if "Stock Value USD" in filtered_df.columns:

                unique_stock = filtered_df.drop_duplicates(
                    subset=[
                        "Material Number",
                        "Plant Code"
                    ]
                )

                total_value = (
                    unique_stock[
                        "Stock Value USD"
                    ].sum()
                )

            else:
                total_value = 0

            st.metric(
                "Selected Stock Value USD",
                f"{total_value:,.2f}"
            )

        # ====================================================
        # DISPLAY COLUMNS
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
            col
            for col in preferred_columns
            if col in filtered_df.columns
        ]

        other_columns = [
            col
            for col in filtered_df.columns
            if col not in ordered_columns
        ]

        filtered_df = filtered_df[
            ordered_columns + other_columns
        ]

        st.dataframe(
            filtered_df,
            use_container_width=True,
            hide_index=True,
            height=650
        )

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

        materials = sorted(
            valuation_df[
                "Material Number"
            ].dropna().unique().tolist()
        )

        selected_material = st.selectbox(
            "Select Material Number",
            materials
        )

        selected_df = valuation_df[
            valuation_df[
                "Material Number"
            ] == selected_material
        ].copy()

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

        st.metric(
            "Valuations With Stock",
            int(
                selected_df["Has Stock"].sum()
            )
        )

    else:

        st.info(
            "No material valuation records loaded."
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
                "Read PostgreSQL Data",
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
                    "Retrieve material data first."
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

                    st.session_state[
                        "sql_df"
                    ] = read_postgresql()

            except Exception as error:

                st.error(str(error))

        sql_df = st.session_state["sql_df"]

        if not sql_df.empty:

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
# TAB 4 - API DIAGNOSTICS
# ============================================================

with tab4:

    st.subheader("API Diagnostics")

    st.markdown(
        """
        ### Material Availability API

        **Method:** POST

        **Endpoint:** `/api/v1/material/availability-on-stock`

        The request contains:

        - `apiName`
        - `count`
        - `country`
        - `currentFilters`
        - `offset`
        - `sortColumn`
        - `sortDirection`
        - `viewName`

        ### Material Price API

        **Method:** GET

        **Endpoint:** `/api/v1/material/material-price`

        Parameters:

        - `materialNumber`
        - `country`
        - `plantId`

        ### Material Price Selection

        A valuation qualifies when:

        **Stock Quantity != 0 OR Stock Value != 0**

        If multiple valuations qualify, the price is
        flagged for review.

        ### Authentication

        HTTP 401 or 403 requires valid API authorization.

        HTTP 500 requires checking the complete POST payload
        and, if necessary, the corporate API server logs.
        """
    )

    st.divider()

    st.markdown("### Current Availability Payload")

    try:

        payload_preview = build_availability_payload(
            country=country,
            offset=0,
            count=int(page_size)
        )

        st.json(payload_preview)

    except Exception as error:

        st.error(str(error))

    st.divider()

    error_df = st.session_state[
        "error_df"
    ]

    if not error_df.empty:

        st.warning(
            f"{len(error_df)} material price requests failed."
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

        st.info(
            "No material price API errors recorded."
        )
