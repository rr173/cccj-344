"""Water-leak incident isolation for transport-managed paper artworks.

The leak module deliberately uses only *actual* custody facts:

* an enrolment or a real receipt starts time during which a museum holds the
  paper;
* a real shipment ends that museum's holding interval;
* planned trips, booked seats and estimated arrivals are never evidence.

All intervals are half-open.  A hit therefore requires a positive-length
intersection ``[max(incident_start, stay_start), min(incident_end, stay_end))``.
A shipped-but-not-received paper is not held by either museum during transit and
cannot be hit until an actual receipt creates a new stay.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .errors import DomainError
from . import service


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# incident registration and correction
# ---------------------------------------------------------------------------


def get_incident(conn: sqlite3.Connection, incident_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM water_incidents WHERE id = ?", (incident_id,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "漏水事故不存在")
    return row


def get_incident_by_number(conn: sqlite3.Connection, incident_number: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM water_incidents WHERE incident_number = ?",
        (incident_number,),
    ).fetchone()


def create_incident(
    conn: sqlite3.Connection,
    *,
    incident_number: str,
    museum: str,
    start_minute: int,
    end_minute: int,
    registered_by: str,
) -> dict[str, Any]:
    if end_minute <= start_minute:
        raise DomainError(422, "事故结束分钟必须晚于开始分钟")
    if get_incident_by_number(conn, incident_number) is not None:
        raise DomainError(409, f"事故编号 {incident_number} 已登记")
    now = _now()
    cur = conn.execute(
        """INSERT INTO water_incidents(incident_number, museum, start_minute,
                                       end_minute, created_at, updated_at)
           VALUES (?,?,?,?,?,?)""",
        (incident_number, museum, start_minute, end_minute, now, now),
    )
    incident_id = int(cur.lastrowid)
    conn.execute(
        """INSERT INTO water_incident_revisions(incident_id, revision_no,
                                                start_minute, end_minute,
                                                registered_by, created_at)
           VALUES (?,1,?,?,?,?)""",
        (incident_id, start_minute, end_minute, registered_by, now),
    )
    return serialize_incident(conn, incident_id)


def revise_incident(
    conn: sqlite3.Connection,
    incident_id: int,
    *,
    start_minute: int,
    end_minute: int,
    registered_by: str,
) -> dict[str, Any]:
    incident = get_incident(conn, incident_id)
    if end_minute <= start_minute:
        raise DomainError(422, "事故结束分钟必须晚于开始分钟")
    revision_row = conn.execute(
        "SELECT COALESCE(MAX(revision_no), 0) + 1 AS n FROM water_incident_revisions WHERE incident_id = ?",
        (incident_id,),
    ).fetchone()
    now = _now()
    conn.execute(
        """INSERT INTO water_incident_revisions(incident_id, revision_no,
                                                start_minute, end_minute,
                                                registered_by, created_at)
           VALUES (?,?,?,?,?,?)""",
        (incident_id, revision_row["n"], start_minute, end_minute, registered_by, now),
    )
    conn.execute(
        """UPDATE water_incidents
           SET start_minute = ?, end_minute = ?, updated_at = ?
           WHERE id = ?""",
        (start_minute, end_minute, now, incident_id),
    )
    # Existing clearances remain valid only when the same physical stay still
    # produces the same evidence basis and a positive hit.
    expire_stale_releases(conn, incident_id=incident_id)
    return serialize_incident(conn, incident_id)


def list_incidents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id FROM water_incidents ORDER BY id").fetchall()
    return [serialize_incident(conn, row["id"]) for row in rows]


def serialize_incident(conn: sqlite3.Connection, incident_id: int) -> dict[str, Any]:
    incident = get_incident(conn, incident_id)
    revisions = [
        dict(row)
        for row in conn.execute(
            """SELECT id, revision_no, start_minute, end_minute, registered_by, created_at
               FROM water_incident_revisions
               WHERE incident_id = ?
               ORDER BY revision_no""",
            (incident_id,),
        ).fetchall()
    ]
    return {
        "incident_id": incident["id"],
        "incident_number": incident["incident_number"],
        "museum": incident["museum"],
        "start_minute": incident["start_minute"],
        "end_minute": incident["end_minute"],
        "created_at": incident["created_at"],
        "updated_at": incident["updated_at"],
        "revisions": revisions,
    }


# ---------------------------------------------------------------------------
# actual-custody interval model
# ---------------------------------------------------------------------------


def _custody_events(conn: sqlite3.Connection, artwork_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT cr.*,
                  s.id AS shipment_row_id, s.booking_id AS shipment_booking_id,
                  s.trip_id AS shipment_trip_id, s.shipped_minute,
                  r.id AS receipt_row_id, r.shipment_id AS receipt_shipment_id,
                  r.trip_id AS receipt_trip_id, r.received_minute,
                  rt.destination_museum AS receipt_museum
           FROM custody_records cr
           LEFT JOIN shipments s
                  ON cr.kind = 'shipment' AND s.booking_id = cr.booking_id
           LEFT JOIN shipments rs
                  ON cr.kind = 'receipt' AND rs.booking_id = cr.booking_id
           LEFT JOIN receipts r ON r.shipment_id = rs.id
           LEFT JOIN transport_trips rt ON rt.id = r.trip_id
           WHERE cr.artwork_id = ?
           ORDER BY cr.id""",
        (artwork_id,),
    ).fetchall()


