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

-- ---------------------------------------------------------------------------
-- cross-museum transport management
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS transport_trips (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_museum    TEXT    NOT NULL,
    destination_museum TEXT  NOT NULL,
    depart_minute    INTEGER NOT NULL,
    arrive_minute    INTEGER NOT NULL,
    capacity         INTEGER NOT NULL CHECK (capacity > 0),
    CHECK (arrive_minute > depart_minute),
    CHECK (origin_museum <> destination_museum)
);
CREATE INDEX IF NOT EXISTS ix_trips_route ON transport_trips(origin_museum, destination_museum);

-- Enrolling an artwork switches it into transport management.  Enrolment is a
-- one-time registration of the museum currently holding the paper and the
-- minute at which that custody fact is known; it is refused while a case is
-- open, because an open segment must close before the paper can travel.
CREATE TABLE IF NOT EXISTS transport_enrollments (
    artwork_id        INTEGER PRIMARY KEY REFERENCES artworks(id),
    custody_museum    TEXT    NOT NULL,
    enrolled_minute   INTEGER NOT NULL,
    created_at        TEXT    NOT NULL
);

-- Append-only custody facts.  Every shipment (leaving a museum) and every
-- receipt (accepted at a museum) writes one row.  The latest row is the
-- authoritative current custody location; an enrolled artwork without any
-- handover is held at its enrolment museum.
CREATE TABLE IF NOT EXISTS custody_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    artwork_id    INTEGER NOT NULL REFERENCES artworks(id),
    museum        TEXT    NOT NULL,
    record_minute INTEGER NOT NULL,
    kind          TEXT    NOT NULL CHECK (kind IN ('enroll', 'shipment', 'receipt')),
    booking_id    INTEGER REFERENCES transport_bookings(id),
    confirmed_by  TEXT    NOT NULL,
    created_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_custody_artwork ON custody_records(artwork_id, id);

-- One row per published arrangement for a batch.  Versions are globally
-- monotonic; a later plan containing an artwork supersedes that artwork's
-- earlier bookings (the old rows are marked released, never deleted).
CREATE TABLE IF NOT EXISTS transport_plans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    version         INTEGER NOT NULL UNIQUE,
    schedule_minute INTEGER NOT NULL,
    created_at      TEXT    NOT NULL
);

-- Batch membership of each published plan, kept separately from bookings so an
-- artwork whose feasible chain is empty still appears in the arrangement.
CREATE TABLE IF NOT EXISTS transport_plan_artworks (
    plan_id    INTEGER NOT NULL REFERENCES transport_plans(id),
    artwork_id INTEGER NOT NULL REFERENCES artworks(id),
    PRIMARY KEY (plan_id, artwork_id)
);

-- Idempotency for batch plan publications: same key + same body returns the
-- originally published version; same key with another body is rejected.
CREATE TABLE IF NOT EXISTS plan_requests (
    request_key     TEXT PRIMARY KEY,
    plan_id         INTEGER NOT NULL REFERENCES transport_plans(id),
    schedule_minute INTEGER NOT NULL,
    payload_json    TEXT NOT NULL,
    created_at      TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS transport_bookings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id       INTEGER NOT NULL REFERENCES transport_plans(id),
    artwork_id    INTEGER NOT NULL REFERENCES artworks(id),
    trip_id       INTEGER NOT NULL REFERENCES transport_trips(id),
    leg_index     INTEGER NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'booked'
                  CHECK (status IN ('booked', 'shipped', 'received', 'released')),
    CHECK (leg_index >= 0)
);
CREATE INDEX IF NOT EXISTS ix_bookings_trip ON transport_bookings(trip_id);
CREATE INDEX IF NOT EXISTS ix_bookings_artwork ON transport_bookings(artwork_id, plan_id);
-- One trip holds at most one seat per artwork, and only among live bookings:
-- released rows are history and must not block a re-plan that books the same
-- trip again in a later version.
CREATE UNIQUE INDEX IF NOT EXISTS ux_bookings_live_art_trip
    ON transport_bookings(artwork_id, trip_id)
    WHERE status IN ('booked', 'shipped', 'received');

CREATE TABLE IF NOT EXISTS shipments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id     INTEGER NOT NULL UNIQUE REFERENCES transport_bookings(id),
    artwork_id     INTEGER NOT NULL REFERENCES artworks(id),
    trip_id        INTEGER NOT NULL REFERENCES transport_trips(id),
    shipped_minute INTEGER NOT NULL,
    confirmed_by   TEXT    NOT NULL,
    created_at     TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_shipments_artwork ON shipments(artwork_id);

