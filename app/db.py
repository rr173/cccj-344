"""SQLite storage for the travelling-exhibition exposure ledger."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS artworks (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    name               TEXT    NOT NULL,
    illuminance_unit   TEXT    NOT NULL,
    budget_per_period  INTEGER NOT NULL CHECK (budget_per_period >= 0)
);

CREATE TABLE IF NOT EXISTS periods (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    artwork_id    INTEGER NOT NULL REFERENCES artworks(id),
    start_minute  INTEGER NOT NULL,
    end_minute    INTEGER NOT NULL,
    CHECK (end_minute > start_minute)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_periods_art_start
    ON periods(artwork_id, start_minute);

CREATE TABLE IF NOT EXISTS reservations (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    artwork_id        INTEGER NOT NULL REFERENCES artworks(id),
    requested_start   INTEGER NOT NULL,
    requested_end     INTEGER NOT NULL,
    max_illuminance   INTEGER NOT NULL CHECK (max_illuminance >= 0),
    status            TEXT    NOT NULL DEFAULT 'active',
    created_at        TEXT    NOT NULL,
    CHECK (requested_end > requested_start)
);

CREATE TABLE IF NOT EXISTS segments (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id    INTEGER NOT NULL REFERENCES reservations(id),
    artwork_id        INTEGER NOT NULL REFERENCES artworks(id),
    period_id         INTEGER NOT NULL REFERENCES periods(id),
    start_minute      INTEGER NOT NULL,
    end_minute        INTEGER NOT NULL,
    max_illuminance   INTEGER NOT NULL CHECK (max_illuminance >= 0),
    status            TEXT    NOT NULL DEFAULT 'reserved',
    open_minute       INTEGER,
    close_minute      INTEGER,
    opened_by         TEXT,
    closed_by         TEXT,
    manual_review     INTEGER NOT NULL DEFAULT 0,
    CHECK (end_minute > start_minute),
    CHECK (status IN ('reserved','open','closed','canceled','suspended'))
);
CREATE INDEX IF NOT EXISTS ix_segments_art ON segments(artwork_id);
CREATE INDEX IF NOT EXISTS ix_segments_res ON segments(reservation_id);

CREATE TABLE IF NOT EXISTS readings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id    INTEGER NOT NULL REFERENCES segments(id),
    reading_key   TEXT    NOT NULL,
    start_minute  INTEGER NOT NULL,
    end_minute    INTEGER NOT NULL,
    illuminance   INTEGER NOT NULL CHECK (illuminance >= 0),
    revision      INTEGER NOT NULL DEFAULT 1,
    confirmed_by  TEXT    NOT NULL,
    CHECK (end_minute > start_minute),
    UNIQUE(segment_id, reading_key)
);
CREATE INDEX IF NOT EXISTS ix_readings_seg ON readings(segment_id);

-- ---------------------------------------------------------------------------
-- deposit (held against a whole reservation) and payment-gateway bookkeeping
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS deposit_requests (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    request_key          TEXT    NOT NULL UNIQUE,
    artwork_id           INTEGER NOT NULL REFERENCES artworks(id),
    requested_start      INTEGER NOT NULL,
    requested_end        INTEGER NOT NULL,
    max_illuminance      INTEGER NOT NULL CHECK (max_illuminance >= 0),
    deposit_amount       INTEGER NOT NULL CHECK (deposit_amount > 0),
    status               TEXT    NOT NULL,
    charge_operation_id  TEXT,
    charge_id            TEXT,
    reservation_id       INTEGER UNIQUE REFERENCES reservations(id),
    refund_operation_id  TEXT,
    last_error           TEXT,
    created_at           TEXT    NOT NULL,
    updated_at           TEXT    NOT NULL,
    CHECK (requested_end > requested_start),
    CHECK (status IN ('charging', 'payment_failed', 'admitting', 'reserved',
                      'refunding', 'refund_failed', 'refunded'))
);
CREATE INDEX IF NOT EXISTS ix_deposit_artwork ON deposit_requests(artwork_id);

CREATE TABLE IF NOT EXISTS gateway_operations (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_key         TEXT    NOT NULL UNIQUE,
    kind                  TEXT    NOT NULL CHECK (kind IN ('charge', 'refund')),
    amount                INTEGER NOT NULL CHECK (amount > 0),
    operation_id          TEXT,
    charge_id             TEXT,
    status                TEXT    NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'submitted', 'unknown',
                                            'succeeded', 'failed')),
    deposit_request_id    INTEGER NOT NULL REFERENCES deposit_requests(id),
    last_error            TEXT,
    created_at            TEXT    NOT NULL,
    updated_at            TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gateway_deposit ON gateway_operations(deposit_request_id);
-- At most one *live* (non-terminal) refund per deposit: duplicate
-- suspension/cancel events or concurrent syncs cannot open a second refund
-- while one is in flight.  Failed attempts stay on record and each retry gets
-- a fresh row with a new idempotency key.
CREATE UNIQUE INDEX IF NOT EXISTS ux_gateway_live_refund_per_deposit
    ON gateway_operations(deposit_request_id)
    WHERE kind = 'refund' AND status NOT IN ('succeeded', 'failed');
"""

# Columns added after the first release; applied lazily so existing database
# files keep working and historical non-deposit reservations are untouched.
_ADDED_COLUMNS = {
    "reservations": [
        ("deposit_request_id", "INTEGER REFERENCES deposit_requests(id)"),
    ],
}


class Database:
    """Small connection factory; every request gets its own connection."""

    def __init__(self, path: str | Path):
        self.path = str(path)

    def connect(self) -> sqlite3.Connection:
        # check_same_thread=False: each request opens its own short-lived
        # connection, but FastAPI/TestClient may dispatch the dependency and
        # the endpoint body on different worker threads.  BEGIN IMMEDIATE plus
        # busy_timeout serialise writers; connections are never shared between
        # concurrent requests.
        conn = sqlite3.connect(
            self.path, isolation_level=None, timeout=30, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def init(self) -> None:
        parent = Path(self.path).parent
        if str(parent) and not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            self._migrate(conn)
        finally:
            conn.close()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        # Replace the original "one refund row per deposit" index with one that
        # only constrains live (non-terminal) refunds, allowing failed-attempt
        # history and fresh retries.
        indexes = {row["name"] for row in conn.execute("PRAGMA index_list(gateway_operations)")}
        if "ux_gateway_one_refund_per_deposit" in indexes:
            conn.execute("DROP INDEX ux_gateway_one_refund_per_deposit")
        for table, columns in _ADDED_COLUMNS.items():
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in columns:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
