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
"""


class Database:
    """Small connection factory; every request gets its own connection."""

    def __init__(self, path: str | Path):
        self.path = str(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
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
        finally:
            conn.close()