def _custody_stays(conn: sqlite3.Connection, artwork_id: int) -> list[dict[str, Any]]:
    """Build actual museum holding intervals from append-only custody facts."""
    stays: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for event in _custody_events(conn, artwork_id):
        if event["kind"] in ("enroll", "receipt"):
            if current is not None:
                # Defensive closure; normal custody sequences already close a
                # stay with shipment before the next receipt.
                current["end_minute"] = event["record_minute"]
                stays.append(current)
            current = {
                "museum": event["museum"],
                "start_minute": event["record_minute"],
                "end_minute": None,
                "inbound_event": event,
                "departure_event": None,
            }
        elif event["kind"] == "shipment":
            if current is None:
                raise DomainError(500, "保管记录缺少到馆依据，无法判定漏水事故在馆区间")
            current["end_minute"] = event["record_minute"]
            current["departure_event"] = event
            stays.append(current)
            current = None
    if current is not None:
        stays.append(current)
    return stays


def _inbound_evidence(event: sqlite3.Row) -> dict[str, Any]:
    base = {
        "kind": event["kind"],
        "custody_record_id": event["id"],
        "museum": event["museum"],
        "as_of_minute": event["record_minute"],
        "confirmed_by": event["confirmed_by"],
        "created_at": event["created_at"],
    }
    if event["kind"] == "receipt":
        base.update(
            {
                "receipt_id": event["receipt_row_id"],
                "shipment_id": event["receipt_shipment_id"],
                "trip_id": event["receipt_trip_id"],
                "received_minute": event["received_minute"],
            }
        )
    return base


def _departure_evidence(event: sqlite3.Row) -> dict[str, Any]:
    return {
        "kind": "shipment",
        "custody_record_id": event["id"],
        "shipment_id": event["shipment_row_id"],
        "booking_id": event["shipment_booking_id"],
        "trip_id": event["shipment_trip_id"],
        "museum": event["museum"],
        "shipped_minute": event["shipped_minute"],
        "confirmed_by": event["confirmed_by"],
        "created_at": event["created_at"],
    }


