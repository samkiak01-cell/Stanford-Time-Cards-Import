# app.py
from __future__ import annotations

import os
import io
from typing import List

import pandas as pd
import psycopg2
from psycopg2.extras import execute_values
import streamlit as st


# ============================================================
# Streamlit config
# ============================================================
st.set_page_config(page_title="Stanford Time Import (MVP)", layout="centered")
st.title("Stanford Time Import (MVP)")
st.write(
    "Upload the two files (.xlsx or .csv). "
    "The app truncates staging tables, loads both files, then runs the SQL tool."
)


# ============================================================
# DB CONFIG
# ============================================================
DB_HOST = os.environ.get("DB_HOST", "production.cf6isg9q3yt8.us-east-1.rds.amazonaws.com")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_NAME = os.environ.get("DB_NAME", "warehouse")  # hard-set per your message
DB_USER = os.environ.get("DB_USER", "samkia")

# Prefer env var. Temporary fallback included so it runs immediately.
DB_PASSWORD = os.environ.get("DB_PASSWORD")

DB_SSLMODE = os.environ.get("DB_SSLMODE", "require")


# ============================================================
# TARGET TABLES + TOOL
# ============================================================
TIMECARD_TABLE = "tools.stanford_import_reqs"
PUNCHES_TABLE = "tools.stanford_punches"
RUN_SQL = "CALL tools.create_ukg_time_import();"

TRUNCATE_BEFORE_LOAD = True
FAIL_ON_SCHEMA_MISMATCH = True


# ============================================================
# Helpers
# ============================================================
def get_conn():
    if not DB_NAME:
        raise ValueError("DB_NAME is required.")
    if not DB_PASSWORD:
        raise ValueError("DB_PASSWORD is required.")

    return psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        connect_timeout=10,
        sslmode=DB_SSLMODE,
    )


def split_table(full_table: str) -> tuple[str, str]:
    if "." not in full_table:
        raise ValueError(f"Expected schema.table format, got: {full_table}")
    return tuple(full_table.split(".", 1))


def get_table_columns(cur, full_table: str) -> List[str]:
    schema, table = split_table(full_table)
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        ORDER BY ordinal_position;
        """,
        (schema, table),
    )
    return [r[0] for r in cur.fetchall()]


def truncate_table(cur, full_table: str) -> None:
    # Table names are constants (trusted), not user input.
    cur.execute(f"TRUNCATE TABLE {full_table};")


def read_uploaded_file(uploaded_file) -> pd.DataFrame:
    """
    Supports .xlsx (first sheet) and .csv
    """
    name = uploaded_file.name.lower()

    if name.endswith(".xlsx"):
        data = uploaded_file.read()
        df = pd.read_excel(io.BytesIO(data), dtype=object)  # first sheet
    elif name.endswith(".csv"):
        df = pd.read_csv(uploaded_file, dtype=object)
    else:
        raise ValueError("Unsupported file type. Use .xlsx or .csv")

    df.columns = [str(c).strip() for c in df.columns]
    return df


def validate_df_matches_table(cur, full_table: str, df: pd.DataFrame) -> List[str]:
    """
    Fail mode: requires exact column set match (order can differ).
    Returns DB columns in ordinal order for consistent insert.
    """
    db_cols = get_table_columns(cur, full_table)
    df_cols = list(df.columns)

    if set(df_cols) != set(db_cols):
        missing = [c for c in db_cols if c not in df_cols]
        extra = [c for c in df_cols if c not in db_cols]
        raise ValueError(
            "Schema mismatch.\n"
            f"Table: {full_table}\n"
            f"Missing columns in file: {missing}\n"
            f"Extra columns in file: {extra}"
        )

    return db_cols


def insert_dataframe(cur, full_table: str, df: pd.DataFrame, db_cols_in_order: List[str]) -> int:
    if df.empty:
        return 0

    # Reorder to match DB
    df2 = df[db_cols_in_order]

    values = [tuple(x) for x in df2.itertuples(index=False, name=None)]
    col_sql = ", ".join([f'"{c}"' for c in db_cols_in_order])

    sql = f"INSERT INTO {full_table} ({col_sql}) VALUES %s"
    execute_values(cur, sql, values, page_size=2000)
    return len(values)


# ============================================================
# UI
# ============================================================
timecard_file = st.file_uploader(
    "Upload Timecard Status (.xlsx or .csv)",
    type=["xlsx", "csv"],
    key="timecard",
)

punches_file = st.file_uploader(
    "Upload Punches (.xlsx or .csv)",
    type=["xlsx", "csv"],
    key="punches",
)

run_btn = st.button(
    "Load files + Run import",
    type="primary",
    disabled=not (timecard_file and punches_file),
)

with st.expander("Config (read-only)", expanded=False):
    st.code(
        "\n".join(
            [
                f"DB_HOST = {DB_HOST}",
                f"DB_PORT = {DB_PORT}",
                f"DB_NAME = {DB_NAME}",
                f"DB_USER = {DB_USER}",
                f"DB_PASSWORD = {'(set)' if DB_PASSWORD else '(MISSING)'}",
                f"DB_SSLMODE = {DB_SSLMODE}",
                "",
                f"TIMECARD_TABLE = {TIMECARD_TABLE}",
                f"PUNCHES_TABLE  = {PUNCHES_TABLE}",
                f"TRUNCATE_BEFORE_LOAD = {TRUNCATE_BEFORE_LOAD}",
                f"FAIL_ON_SCHEMA_MISMATCH = {FAIL_ON_SCHEMA_MISMATCH}",
                "",
                f"RUN_SQL = {RUN_SQL}",
            ]
        ),
        language="text",
    )


if run_btn:
    try:
        st.info("Reading uploaded files...")
        df_timecard = read_uploaded_file(timecard_file)
        df_punches = read_uploaded_file(punches_file)

        st.info("Connecting to database...")
        conn = get_conn()
        conn.autocommit = False

        with conn:
            with conn.cursor() as cur:
                if FAIL_ON_SCHEMA_MISMATCH:
                    st.info("Validating schemas...")
                    timecard_cols = validate_df_matches_table(cur, TIMECARD_TABLE, df_timecard)
                    punches_cols = validate_df_matches_table(cur, PUNCHES_TABLE, df_punches)
                else:
                    timecard_cols = list(df_timecard.columns)
                    punches_cols = list(df_punches.columns)

                if TRUNCATE_BEFORE_LOAD:
                    st.info("Truncating staging tables...")
                    truncate_table(cur, TIMECARD_TABLE)
                    truncate_table(cur, PUNCHES_TABLE)

                st.info("Loading Timecard Status...")
                insert_dataframe(cur, TIMECARD_TABLE, df_timecard, timecard_cols)

                st.info("Loading Punches...")
                insert_dataframe(cur, PUNCHES_TABLE, df_punches, punches_cols)

                st.info("Running SQL tool...")
                cur.execute(RUN_SQL)

        st.success("Imports complete. SQL tool call ran.")

    except Exception as e:
        st.error("Run failed.")
        st.exception(e)