CREATE TABLE IF NOT EXISTS receipts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    shipment_id     INTEGER NOT NULL UNIQUE REFERENCES shipments(id),
    artwork_id      INTEGER NOT NULL REFERENCES artworks(id),
    trip_id         INTEGER NOT NULL REFERENCES transport_trips(id),
    received_minute INTEGER NOT NULL,
    confirmed_by    TEXT    NOT NULL,
    created_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_receipts_artwork ON receipts(artwork_id);

-- Handover requests are idempotent on the client-chosen request key: the same
-- key replays the same shipment/receipt exactly once; the same key with a
-- different payload is rejected.
CREATE TABLE IF NOT EXISTS handover_idempotency (
    request_key   TEXT PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('shipment', 'receipt')),
    target_id     INTEGER NOT NULL,
    payload_json  TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- water-leak incident isolation
-- ---------------------------------------------------------------------------

-- A leak is identified by the museum's incident number.  Only the minute range
-- is corrected; every correction is retained as an immutable revision.
CREATE TABLE IF NOT EXISTS water_incidents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_number TEXT NOT NULL UNIQUE,
    museum          TEXT NOT NULL,
    start_minute    INTEGER NOT NULL,
    end_minute      INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    CHECK (end_minute > start_minute)
);

CREATE TABLE IF NOT EXISTS water_incident_revisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id   INTEGER NOT NULL REFERENCES water_incidents(id),
    revision_no   INTEGER NOT NULL,
    start_minute  INTEGER NOT NULL,
    end_minute    INTEGER NOT NULL,
    registered_by TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE(incident_id, revision_no),
    CHECK (end_minute > start_minute)
);
CREATE INDEX IF NOT EXISTS ix_water_revisions_incident
    ON water_incident_revisions(incident_id, revision_no);

-- A materialised evidence basis makes the identifier used in a clearance
-- stable across ordinary queries and safe under concurrent release requests.
-- Queries create one for each current positive hit; a later active row with
-- the same hash is a new generation after the prior basis expired (including
-- hit -> no hit -> hit again).
CREATE TABLE IF NOT EXISTS water_incident_bases (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id      INTEGER NOT NULL REFERENCES water_incidents(id),
    artwork_id       INTEGER NOT NULL REFERENCES artworks(id),
    basis_key        TEXT NOT NULL,
    basis_generation INTEGER NOT NULL CHECK (basis_generation >= 1),
    status           TEXT NOT NULL CHECK (status IN ('active', 'stale')),
    UNIQUE(incident_id, artwork_id, basis_key, basis_generation)
);
CREATE INDEX IF NOT EXISTS ix_water_bases_current
    ON water_incident_bases(incident_id, artwork_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS ux_water_active_basis_key
    ON water_incident_bases(incident_id, artwork_id, basis_key)
    WHERE status = 'active';

-- One clearance covers one continuously valid evidence basis for one artwork
-- under one incident.  Expired rows are retained as an audit trail.
CREATE TABLE IF NOT EXISTS water_incident_releases (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id      INTEGER NOT NULL REFERENCES water_incidents(id),
    artwork_id       INTEGER NOT NULL REFERENCES artworks(id),
    basis_row_id     INTEGER NOT NULL REFERENCES water_incident_bases(id),
    basis_key        TEXT NOT NULL,
    basis_generation INTEGER NOT NULL CHECK (basis_generation >= 1),
    status           TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'expired')),
    confirmed_by     TEXT NOT NULL,
    expired_reason   TEXT,
    created_at       TEXT NOT NULL,
    expired_at       TEXT,
    UNIQUE(incident_id, artwork_id, basis_row_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_water_active_release_per_basis
    ON water_incident_releases(basis_row_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS ix_water_releases_pair
    ON water_incident_releases(incident_id, artwork_id, status);
"""

# Columns added after the first release; applied lazily so existing database
# files keep working and historical non-deposit reservations are untouched.
_ADDED_COLUMNS = {
    "reservations": [
        ("deposit_request_id", "INTEGER REFERENCES deposit_requests(id)"),
        # Fixed museum used for later case opening and transport planning.
        # NULL for reservations never given a venue (historical behaviour);
        # managed artworks must have one on every still-valid segment.
        ("venue", "TEXT"),
    ],
    "deposit_requests": [
        ("venue", "TEXT"),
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
