import streamlit as st
import pandas as pd
import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from psycopg2.extras import execute_values, Json
from openpyxl import load_workbook
from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
import math
import time
import json
import re

# ============================================================
# 1. STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Inventory & Maintenance Database", 
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded"
)

st.markdown("""
<style>
    .block-container {
        padding-top: 1.5rem;
        padding-bottom: 2rem;
    }

    div[data-testid="stMetric"] {
        background-color: rgba(128, 128, 128, 0.08);
        padding: 15px;
        border-radius: 10px;
        border: 1px solid rgba(128, 128, 128, 0.15);
    }

    div[data-testid="stTabs"] button {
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
# 2. DATASET CONFIGURATION
# ============================================================

DATASETS = {
    "tracking_wo": {
        "title": "Tracking WO",
        "icon": "🔧",
        "description": "Work Order Tracking Database"
    },

    "material_plant": {
        "title": "Material Overview per Plant",
        "icon": "📦",
        "description": "Material Stock and Plant Database"
    },

    "material_price": {
        "title": "Material Overview per Price and Valuation Type",
        "icon": "💰",
        "description": "Material Price and Valuation Database"
    },

    "tracking_pr": {
        "title": "Tracking PR",
        "icon": "📝",
        "description": "Purchase Requisition Tracking Database"
    },

    "tracking_po": {
        "title": "Tracking PO",
        "icon": "🚚",
        "description": "Purchase Order Tracking Database"
    }
}

BATCH_SIZE = 1000
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 1000


# ============================================================
# 3. DATABASE CONNECTION
# ============================================================

@st.cache_resource(show_spinner=False)
def get_connection_pool(database_url):

    return ThreadedConnectionPool(
        minconn=1,
        maxconn=5,
        dsn=database_url,
        connect_timeout=15,
        application_name="streamlit_inventory_dashboard"
    )


@contextmanager
def database_connection():

    pool = get_connection_pool(
        st.secrets["DATABASE_URL"]
    )

    conn = pool.getconn()

    try:
        yield conn

    finally:
        # Ensure that no abandoned transaction remains.
        if not conn.closed:
            conn.rollback()

        pool.putconn(conn)


# ============================================================
# 4. DATABASE INITIALIZATION
# ============================================================

@st.cache_resource(show_spinner=False)
def initialize_database(database_url):

    pool = get_connection_pool(database_url)
    conn = pool.getconn()

    try:

        with conn.cursor() as cur:

            cur.execute("""
                CREATE TABLE IF NOT EXISTS datasets (
                    dataset_key TEXT PRIMARY KEY,
                    dataset_name TEXT NOT NULL,
                    file_name TEXT,
                    total_rows BIGINT DEFAULT 0,
                    columns_json JSONB DEFAULT '[]'::jsonb,
                    uploaded_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS dataset_records (
                    dataset_key TEXT NOT NULL,
                    row_number BIGINT NOT NULL,
                    row_data JSONB NOT NULL,

                    PRIMARY KEY (
                        dataset_key,
                        row_number
                    ),

                    FOREIGN KEY (dataset_key)
                    REFERENCES datasets(dataset_key)
                    ON DELETE CASCADE
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS
                idx_dataset_records_dataset
                ON dataset_records(dataset_key)
            """)

            for key, config in DATASETS.items():

                cur.execute("""
                    INSERT INTO datasets (
                        dataset_key,
                        dataset_name
                    )
                    VALUES (%s, %s)
                    ON CONFLICT (dataset_key)
                    DO UPDATE SET
                        dataset_name = EXCLUDED.dataset_name
                """, (
                    key,
                    config["title"]
                ))

        conn.commit()
        return True

    except Exception:
        conn.rollback()
        raise

    finally:
        pool.putconn(conn)


# ============================================================
# 5. DATABASE METADATA
# ============================================================

def get_dataset_metadata(dataset_key):

    with database_connection() as conn:

        with conn.cursor() as cur:

            cur.execute("""
                SELECT
                    dataset_name,
                    file_name,
                    total_rows,
                    columns_json,
                    uploaded_at
                FROM datasets
                WHERE dataset_key = %s
            """, (dataset_key,))

            result = cur.fetchone()

    if not result:
        return None

    return {
        "dataset_name": result[0],
        "file_name": result[1],
        "total_rows": result[2],
        "columns": result[3] or [],
        "uploaded_at": result[4]
    }


def get_all_metadata():

    with database_connection() as conn:

        query = """
            SELECT
                dataset_key,
                dataset_name,
                file_name,
                total_rows,
                uploaded_at
            FROM datasets
            ORDER BY dataset_name
        """

        return pd.read_sql_query(
            query,
            conn
        )


# ============================================================
# 6. EXCEL PROCESSING
# ============================================================

def normalize_value(value):

    if value is None:
        return None

    if isinstance(value, (datetime, pd.Timestamp)):
        return value.isoformat()

    if isinstance(value, (int, float, str, bool)):
        return value

    return str(value)


def normalize_headers(headers):

    result = []
    used = set()

    for index, header in enumerate(headers):

        if header is None or str(header).strip() == "":
            name = f"Column_{index + 1}"
        else:
            name = str(header).strip()

        original_name = name
        counter = 2

        while name in used:
            name = f"{original_name}_{counter}"
            counter += 1

        used.add(name)
        result.append(name)

    return result


def read_excel_batches(uploaded_file, batch_size=1000):

    uploaded_file.seek(0)

    workbook = load_workbook(
        filename=uploaded_file,
        read_only=True,
        data_only=True
    )

    try:

        worksheet = workbook.active

        rows = worksheet.iter_rows(values_only=True)

        try:
            headers = normalize_headers(next(rows))
        except StopIteration:
            raise ValueError("The Excel worksheet is empty.")

        yield ("headers", headers)

        batch = []
        row_number = 0

        for row in rows:

            if not row or all(value is None for value in row):
                continue

            row_number += 1

            record = {
                headers[index]: normalize_value(
                    row[index] if index < len(row) else None
                )
                for index in range(len(headers))
            }

            batch.append((
                row_number,
                Json(record)
            ))

            if len(batch) >= batch_size:

                yield ("batch", batch)

                batch = []

        if batch:
            yield ("batch", batch)

    finally:
        workbook.close()


# ============================================================
# 7. SAVE EXCEL DATA TO POSTGRESQL
# ============================================================

def save_excel_to_database(
    uploaded_file,
    dataset_key,
    progress_bar,
    status_text
):

    start_time = time.time()

    total_rows = 0
    headers = []

    with database_connection() as conn:

        try:

            with conn.cursor() as cur:

                # Serialize replacements of the same dataset.
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (dataset_key,)
                )

                # Remove previous records.
                # The transaction remains uncommitted until
                # the entire new file is successfully inserted.
                cur.execute("""
                    DELETE FROM dataset_records
                    WHERE dataset_key = %s
                """, (dataset_key,))

                for item_type, content in read_excel_batches(
                    uploaded_file,
                    BATCH_SIZE
                ):

                    if item_type == "headers":

                        headers = content
                        continue

                    batch = content

                    values = [
                        (
                            dataset_key,
                            row_number,
                            row_data
                        )
                        for row_number, row_data in batch
                    ]

                    execute_values(
                        cur,
                        """
                        INSERT INTO dataset_records (
                            dataset_key,
                            row_number,
                            row_data
                        )
                        VALUES %s
                        """,
                        values,
                        page_size=BATCH_SIZE
                    )

                    total_rows += len(batch)

                    status_text.text(
                        f"Saving records: {total_rows:,}"
                    )

                    # Indeterminate progress for Excel files
                    # because row count is not known in advance.
                    progress_bar.progress(
                        min(
                            0.95,
                            0.05 + 0.90 * (
                                1 - math.exp(-total_rows / 50000)
                            )
                        )
                    )

                cur.execute("""
                    UPDATE datasets
                    SET
                        file_name = %s,
                        total_rows = %s,
                        columns_json = %s,
                        uploaded_at = NOW()
                    WHERE dataset_key = %s
                """, (
                    uploaded_file.name,
                    total_rows,
                    Json(headers),
                    dataset_key
                ))

            conn.commit()

            progress_bar.progress(1.0)

            return {
                "rows": total_rows,
                "columns": len(headers),
                "duration": round(
                    time.time() - start_time,
                    2
                )
            }

        except Exception:
            conn.rollback()
            raise


# ============================================================
# 8. PAGINATED DATA RETRIEVAL
# ============================================================

def get_filtered_record_count(
    dataset_key,
    search_text="",
    filter_column=None,
    filter_value=""
):

    conditions = [
        "dataset_key = %s"
    ]

    parameters = [
        dataset_key
    ]

    if search_text:

        conditions.append(
            "row_data::text ILIKE %s"
        )

        parameters.append(
            f"%{search_text}%"
        )

    if filter_column and filter_value:

        conditions.append(
            "row_data ->> %s ILIKE %s"
        )

        parameters.extend([
            filter_column,
            f"%{filter_value}%"
        ])

    where_clause = " AND ".join(conditions)

    query = f"""
        SELECT COUNT(*)
        FROM dataset_records
        WHERE {where_clause}
    """

    with database_connection() as conn:

        with conn.cursor() as cur:

            cur.execute(
                query,
                parameters
            )

            return cur.fetchone()[0]


def load_database_page(
    dataset_key,
    columns,
    page=1,
    page_size=100,
    search_text="",
    filter_column=None,
    filter_value=""
):

    page = max(1, int(page))

    page_size = max(
        1,
        min(int(page_size), MAX_PAGE_SIZE)
    )

    offset = (page - 1) * page_size

    conditions = [
        "dataset_key = %s"
    ]

    parameters = [
        dataset_key
    ]

    if search_text:

        conditions.append(
            "row_data::text ILIKE %s"
        )

        parameters.append(
            f"%{search_text}%"
        )

    if filter_column and filter_value:

        conditions.append(
            "row_data ->> %s ILIKE %s"
        )

        parameters.extend([
            filter_column,
            f"%{filter_value}%"
        ])

    where_clause = " AND ".join(conditions)

    query = f"""
        SELECT
            row_number,
            row_data
        FROM dataset_records
        WHERE {where_clause}
        ORDER BY row_number
        LIMIT %s
        OFFSET %s
    """

    parameters.extend([
        page_size,
        offset
    ])

    with database_connection() as conn:

        with conn.cursor() as cur:

            cur.execute(
                query,
                parameters
            )

            records = cur.fetchall()

    if not records:

        return pd.DataFrame(
            columns=["Row"] + columns
        )

    data = []

    for row_number, row_data in records:

        record = {
            "Row": row_number
        }

        record.update(row_data)

        data.append(record)

    df = pd.DataFrame(data)

    ordered_columns = [
        "Row"
    ] + [
        column
        for column in columns
        if column in df.columns
    ]

    return df.reindex(
        columns=ordered_columns
    )


# ============================================================
# 9. DELETE DATASET CONTENT
# ============================================================

def clear_dataset(dataset_key):

    with database_connection() as conn:

        try:

            with conn.cursor() as cur:

                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (dataset_key,)
                )

                cur.execute("""
                    DELETE FROM dataset_records
                    WHERE dataset_key = %s
                """, (dataset_key,))

                cur.execute("""
                    UPDATE datasets
                    SET
                        file_name = NULL,
                        total_rows = 0,
                        columns_json = '[]'::jsonb,
                        uploaded_at = NULL
                    WHERE dataset_key = %s
                """, (dataset_key,))

            conn.commit()

        except Exception:
            conn.rollback()
            raise


# ============================================================
# 10. SIDEBAR
# ============================================================

with st.sidebar:

    st.title("📊 Data Management")

    st.caption(
        "Inventory & Maintenance Database"
    )

    st.divider()

    st.subheader("Database Connection")

    try:

        database_url = st.secrets["DATABASE_URL"]

        initialize_database(database_url)

        st.success("PostgreSQL connected")

    except Exception as error:

        st.error(
            "Database connection failed. "
            "Check DATABASE_URL in Streamlit Secrets."
        )

        st.stop()

    st.divider()

    st.subheader("Application Settings")

    default_page_size = st.selectbox(
        "Records per page",
        [20000, 40000, 60000, 80000, 100000],
        index=1
    )

    st.info(
        "Excel data is stored in PostgreSQL. "
        "You do not need to upload files again "
        "after restarting the application."
    )

    if st.button(
        "🔄 Refresh Database",
        use_container_width=True
    ):

        st.rerun()


# ============================================================
# 11. MAIN DASHBOARD HEADER
# ============================================================

st.markdown(
    '<div class="main-title">'
    'Inventory & Maintenance Database'
    '</div>',
    unsafe_allow_html=True
)

st.markdown(
    '<div class="subtitle">'
    'Excel Data Integration | PostgreSQL Storage | '
    'Inventory & Maintenance Management'
    '</div>',
    unsafe_allow_html=True
)


# ============================================================
# 12. GLOBAL DATABASE STATISTICS
# ============================================================

metadata_df = get_all_metadata()

total_records = int(
    metadata_df["total_rows"].sum()
)

loaded_datasets = int(
    (
        metadata_df["total_rows"] > 0
    ).sum()
)

col1, col2, col3 = st.columns(3)

with col1:

    st.metric(
        "Total Records",
        f"{total_records:,}"
    )

with col2:

    st.metric(
        "Loaded Datasets",
        f"{loaded_datasets}/5"
    )

with col3:

    st.metric(
        "Database",
        "PostgreSQL"
    )

st.divider()


# ============================================================
# 13. DATASET TAB FUNCTION
# ============================================================

def render_dataset_tab(dataset_key, config):

    st.subheader(
        f"{config['icon']} {config['title']}"
    )

    st.caption(
        config["description"]
    )

    metadata = get_dataset_metadata(
        dataset_key
    )

    # --------------------------------------------------------
    # DATASET INFORMATION
    # --------------------------------------------------------

    info_col1, info_col2, info_col3 = st.columns(3)

    with info_col1:

        st.metric(
            "Stored Records",
            f"{metadata['total_rows']:,}"
        )

    with info_col2:

        st.metric(
            "Columns",
            len(metadata["columns"])
        )

    with info_col3:

        last_update = metadata["uploaded_at"]

        st.metric(
            "Last Update",
            last_update.strftime(
                "%Y-%m-%d %H:%M"
            ) if last_update else "Never"
        )

    st.divider()

    # --------------------------------------------------------
    # EXCEL UPLOAD
    # --------------------------------------------------------

    with st.expander(
        "📤 Upload / Replace Excel Database",
        expanded=metadata["total_rows"] == 0
    ):

        uploaded_file = st.file_uploader(
            "Select Excel file",
            type=["xlsx", "xlsm"],
            key=f"upload_{dataset_key}"
        )

        if uploaded_file is not None:

            st.write(
                f"**File:** {uploaded_file.name}"
            )

            st.write(
                f"**Size:** "
                f"{uploaded_file.size / 1024 / 1024:.2f} MB"
            )

            if metadata["total_rows"] > 0:

                st.warning(
                    "Uploading this file will replace "
                    "the existing records in this dataset."
                )

            confirm_replace = st.checkbox(
                "Confirm database replacement",
                value=metadata["total_rows"] == 0,
                key=f"confirm_{dataset_key}"
            )

            if st.button(
                "💾 Save Excel to Database",
                type="primary",
                disabled=not confirm_replace,
                key=f"save_{dataset_key}"
            ):

                progress_bar = st.progress(0)

                status_text = st.empty()

                try:

                    result = save_excel_to_database(
                        uploaded_file,
                        dataset_key,
                        progress_bar,
                        status_text
                    )

                    st.success(
                        f"Successfully saved "
                        f"{result['rows']:,} records "
                        f"and {result['columns']} columns "
                        f"in {result['duration']} seconds."
                    )

                    st.rerun()

                except Exception as error:

                    st.error(
                        f"Upload failed: {error}"
                    )

                    st.info(
                        "The previous database contents "
                        "were preserved because the "
                        "transaction was rolled back."
                    )

    # --------------------------------------------------------
    # DATABASE VIEWER
    # --------------------------------------------------------

    st.subheader("🔎 Database Explorer")

    if metadata["total_rows"] == 0:

        st.info(
            "No records are currently stored. "
            "Upload an Excel file to begin."
        )

        return

    columns = metadata["columns"]

    # --------------------------------------------------------
    # SEARCH AND FILTERS
    # --------------------------------------------------------

    search_col1, search_col2 = st.columns(2)

    with search_col1:

        search_text = st.text_input(
            "Search across all columns",
            placeholder="Enter keyword...",
            key=f"search_{dataset_key}"
        )

    with search_col2:

        filter_column = st.selectbox(
            "Filter by column",
            ["All Columns"] + columns,
            key=f"filter_col_{dataset_key}"
        )

    filter_value = ""

    if filter_column != "All Columns":

        filter_value = st.text_input(
            "Column contains",
            key=f"filter_value_{dataset_key}"
        )

    else:

        filter_column = None

    # --------------------------------------------------------
    # COUNT MATCHING RECORDS
    # --------------------------------------------------------

    with st.spinner("Loading database records..."):

        filtered_count = get_filtered_record_count(
            dataset_key,
            search_text,
            filter_column,
            filter_value
        )

    st.caption(
        f"Showing results from "
        f"{filtered_count:,} matching records."
    )

    # --------------------------------------------------------
    # PAGINATION
    # --------------------------------------------------------

    page_size = default_page_size

    total_pages = max(
        1,
        math.ceil(filtered_count / page_size)
    )

    page = st.number_input(
        "Page",
        min_value=1,
        max_value=total_pages,
        value=1,
        step=1,
        key=f"page_{dataset_key}"
    )

    # --------------------------------------------------------
    # LOAD ONLY CURRENT PAGE
    # --------------------------------------------------------

    df = load_database_page(
        dataset_key=dataset_key,
        columns=columns,
        page=page,
        page_size=page_size,
        search_text=search_text,
        filter_column=filter_column,
        filter_value=filter_value
    )

    # --------------------------------------------------------
    # DISPLAY DATA
    # --------------------------------------------------------

    st.dataframe(
        df,
        use_container_width=True,
        hide_index=True,
        height=450
    )

    st.caption(
        f"Page {page:,} of {total_pages:,} | "
        f"{len(df):,} displayed records | "
        f"{filtered_count:,} matching records"
    )

    # --------------------------------------------------------
    # DOWNLOAD CURRENT PAGE
    # --------------------------------------------------------

    download_col1, download_col2 = st.columns(2)

    with download_col1:

        csv_data = df.to_csv(
            index=False
        ).encode("utf-8-sig")

        st.download_button(
            label="⬇️ Download Displayed Records",
            data=csv_data,
            file_name=f"{dataset_key}_page_{page}.csv",
            mime="text/csv",
            use_container_width=True,
            key=f"download_{dataset_key}"
        )

    with download_col2:

        if st.button(
            "🔄 Refresh Records",
            use_container_width=True,
            key=f"refresh_{dataset_key}"
        ):

            st.rerun()

    # --------------------------------------------------------
    # DATABASE MAINTENANCE
    # --------------------------------------------------------

    with st.expander(
        "⚙️ Database Maintenance"
    ):

        st.warning(
            "Clearing this dataset permanently removes "
            "all its stored records."
        )

        confirm_delete = st.checkbox(
            "I confirm that I want to delete "
            "this dataset's records",
            key=f"delete_confirm_{dataset_key}"
        )

        if st.button(
            "🗑️ Clear Dataset",
            disabled=not confirm_delete,
            key=f"delete_{dataset_key}"
        ):

            try:

                clear_dataset(dataset_key)

                st.success(
                    "Dataset cleared successfully."
                )

                st.rerun()

            except Exception as error:

                st.error(
                    f"Deletion failed: {error}"
                )


# ============================================================
# 14. CREATE FIVE INDEPENDENT TABS
# ============================================================

tab_names = [
    f"{config['icon']} {config['title']}"
    for config in DATASETS.values()
]

tabs = st.tabs(
    tab_names
)

for tab, (dataset_key, config) in zip(
    tabs,
    DATASETS.items()
):

    with tab:

        render_dataset_tab(
            dataset_key,
            config
        )


# ============================================================
# 15. FOOTER
# ============================================================

st.divider()

st.caption(
    "Inventory & Maintenance Database | "
    "Streamlit + PostgreSQL | "
    "Persistent Data Storage"
)
