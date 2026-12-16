import streamlit as st
import pandas as pd
import requests
from io import BytesIO

st.set_page_config(
    page_title="Material Functional Location",
    layout="wide"
)

st.title("Material Functional Location Overview")

# API configuration
BASE_URL = "https://azrpscefappgwweb.scef.iasp.tgscloud.net"

API_URL = f"{BASE_URL}/api/v1/material/floc-info"

# Store authentication token in Streamlit Secrets
TOKEN = st.secrets.get("API_TOKEN", "")


def get_floc_data(material_number, country="Angola"):

    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {TOKEN}"
    }

    params = {
        "materialNumber": material_number,
        "country": country
    }

    response = requests.get(
        API_URL,
        headers=headers,
        params=params,
        timeout=30
    )

    response.raise_for_status()

    return response.json()


def normalize_data(data):

    if isinstance(data, list):
        return pd.json_normalize(data)

    if isinstance(data, dict):

        for key in ["data", "items", "results", "content"]:
            if key in data:
                value = data[key]

                if isinstance(value, list):
                    return pd.json_normalize(value)

                if isinstance(value, dict):
                    return pd.json_normalize(value)

        return pd.json_normalize(data)

    return pd.DataFrame()


def export_excel(df):

    output = BytesIO()

    with pd.ExcelWriter(
        output,
        engine="openpyxl"
    ) as writer:

        df.to_excel(
            writer,
            sheet_name="Functional Locations",
            index=False
        )

    return output.getvalue()


# Material selection
col1, col2 = st.columns([2, 1])

with col1:
    material_number = st.text_input(
        "Material Number",
        value="1300019"
    )

with col2:
    country = st.selectbox(
        "Country",
        ["Angola"]
    )


if st.button("Retrieve Functional Locations"):

    if not material_number.strip():
        st.warning("Please enter a material number.")

    elif not TOKEN:
        st.error("API_TOKEN is not configured in Streamlit Secrets.")

    else:

        try:

            with st.spinner("Retrieving material information..."):

                data = get_floc_data(
                    material_number,
                    country
                )

                df = normalize_data(data)

            if df.empty:

                st.warning("No functional location information found.")

            else:

                st.session_state["floc_df"] = df

                st.success("Data retrieved successfully!")

        except requests.exceptions.HTTPError as e:

            st.error(f"API HTTP error: {e}")

        except requests.exceptions.RequestException as e:

            st.error(f"API connection error: {e}")

        except Exception as e:

            st.error(f"Unexpected error: {e}")


if "floc_df" in st.session_state:

    df = st.session_state["floc_df"].copy()

    st.subheader("Functional Location Information")

    # Site extraction
    if "FLOCLabel" in df.columns:

        df["Site"] = (
            df["FLOCLabel"]
            .astype(str)
            .str.split("/")
            .str[0]
        )

    # Filters
    col1, col2 = st.columns(2)

    with col1:

        if "Site" in df.columns:

            selected_sites = st.multiselect(
                "Filter by Site",
                sorted(df["Site"].dropna().unique()),
                default=sorted(df["Site"].dropna().unique())
            )

            df = df[df["Site"].isin(selected_sites)]

    with col2:

        if "FLOCCriticality" in df.columns:

            selected_criticality = st.multiselect(
                "Filter by Criticality",
                sorted(df["FLOCCriticality"].dropna().unique()),
                default=sorted(df["FLOCCriticality"].dropna().unique())
            )

            df = df[
                df["FLOCCriticality"].isin(selected_criticality)
            ]

    # KPI
    st.metric(
        "Total Functional Locations",
        len(df)
    )

    # Display table
    st.dataframe(
        df,
        use_container_width=True,
        hide_index=True
    )

    # Excel export
    st.download_button(
        label="Download Excel",
        data=export_excel(df),
        file_name=f"FLOC_{material_number}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

