"""Optional month-by-month history, stored in a SQL database.

Off unless DATABASE_URL is set (Streamlit secrets or environment variable).
Works with a local SQLite file (sqlite:///history.sqlite) or any hosted
Postgres. Each month's scored table is stored one row per asset, as JSON, so
adding a column to the scoring pipeline needs no database migration.

Your holdings file is never written here - only the scored table.
"""

import json
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import Column, MetaData, String, Table, Text, create_engine, delete, func, insert, select

_metadata = MetaData()

_history = Table(
    "scored_history", _metadata,
    Column("month", String(7), primary_key=True),  # "YYYY-MM"
    Column("asset", String(64), primary_key=True),
    Column("data", Text, nullable=False),
    Column("saved_at", String(32), nullable=False),
)


def connect(url: str):
    """Create the engine and the table (if missing)."""
    url = url.strip()
    # Hosts hand out postgres:// or postgresql:// URLs; point both at psycopg 3.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
            break
    engine = create_engine(url, pool_pre_ping=True)
    _metadata.create_all(engine)
    return engine


def save_month(engine, month: str, scored: pd.DataFrame) -> int:
    """Store `scored` as the record for `month`, replacing any earlier save."""
    records = json.loads(scored.to_json(orient="records"))
    saved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = [
        {"month": month, "asset": str(r["Asset"]), "data": json.dumps(r), "saved_at": saved_at}
        for r in records
    ]
    if not rows:
        return 0
    with engine.begin() as conn:  # one transaction: all or nothing
        conn.execute(delete(_history).where(_history.c.month == month))
        conn.execute(insert(_history), rows)
    return len(rows)


def saved_months(engine) -> list:
    with engine.connect() as conn:
        result = conn.execute(select(_history.c.month).distinct().order_by(_history.c.month))
        return [r[0] for r in result]


def _to_frame(rows) -> pd.DataFrame:
    return pd.DataFrame([{**json.loads(data), "Month": month} for month, data in rows])


def load_previous(engine, month: str):
    """(month, table) for the latest saved month BEFORE `month`, else (None, None)."""
    with engine.connect() as conn:
        prev = conn.execute(
            select(func.max(_history.c.month)).where(_history.c.month < month)
        ).scalar()
        if prev is None:
            return None, None
        rows = conn.execute(
            select(_history.c.month, _history.c.data).where(_history.c.month == prev)
        ).all()
    return prev, _to_frame(rows)


def load_all(engine) -> pd.DataFrame:
    with engine.connect() as conn:
        rows = conn.execute(
            select(_history.c.month, _history.c.data).order_by(_history.c.month)
        ).all()
    return _to_frame(rows)