def _basis_key(
    incident_id: int,
    artwork_id: int,
    stay: dict[str, Any],
    overlap_start: int,
    overlap_end: int,
) -> str:
    departure = stay["departure_event"]
    payload = {
        "incident_id": incident_id,
        "artwork_id": artwork_id,
        "inbound_custody_record_id": stay["inbound_event"]["id"],
        "departure_custody_record_id": None if departure is None else departure["id"],
        "stay_start_minute": stay["start_minute"],
        "stay_end_minute": stay["end_minute"],
        # The cleared basis covers this exact positive hit intersection.  An
        # incident correction that changes it therefore gets a new basis id.
        "hit_start_minute": overlap_start,
        "hit_end_minute": overlap_end,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _basis_identifier(row: sqlite3.Row) -> str:
    return f"wib-{row['basis_key']}-g{row['basis_generation']}"


def _next_basis_generation(
    conn: sqlite3.Connection, incident_id: int, artwork_id: int, basis_key: str
) -> int:
    row = conn.execute(
        """SELECT COALESCE(MAX(basis_generation), 0) + 1 AS generation
           FROM water_incident_bases
           WHERE incident_id = ? AND artwork_id = ? AND basis_key = ?""",
        (incident_id, artwork_id, basis_key),
    ).fetchone()
    return int(row["generation"])


def _get_basis(conn: sqlite3.Connection, basis_row_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM water_incident_bases WHERE id = ?", (basis_row_id,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "待检依据不存在")
    return row


def parse_basis_identifier(basis_id: str) -> tuple[str, int]:
    parts = basis_id.split("-g")
    if len(parts) != 2 or not parts[0].startswith("wib-") or not parts[1].isdigit():
        raise DomainError(422, "待检依据标识格式不正确")
    return parts[0].removeprefix("wib-"), int(parts[1])


def _find_active_basis(
    conn: sqlite3.Connection, incident_id: int, artwork_id: int, basis_key: str
) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM water_incident_bases
           WHERE incident_id = ? AND artwork_id = ? AND basis_key = ?
             AND status = 'active'
           ORDER BY basis_generation DESC LIMIT 1""",
        (incident_id, artwork_id, basis_key),
    ).fetchone()


def _mark_basis_stale(
    conn: sqlite3.Connection, basis_row_id: int, reason: str, when: str
) -> None:
    conn.execute(
        "UPDATE water_incident_bases SET status = 'stale' WHERE id = ?",
        (basis_row_id,),
    )
    conn.execute(
        """UPDATE water_incident_releases
           SET status = 'expired', expired_reason = ?, expired_at = ?
           WHERE basis_row_id = ? AND status = 'active'""",
        (reason, when, basis_row_id),
    )


def _ensure_active_basis(
    conn: sqlite3.Connection,
    *,
    incident_id: int,
    artwork_id: int,
    basis_key: str,
) -> sqlite3.Row:
    existing = _find_active_basis(conn, incident_id, artwork_id, basis_key)
    if existing is not None:
        return existing
    cur = conn.execute(
        """INSERT INTO water_incident_bases(incident_id, artwork_id, basis_key,
                                            basis_generation, status)
           VALUES (?,?,?,?,'active')""",
        (
            incident_id,
            artwork_id,
            basis_key,
            _next_basis_generation(conn, incident_id, artwork_id, basis_key),
        ),
    )
    return _get_basis(conn, int(cur.lastrowid))


# ---------------------------------------------------------------------------
# matching and querying
# ---------------------------------------------------------------------------


def _enrolled_artwork_ids(conn: sqlite3.Connection) -> list[int]:
    return [
        row["artwork_id"]
        for row in conn.execute(
            "SELECT artwork_id FROM transport_enrollments ORDER BY artwork_id"
        ).fetchall()
    ]


def _evaluate_pair(
    conn: sqlite3.Connection,
    incident: sqlite3.Row,
    artwork_id: int,
) -> dict[str, Any]:
    hits: list[dict[str, Any]] = []
    for stay in _custody_stays(conn, artwork_id):
        if stay["museum"] != incident["museum"]:
            continue
        overlap_start = max(incident["start_minute"], stay["start_minute"])
        stay_end = (
            stay["end_minute"] if stay["end_minute"] is not None else incident["end_minute"]
        )
        overlap_end = min(incident["end_minute"], stay_end)
        if overlap_end <= overlap_start:
            continue  # half-open intervals: touching at one minute is not a hit

        basis_key = _basis_key(
            incident["id"], artwork_id, stay, overlap_start, overlap_end
        )
        departure = stay["departure_event"]
        # Only departure strictly before incident end is relevant evidence for
        # this query.  A departure at/after end does not shorten the hit.
        early_departure = (
            departure
            if departure is not None and departure["record_minute"] < incident["end_minute"]
            else None
        )
        basis = _ensure_active_basis(
            conn,
            incident_id=incident["id"],
            artwork_id=artwork_id,
            basis_key=basis_key,
        )
        release = conn.execute(
            """SELECT * FROM water_incident_releases
               WHERE basis_row_id = ? AND status = 'active'
               ORDER BY id DESC LIMIT 1""",
            (basis["id"],),
        ).fetchone()
        hits.append(
            {
                "artwork_id": artwork_id,
                "basis_id": _basis_identifier(basis),
                "basis_key": basis_key,
                "status": "released" if release is not None else "pending",
                "intersection": {
                    "start_minute": overlap_start,
                    "end_minute": overlap_end,
                },
                "museum": stay["museum"],
                "stay_interval": {
                    "start_minute": stay["start_minute"],
                    "end_minute": stay["end_minute"],
                },
                "inbound_evidence": _inbound_evidence(stay["inbound_event"]),
                "departure_evidence": (
                    None if early_departure is None else _departure_evidence(early_departure)
                ),
                "release": (
                    None if release is None else serialize_release(conn, release)
                ),
            }
        )
    return {
        "artwork_id": artwork_id,
        "hit": bool(hits),
        "pending": any(item["status"] == "pending" for item in hits),
        "bases": hits,
    }


def _operational_notices(conn: sqlite3.Connection) -> dict[str, Any]:
    # Existing work in flight must remain finishable.  Surface it explicitly so
    # the duty officer knows receipt/case closure still needs handling while
    # incident isolation is active.
    open_cases = [
        {
            "artwork_id": row["artwork_id"],
            "segment_id": row["id"],
            "notice": "纸本已开柜；事故隔离不阻止闭柜核销，请值班员处理",
        }
        for row in conn.execute(
            """SELECT s.id, s.artwork_id FROM segments s
               JOIN transport_enrollments e ON e.artwork_id = s.artwork_id
               WHERE s.status = 'open' ORDER BY s.artwork_id, s.id"""
        ).fetchall()
    ]
    in_flight = [
        {
            "artwork_id": row["artwork_id"],
            "booking_id": row["id"],
            "trip_id": row["trip_id"],
            "notice": "纸本已在途；事故隔离不阻止继续签收，请接收馆值班员处理",
        }
        for row in conn.execute(
            """SELECT id, artwork_id, trip_id FROM transport_bookings
               WHERE status = 'shipped' ORDER BY artwork_id, id"""
        ).fetchall()
    ]
    return {"open_cases": open_cases, "in_flight_shipments": in_flight}


def incident_query(conn: sqlite3.Connection, incident_id: int) -> dict[str, Any]:
    incident = get_incident(conn, incident_id)
    artworks = [
        _evaluate_pair(conn, incident, artwork_id)
        for artwork_id in _enrolled_artwork_ids(conn)
    ]
    pending_count = sum(
        len([basis for basis in item["bases"] if basis["status"] == "pending"])
        for item in artworks
        if item["hit"]
    )
    return {
        "incident": serialize_incident(conn, incident_id),
        "pending_basis_count": pending_count,
        "artworks": artworks,
        "notices": _operational_notices(conn),
    }


def artwork_incidents(conn: sqlite3.Connection, artwork_id: int) -> dict[str, Any]:
    service.get_artwork(conn, artwork_id)
    incidents = conn.execute(
        """SELECT i.* FROM water_incidents i
           JOIN transport_enrollments e ON e.artwork_id = ?
           ORDER BY i.id""",
        (artwork_id,),
    ).fetchall()
    results = [_evaluate_pair(conn, incident, artwork_id) for incident in incidents]
    return {
        "artwork_id": artwork_id,
        "incidents": results,
        "pending": any(item["pending"] for item in results),
        "notices": _operational_notices(conn),
    }


def blocking_incidents(conn: sqlite3.Connection, artwork_id: int) -> list[dict[str, Any]]:
    """Incidents with at least one currently pending evidence basis."""
    service.get_artwork(conn, artwork_id)
    rows = conn.execute(
        "SELECT * FROM water_incidents ORDER BY id"
    ).fetchall()
    blocked = []
    for incident in rows:
        evaluation = _evaluate_pair(conn, incident, artwork_id)
        if evaluation["pending"]:
            blocked.append(
                {
                    "incident_id": incident["id"],
                    "incident_number": incident["incident_number"],
                    "museum": incident["museum"],
                    "pending_basis_ids": [
                        item["basis_id"]
                        for item in evaluation["bases"]
                        if item["status"] == "pending"
                    ],
                }
            )
    return blocked


def ensure_not_blocked(conn: sqlite3.Connection, artwork_id: int, action: str) -> None:
    blocked = blocking_incidents(conn, artwork_id)
    if blocked:
        details = "; ".join(
            f"事故 {item['incident_number']}（{item['museum']}，待检依据 "
            f"{', '.join(item['pending_basis_ids'])}）"
            for item in blocked
        )
        raise DomainError(409, f"漏水事故隔离未放行，不能{action}：{details}")


# ---------------------------------------------------------------------------
# clearance / release
# ---------------------------------------------------------------------------


def confirm_release(
    conn: sqlite3.Connection,
    *,
    incident_id: int,
    artwork_id: int,
    basis_id: str,
    confirmed_by: str,
) -> dict[str, Any]:
    get_incident(conn, incident_id)
    service.get_artwork(conn, artwork_id)
    basis_key, generation = parse_basis_identifier(basis_id)
    basis = conn.execute(
        """SELECT * FROM water_incident_bases
           WHERE incident_id = ? AND artwork_id = ? AND basis_key = ?
             AND basis_generation = ?""",
        (incident_id, artwork_id, basis_key, generation),
    ).fetchone()
    if basis is None or basis["status"] != "active":
        raise DomainError(409, "待检依据已过期或当前不再命中，不能凭该标识放行；请重新查询")

    current_identifier = _basis_identifier(basis)
    current = _evaluate_pair(conn, get_incident(conn, incident_id), artwork_id)
    current_basis = next(
        (item for item in current["bases"] if item["basis_id"] == current_identifier),
        None,
    )
    if current_basis is None:
        raise DomainError(409, "待检依据已过期或当前不再命中，不能凭该标识放行；请重新查询")

    existing = conn.execute(
        """SELECT * FROM water_incident_releases
           WHERE basis_row_id = ? AND status = 'active'""",
        (basis["id"],),
    ).fetchone()
    if existing is not None:
        # Re-sending the same valid confirmation is idempotent and keeps one
        # result, even if a different client repeats it.
        return serialize_release(conn, existing)

    now = _now()
    try:
        cur = conn.execute(
            """INSERT INTO water_incident_releases(incident_id, artwork_id, basis_row_id,
                                                   basis_key, basis_generation, status,
                                                   confirmed_by, created_at)
               VALUES (?,?,?,?,?,'active',?,?)""",
            (
                incident_id,
                artwork_id,
                basis["id"],
                basis_key,
                generation,
                confirmed_by,
                now,
            ),
        )
    except sqlite3.IntegrityError:
        # A concurrent request can win between the read above and this insert.
        # BEGIN IMMEDIATE normally serialises writers, but the partial unique
        # index remains the durable idempotency guarantee.
        existing = conn.execute(
            """SELECT * FROM water_incident_releases
               WHERE basis_row_id = ? AND status = 'active'""",
            (basis["id"],),
        ).fetchone()
        if existing is not None:
            return serialize_release(conn, existing)
        raise
    return serialize_release(conn, conn.execute(
        "SELECT * FROM water_incident_releases WHERE id = ?", (cur.lastrowid,)
    ).fetchone())


def expire_stale_releases(
    conn: sqlite3.Connection,
    *,
    incident_id: int | None = None,
    artwork_id: int | None = None,
) -> None:
    """Expire clearances whose hit or actual-custody basis changed.

    Irrelevant rows (different incident or artwork) are never touched.  This
    runs inside the same short write transaction as an incident correction or
    an actual shipment/receipt, giving all concurrent operations a serial order
    in which each clearance is checked against committed facts.
    """
    active_bases = conn.execute(
        """SELECT * FROM water_incident_bases
           WHERE status = 'active'
             AND (? IS NULL OR incident_id = ?)
             AND (? IS NULL OR artwork_id = ?)""",
        (incident_id, incident_id, artwork_id, artwork_id),
    ).fetchall()
    now = _now()
    for basis in active_bases:
        incident = get_incident(conn, basis["incident_id"])
        current = _evaluate_pair(conn, incident, basis["artwork_id"])
        current_keys = {item["basis_key"] for item in current["bases"]}
        if not current["hit"]:
            reason = "no_longer_hit"
        elif basis["basis_key"] not in current_keys:
            reason = "basis_changed"
        else:
            continue
        _mark_basis_stale(conn, basis["id"], reason, now)


def serialize_release(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data.pop("basis_row_id", None)
    data["basis_id"] = f"wib-{row['basis_key']}-g{row['basis_generation']}"
    return data
