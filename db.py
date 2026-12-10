"""Small database layer with one code path for Supabase/Postgres and SQLite.

Why: the cloud deployment stores telemetry in Supabase (Postgres), while the
laptop demo must still run with zero infrastructure. Rather than maintaining two
applications, every query in app.py is written with ``?`` placeholders and this
module rewrites them for psycopg. Timestamps are stored as ``timestamptz`` in
Postgres and ISO-8601 UTC text in SQLite, so they sort and compare identically.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

BASE_DIR = Path(__file__).parent
DEFAULT_SQLITE = BASE_DIR / "data" / "monitoring.db"
POSTGRES_PREFIXES = ("postgres://", "postgresql://")


def _sanitize_url(url: str) -> str:
    """Drop parameters that libpq rejects but Supabase dashboards like to add.

    In particular Prisma-style ``?pgbouncer=true``; psycopg connections to the
    Supabase pooler work without it because the app disables prepared statements.
    """
    if not url or "pgbouncer=" not in url:
        return url
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key.lower() != "pgbouncer"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def to_iso(value: Any) -> str | None:
    """Normalise a DB timestamp (datetime or text) to ISO-8601 UTC with Z."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("+00:00"):
            return text[:-6] + "Z"
        return text
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS telemetry (
    message_id   TEXT PRIMARY KEY,
    observed_at  TEXT NOT NULL,
    ingested_at  TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    site_id      TEXT NOT NULL,
    drive_id     TEXT NOT NULL,
    gateway_id   TEXT NOT NULL,
    source       TEXT NOT NULL,
    quality      TEXT NOT NULL DEFAULT 'GOOD',
    edge_status  TEXT NOT NULL DEFAULT 'ok',
    msg_sequence INTEGER,
    run_state    TEXT,
    status_word  INTEGER,
    freq_hz      REAL,
    current_a    REAL,
    voltage_v    REAL,
    power_kw     REAL,
    power_factor REAL,
    dc_link_v    REAL,
    speed_rpm    REAL,
    heatsink_c   REAL,
    motor_c      REAL,
    vib_rms_mm_s REAL,
    vib_rms_g    REAL,
    vib_crest    REAL,
    vib_dom_hz   REAL,
    alarm_code   INTEGER,
    warning_code INTEGER,
    extra        TEXT
);
CREATE INDEX IF NOT EXISTS idx_telemetry_drive_time ON telemetry (drive_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_time ON telemetry (observed_at DESC);

CREATE TABLE IF NOT EXISTS events (
    id                   TEXT PRIMARY KEY,
    drive_id             TEXT NOT NULL,
    occurred_at          TEXT NOT NULL,
    event_type           TEXT NOT NULL,
    severity             TEXT NOT NULL,
    state                TEXT NOT NULL,
    title                TEXT NOT NULL,
    detail               TEXT NOT NULL,
    rule_id              TEXT NOT NULL,
    value_num            REAL,
    threshold_num        REAL,
    source               TEXT NOT NULL,
    acknowledged_by      TEXT,
    acknowledgement_note TEXT,
    acknowledged_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_drive_time ON events (drive_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_state ON events (state, occurred_at DESC);

CREATE TABLE IF NOT EXISTS audit_log (
    id         TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    detail     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_log (
    id         TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    channel    TEXT NOT NULL,
    subject    TEXT NOT NULL,
    ok         INTEGER NOT NULL,
    detail     TEXT
);
"""


class Connection:
    """Thin wrapper that hides the placeholder and parameter differences."""

    def __init__(self, raw: Any, is_postgres: bool) -> None:
        self.raw = raw
        self.is_postgres = is_postgres

    # -- parameters -------------------------------------------------------
    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.is_postgres else query

    def _params(self, params: Sequence[Any]) -> tuple[Any, ...]:
        converted = []
        for value in params:
            if isinstance(value, datetime):
                converted.append(value if self.is_postgres else to_iso(value))
            elif isinstance(value, (dict, list)) and self.is_postgres:
                from psycopg.types.json import Jsonb

                converted.append(Jsonb(value))
            elif isinstance(value, (dict, list)):
                converted.append(json.dumps(value))
            else:
                converted.append(value)
        return tuple(converted)

    # -- execution --------------------------------------------------------
    def execute(self, query: str, params: Sequence[Any] = ()) -> Any:
        return self.raw.execute(self._sql(query), self._params(params))

    def executemany(self, query: str, rows: Sequence[Sequence[Any]]) -> Any:
        prepared = [self._params(row) for row in rows]
        if self.is_postgres:
            # psycopg3 has Connection.execute() but not Connection.executemany().
            with self.raw.cursor() as cursor:
                cursor.executemany(self._sql(query), prepared)
            return None
        return self.raw.executemany(query, prepared)

    def scalar(self, query: str, params: Sequence[Any] = ()) -> Any:
        row = self.execute(query, params).fetchone()
        if row is None:
            return None
        return next(iter(dict(row).values()))


class Database:
    def __init__(self, url: str | None = None, sqlite_path: str | Path | None = None) -> None:
        self.url = _sanitize_url((url if url is not None else os.getenv("DATABASE_URL", "")).strip())
        self.is_postgres = self.url.startswith(POSTGRES_PREFIXES)
        self.sqlite_path = Path(sqlite_path or os.getenv("SQLITE_PATH", DEFAULT_SQLITE))

    @property
    def backend(self) -> str:
        return "postgres" if self.is_postgres else "sqlite"

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        if self.is_postgres:
            import psycopg
            from psycopg.rows import dict_row

            raw = psycopg.connect(
                self.url,
                row_factory=dict_row,
                # Supabase's transaction pooler (port 6543) does not support
                # persistent prepared statements.
                prepare_threshold=None,
                connect_timeout=10,
                application_name="danfoss-drive-monitor",
            )
        else:
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            raw = sqlite3.connect(self.sqlite_path, timeout=10)
            raw.row_factory = sqlite3.Row
            raw.execute("PRAGMA journal_mode=WAL")
            raw.execute("PRAGMA busy_timeout=5000")

        conn = Connection(raw, self.is_postgres)
        try:
            yield conn
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()

    def init_schema(self) -> None:
        if self.is_postgres:
            ddl = (BASE_DIR / "schema.sql").read_text(encoding="utf-8")
            with self.connect() as conn:
                for statement in _split_statements(ddl):
                    conn.execute(statement)
        else:
            with self.connect() as conn:
                for statement in _split_statements(SQLITE_SCHEMA):
                    conn.execute(statement)


def _split_statements(sql: str) -> list[str]:
    """Split on ';' at end of line. Keeps simple DDL files working on both drivers."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql.splitlines():
        if line.strip().startswith("--"):
            continue
        buffer.append(line)
        if line.rstrip().endswith(";"):
            statement = "\n".join(buffer).strip().rstrip(";").strip()
            if statement:
                statements.append(statement)
            buffer = []
    remainder = "\n".join(buffer).strip().rstrip(";").strip()
    if remainder:
        statements.append(remainder)
    return statements

