"""Cross-museum transport management for managed paper artworks.

A travelling exhibition already knows when each paper is on display; this
module adds the executable transport arrangements that move the real object
between museums when the tour changes venue.

Domain vocabulary
-----------------
* **trip (班次)**: one registered carrier run with origin museum, destination
  museum, departure minute, estimated arrival minute and an artwork capacity.
  Several artworks may ride the same trip; a trip never carries the same
  artwork twice.
* **enrolment (启用运输管理)**: a one-time record of the museum currently
  holding an artwork and the minute that custody fact is known from.  Only
  artworks without an open case may be enrolled.
* **plan (安排)**: a published batch arrangement.  Each version assigns every
  artwork in the batch a chain of booked trips that respects its remaining
  exhibition windows and every trip's capacity.  Re-planning replaces only the
  batch's own not-yet-shipped bookings; other artworks' bookings and shipments
  that already happened keep occupying their trips.
* **handover (交接)**: the origin museum confirms departure at the trip's
  departure minute; the destination museum confirms receipt at/after the
  estimated arrival minute.  Both are idempotent on a client request key.

Planning windows (relative to the schedule minute)
---------------------------------------------------
* every still-valid ``reserved`` segment must remain at its reservation venue
  for the whole remaining window; a segment without a venue makes the batch
  fail until the venue is back-filled;
* an ``open`` segment blocks departure until the segment's planned end minute,
  which lets an early close trigger a fresh re-plan;
* ``closed`` / ``canceled`` / ``suspended`` segments impose no movement;
* an artwork already shipped but not yet received is continued from the trip's
  destination, using the estimated arrival minute for planning only — an
  actual late receipt drives the next re-plan.

Every mutation runs in one short ``BEGIN IMMEDIATE`` transaction, so a plan
publication, a shipment confirmation and a case opening racing each other end
in records that jointly satisfy capacity and physical-custody constraints.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .errors import DomainError
from . import incidents, service

# Segment states that still occupy wall-clock time on the paper.
_LIVE_SEGMENT_STATUSES = ("reserved", "open")

# Bookings that still occupy a seat on their trip.
_SEAT_STATUSES = ("booked", "shipped", "received")

# Safety bound on candidate chains per artwork: planning problems in this
# domain are small (a handful of legs per artwork), and a bounded exhaustive
# search keeps a pathological input from turning a request into a combinatorial
# explosion.  Hitting the cap simply means the remaining combinations were not
# tried and the batch fails rather than guessing.
_CHAIN_LIMIT = 2000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# lookups
# ---------------------------------------------------------------------------


def get_trip(conn: sqlite3.Connection, trip_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM transport_trips WHERE id = ?", (trip_id,)).fetchone()
    if row is None:
        raise DomainError(404, "运输班次不存在")
    return row


def get_enrollment(conn: sqlite3.Connection, artwork_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM transport_enrollments WHERE artwork_id = ?", (artwork_id,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "该纸本尚未启用运输管理")
    return row


def is_enrolled(conn: sqlite3.Connection, artwork_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM transport_enrollments WHERE artwork_id = ?", (artwork_id,)
    ).fetchone() is not None


def require_enrolled(conn: sqlite3.Connection, artwork_id: int) -> sqlite3.Row:
    return get_enrollment(conn, artwork_id)


def latest_custody(conn: sqlite3.Connection, artwork_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM custody_records
           WHERE artwork_id = ? ORDER BY id DESC LIMIT 1""",
        (artwork_id,),
    ).fetchone()


def current_custody(conn: sqlite3.Connection, artwork_id: int) -> dict[str, Any]:
    """Authoritative physical custody: the latest handover record, or the
    enrolment fact when no handover has happened yet.  The enrolment row is
    the source of truth before the first shipment, so correcting it (e.g. via
    a data-fix) changes custody until a real handover supersedes it."""
    enrollment = get_enrollment(conn, artwork_id)
    record = conn.execute(
        """SELECT * FROM custody_records
           WHERE artwork_id = ? AND kind IN ('shipment', 'receipt')
           ORDER BY id DESC LIMIT 1""",
        (artwork_id,),
    ).fetchone()
    if record is None:
        return {
            "museum": enrollment["custody_museum"],
            "as_of_minute": enrollment["enrolled_minute"],
            "kind": "enroll",
        }
    return {
        "museum": record["museum"],
        "as_of_minute": record["record_minute"],
        "kind": record["kind"],
    }


def latest_actual_minute(conn: sqlite3.Connection, artwork_id: int) -> int:
    """Greatest minute of any real-state record used in planning: open/close
    facts and custody facts.  A schedule minute earlier than this is rejected,
    so planning can never pretend a confirmed physical fact did not happen."""
    latest = get_enrollment(conn, artwork_id)["enrolled_minute"]
    seg = conn.execute(
        """SELECT MAX(COALESCE(close_minute, open_minute)) AS m
           FROM segments
           WHERE artwork_id = ? AND status IN ('open', 'closed')""",
        (artwork_id,),
    ).fetchone()
    if seg["m"] is not None:
        latest = max(latest, seg["m"])
    cust = conn.execute(
        "SELECT MAX(record_minute) AS m FROM custody_records WHERE artwork_id = ?",
        (artwork_id,),
    ).fetchone()
    if cust["m"] is not None:
        latest = max(latest, cust["m"])
    return latest


# ---------------------------------------------------------------------------
# trip registration
# ---------------------------------------------------------------------------


def register_trip(
    conn: sqlite3.Connection,
    *,
    origin_museum: str,
    destination_museum: str,
    depart_minute: int,
    arrive_minute: int,
    capacity: int,
) -> dict[str, Any]:
    if not origin_museum or not destination_museum:
        raise DomainError(422, "始发馆与到达馆不能为空")
    if origin_museum == destination_museum:
        raise DomainError(422, "始发馆与到达馆必须不同")
    if arrive_minute <= depart_minute:
        raise DomainError(422, "预计抵达分钟必须晚于发运分钟")
    if capacity <= 0:
        raise DomainError(422, "可运纸本件数必须为正整数")
    cur = conn.execute(
        """INSERT INTO transport_trips(origin_museum, destination_museum,
                                       depart_minute, arrive_minute, capacity)
           VALUES (?,?,?,?,?)""",
        (origin_museum, destination_museum, depart_minute, arrive_minute, capacity),
    )
    return serialize_trip(conn, get_trip(conn, int(cur.lastrowid)))


def list_trips(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM transport_trips ORDER BY depart_minute, id").fetchall()
    return [serialize_trip(conn, row) for row in rows]


def seats_used(conn: sqlite3.Connection, trip_id: int, *, exclude_artworks: set[int] | None = None) -> int:
    """Seats currently occupied on a trip.  By default every live booking
    counts (booked / shipped / received — released rows no longer hold a seat).
    ``exclude_artworks`` drops the seats of the batch being re-planned, whose
    own not-yet-shipped bookings are about to be replaced."""
    rows = conn.execute(
        f"""SELECT artwork_id FROM transport_bookings
            WHERE trip_id = ? AND status IN ({','.join('?' * len(_SEAT_STATUSES))})""",
        (trip_id, *_SEAT_STATUSES),
    ).fetchall()
    if exclude_artworks:
        return sum(1 for row in rows if row["artwork_id"] not in exclude_artworks)
    return len(rows)


def serialize_trip(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["seats_used"] = seats_used(conn, row["id"])
    data["seats_remaining"] = row["capacity"] - data["seats_used"]
    return data


# ---------------------------------------------------------------------------
# enrolment
# ---------------------------------------------------------------------------


def enroll_artwork(
    conn: sqlite3.Connection, artwork_id: int, custody_museum: str, as_of_minute: int
) -> dict[str, Any]:
    service.get_artwork(conn, artwork_id)
    if not custody_museum:
        raise DomainError(422, "保管馆不能为空")
    if is_enrolled(conn, artwork_id):
        raise DomainError(409, "该纸本已启用运输管理，不能重复登记")
    open_case = conn.execute(
        "SELECT id FROM segments WHERE artwork_id = ? AND status = 'open' LIMIT 1",
        (artwork_id,),
    ).fetchone()
    if open_case is not None:
        raise DomainError(409, "纸本仍在开柜中，不能启用运输管理；请先闭柜")
    # The schedule world cannot start before an already confirmed real fact.
    factual = conn.execute(
        """SELECT MAX(COALESCE(close_minute, open_minute)) AS m
           FROM segments
           WHERE artwork_id = ? AND status IN ('open', 'closed')""",
        (artwork_id,),
    ).fetchone()
    if factual["m"] is not None and as_of_minute < factual["m"]:
        raise DomainError(422, "启用分钟不得早于最近的实际开柜/闭柜记录")
    now = _now()
    conn.execute(
        """INSERT INTO transport_enrollments(artwork_id, custody_museum, enrolled_minute, created_at)
           VALUES (?,?,?,?)""",
        (artwork_id, custody_museum, as_of_minute, now),
    )
    conn.execute(
        """INSERT INTO custody_records(artwork_id, museum, record_minute, kind,
                                       booking_id, confirmed_by, created_at)
           VALUES (?,?,?, 'enroll', NULL, '系统登记', ?)""",
        (artwork_id, custody_museum, as_of_minute, now),
    )
    return transport_view(conn, artwork_id)


# ---------------------------------------------------------------------------
# reservation venue
# ---------------------------------------------------------------------------


def set_reservation_venue(conn: sqlite3.Connection, reservation_id: int, venue: str) -> dict[str, Any]:
    if not venue:
        raise DomainError(422, "固定场馆不能为空")
    reservation = conn.execute(
        "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
    ).fetchone()
    if reservation is None:
        raise DomainError(404, "预约不存在")
    # A venue change must not silently invalidate an already published chain:
    # an artwork holding live bookings has to be re-planned explicitly.
    live = conn.execute(
        f"""SELECT 1 FROM transport_bookings b
            JOIN transport_plans p ON p.id = b.plan_id
            WHERE b.artwork_id = ?
              AND b.status IN ({','.join('?' * len(_SEAT_STATUSES))})
            LIMIT 1""",
        (reservation["artwork_id"], *_SEAT_STATUSES),
    ).fetchone()
    if live is not None:
        raise DomainError(
            409,
            "该纸本已有在途或未释放的运输席位；请先按新场馆重排后再修改预约场馆",
        )
    conn.execute("UPDATE reservations SET venue = ? WHERE id = ?", (venue, reservation_id))
    if reservation["deposit_request_id"] is not None:
        conn.execute(
            "UPDATE deposit_requests SET venue = ? WHERE id = ?",
            (venue, reservation["deposit_request_id"]),
        )
    return {
        "reservation_id": reservation_id,
        "artwork_id": reservation["artwork_id"],
        "venue": venue,
    }


# ---------------------------------------------------------------------------
# planning: remaining-window model
# ---------------------------------------------------------------------------


def _stays(conn: sqlite3.Connection, artwork_id: int, schedule_minute: int) -> list[dict[str, Any]]:
    """Ordered, merged venue-presence obligations still in the future.

    Each stay says "the paper must be at ``museum`` throughout
    ``[start_minute, end_minute)``".  Consecutive reserved segments in the same
    museum merge into one stay; an open segment only contributes its earliest
    shippable time (its planned end), since it currently holds the paper in its
    own museum.
    """
    segments = service.list_segments(conn, artwork_id)
    raw: list[dict[str, Any]] = []
    missing_venue: sqlite3.Row | None = None
    for segment in segments:
        if segment["status"] not in _LIVE_SEGMENT_STATUSES:
            continue
        if segment["status"] == "open":
            # The case is physically open: nothing moves until its planned end.
            raw.append(
                {
                    "museum": None,
                    "start_minute": schedule_minute,
                    "end_minute": segment["end_minute"],
                    "blocking": True,
                    "segment_id": segment["id"],
                }
            )
            continue
        # reserved: only the part still in the schedule window remains binding.
        start = max(segment["start_minute"], schedule_minute)
        if start >= segment["end_minute"]:
            continue  # segment already lapsed at the schedule minute
        reservation = conn.execute(
            "SELECT venue FROM reservations WHERE id = ?", (segment["reservation_id"],)
        ).fetchone()
        venue = reservation["venue"] if reservation is not None else None
        if venue is None:
            missing_venue = segment
            continue
        raw.append(
            {
                "museum": venue,
                "start_minute": start,
                "end_minute": segment["end_minute"],
                "blocking": False,
                "segment_id": segment["id"],
            }
        )

    if missing_venue is not None:
        raise DomainError(
            422,
            f"展段 id={missing_venue['id']}（{missing_venue['start_minute']}.."
            f"{missing_venue['end_minute']}）缺少固定场馆，请先补登场馆再安排运输",
        )

    raw.sort(key=lambda s: (s["start_minute"], s["end_minute"]))
    # Merge adjacent / overlapping stays in the same museum.  The open-case
    # block (museum=None) is never merged: it only delays departure.
    merged: list[dict[str, Any]] = []
    for stay in raw:
        if stay["blocking"]:
            merged.append(stay)
            continue
        if (
            merged
            and not merged[-1]["blocking"]
            and merged[-1]["museum"] == stay["museum"]
            and stay["start_minute"] <= merged[-1]["end_minute"]
        ):
            merged[-1]["end_minute"] = max(merged[-1]["end_minute"], stay["end_minute"])
        else:
            merged.append(dict(stay))
    return merged


def _in_flight_booking(conn: sqlite3.Connection, artwork_id: int) -> sqlite3.Row | None:
    """A shipped-but-not-received booking, if any.  Its trip destination is the
    museum the next leg may be planned from."""
    return conn.execute(
        """SELECT b.*, t.origin_museum, t.destination_museum, t.depart_minute,
                  t.arrive_minute, t.capacity
           FROM transport_bookings b
           JOIN transport_trips t ON t.id = b.trip_id
           WHERE b.artwork_id = ? AND b.status = 'shipped'
           ORDER BY b.id DESC LIMIT 1""",
        (artwork_id,),
    ).fetchone()


def _enumerate_chains(
    trips: list[sqlite3.Row],
    stays: list[dict[str, Any]],
    origin_museum: str,
    available_from: int,
) -> list[list[int]]:
    """All feasible ordered trip-id chains that start from ``origin_museum`` at
    or after ``available_from`` and put the paper in the right museum for every
    stay.  Same-minute arrival/departure connections are allowed; a trip may
    appear at most once in a chain."""
    results: list[list[int]] = []
    chain: list[int] = []
    used: set[int] = set()

    def search(museum: str, free_at: int, stay_idx: int) -> None:
        if len(results) >= _CHAIN_LIMIT:
            return
        # Consume every stay already satisfied while the paper stays put.
        while stay_idx < len(stays):
            stay = stays[stay_idx]
            if stay["blocking"]:
                # Open case: departure only after its planned end.  The block
                # ends there regardless of museum.
                free_at = max(free_at, stay["end_minute"])
                stay_idx += 1
                continue
            # The paper can wait out this stay without moving only when it is
            # already physically at the stay's museum and free (not still in
            # transit) before the stay begins.
            if stay["museum"] == museum and free_at <= stay["start_minute"]:
                free_at = max(free_at, stay["end_minute"])
                stay_idx += 1
                continue
            break
        if stay_idx >= len(stays):
            results.append(list(chain))
            return
        target = stays[stay_idx]
        if target["blocking"]:  # pragma: no cover - blocks consumed above
            search(museum, free_at, stay_idx)
            return
        # Try every trip leaving the current museum late enough and landing at
        # the target museum before the stay's start minute.
        for trip in trips:
            if trip["id"] in used:
                continue
            if trip["origin_museum"] != museum:
                continue
            if trip["depart_minute"] < free_at:
                continue
            if trip["arrive_minute"] > target["start_minute"]:
                continue
            chain.append(trip["id"])
            used.add(trip["id"])
            search(trip["destination_museum"], trip["arrive_minute"], stay_idx)
            used.remove(trip["id"])
            chain.pop()
            if len(results) >= _CHAIN_LIMIT:
                return

    search(origin_museum, available_from, 0)
    return results


def _plan_batch(
    conn: sqlite3.Connection, artwork_ids: list[int], schedule_minute: int
) -> dict[int, list[int]]:
    """Solve the batch.  Returns ``artwork_id -> ordered trip ids`` for every
    artwork, including an empty chain when no movement is still required.

    Exhaustive over the small space of per-artwork chains, then a depth-first
    assignment against the *committed* seat counts (other artworks' bookings
    and already-happened shipments always keep their seats).
    """
    trips = conn.execute("SELECT * FROM transport_trips ORDER BY id").fetchall()
    trip_by_id = {t["id"]: t for t in trips}
    batch = set(artwork_ids)

    per_artwork: list[tuple[int, list[list[int]]]] = []
    for artwork_id in artwork_ids:
        if latest_actual_minute(conn, artwork_id) > schedule_minute:
            raise DomainError(
                422,
                f"纸本 {artwork_id} 的调度时刻 {schedule_minute} "
                "早于其最近的实际状态记录，不能据此规划",
            )
        stays = _stays(conn, artwork_id, schedule_minute)
        in_flight = _in_flight_booking(conn, artwork_id)
        if in_flight is not None:
            origin_museum = in_flight["destination_museum"]
            available_from = max(schedule_minute, in_flight["arrive_minute"])
        else:
            custody = current_custody(conn, artwork_id)
            origin_museum = custody["museum"]
            available_from = max(schedule_minute, custody["as_of_minute"])
        chains = _enumerate_chains(trips, stays, origin_museum, available_from)
        if not chains:
            raise DomainError(
                409,
                f"纸本 {artwork_id} 找不到满足场馆与剩余展出窗口的班次衔接，整批安排失败",
            )
        per_artwork.append((artwork_id, chains))

    # Most-constrained artwork first prunes the assignment tree fastest.
    per_artwork.sort(key=lambda item: len(item[1]))

    # Committed occupancy: every live seat not belonging to the batch itself.
    committed: dict[int, int] = {}
    committed_rows = conn.execute(
        f"""SELECT trip_id, COUNT(*) AS n FROM transport_bookings
            WHERE status IN ({','.join('?' * len(_SEAT_STATUSES))})
            GROUP BY trip_id""",
        (*_SEAT_STATUSES,),
    ).fetchall()
    for row in committed_rows:
        committed[row["trip_id"]] = row["n"]
    # Subtract the batch's own seats: those bookings are replaced on success.
    own_rows = conn.execute(
        f"""SELECT trip_id, COUNT(*) AS n FROM transport_bookings
            WHERE status IN ({','.join('?' * len(_SEAT_STATUSES))})
              AND artwork_id IN ({','.join('?' * len(batch))})
            GROUP BY trip_id""",
        (*_SEAT_STATUSES, *batch),
    ).fetchall()
    for row in own_rows:
        committed[row["trip_id"]] = committed.get(row["trip_id"], 0) - row["n"]

    assignment: dict[int, list[int]] = {}
    # Chain occupancy per trip during the search.
    usage: dict[int, int] = dict(committed)

    def assign(pos: int) -> bool:
        if pos == len(per_artwork):
            return True
        artwork_id, chains = per_artwork[pos]
        for chain in chains:
            # Capacity check; the same trip can never repeat inside one chain
            # (enforced by ``used`` in the enumeration), so each leg adds one.
            if any(
                usage.get(trip_id, 0) + 1 > trip_by_id[trip_id]["capacity"]
                for trip_id in chain
            ):
                continue
            for trip_id in chain:
                usage[trip_id] = usage.get(trip_id, 0) + 1
            assignment[artwork_id] = chain
            if assign(pos + 1):
                return True
            for trip_id in chain:
                usage[trip_id] -= 1
            del assignment[artwork_id]
        return False

    if not assign(0):
        raise DomainError(409, "找不到让整批按场馆和窗口衔接且不超运力的组合，整批安排失败")
    return assignment


# ---------------------------------------------------------------------------
# plan publication
# ---------------------------------------------------------------------------


def publish_plan(
    conn: sqlite3.Connection, *, request_key: str | None, artwork_ids: list[int], schedule_minute: int
) -> dict[str, Any]:
    """Publish a new arrangement for the whole batch, or leave every existing
    arrangement untouched when no feasible combination exists.

    ``request_key`` is an optional client idempotency key: replaying the same
    key with the same body returns the original plan instead of publishing a
    new version; the same key with another body is rejected.
    """
    if not artwork_ids:
        raise DomainError(422, "批次至少包含一件纸本")
    unique_ids = list(dict.fromkeys(artwork_ids))
    for artwork_id in unique_ids:
        service.get_artwork(conn, artwork_id)
        require_enrolled(conn, artwork_id)

    if request_key:
        existing = conn.execute(
            "SELECT * FROM plan_requests WHERE request_key = ?", (request_key,)
        ).fetchone()
        if existing is not None:
            if (
                json.loads(existing["payload_json"])["artwork_ids"] == unique_ids
                and existing["schedule_minute"] == schedule_minute
            ):
                return serialize_plan(conn, existing["plan_id"])
            raise DomainError(409, f"请求号 {request_key} 已用于不同的运输安排请求")

    # All feasibility work happens on data read inside this same write
    # transaction, so a racing shipment/opening is either already visible here
    # or serialises behind this commit and re-validates against the new plan.
    assignment = _plan_batch(conn, unique_ids, schedule_minute)

    version_row = conn.execute("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM transport_plans").fetchone()
    version = version_row["v"]
    now = _now()
    plan_cur = conn.execute(
        """INSERT INTO transport_plans(version, schedule_minute, created_at)
           VALUES (?,?,?)""",
        (version, schedule_minute, now),
    )
    plan_id = int(plan_cur.lastrowid)

    batch = set(unique_ids)
    # Release the batch's own earlier seats that have not shipped yet.
    conn.execute(
        f"""UPDATE transport_bookings SET status = 'released'
            WHERE artwork_id IN ({','.join('?' * len(batch))})
              AND status = 'booked'""",
        (*batch,),
    )
    for artwork_id in unique_ids:
        conn.execute(
            "INSERT INTO transport_plan_artworks(plan_id, artwork_id) VALUES (?,?)",
            (plan_id, artwork_id),
        )
        for leg_index, trip_id in enumerate(assignment[artwork_id]):
            conn.execute(
                """INSERT INTO transport_bookings(plan_id, artwork_id, trip_id, leg_index, status)
                   VALUES (?,?,?,?,'booked')""",
                (plan_id, artwork_id, trip_id, leg_index),
            )

    if request_key:
        conn.execute(
            """INSERT INTO plan_requests(request_key, plan_id, schedule_minute,
                                         payload_json, created_at)
               VALUES (?,?,?,?,?)""",
            (
                request_key,
                plan_id,
                schedule_minute,
                json.dumps({"artwork_ids": unique_ids}, separators=(",", ":")),
                now,
            ),
        )
    return serialize_plan(conn, plan_id)


def list_plans(conn: sqlite3.Connection, artwork_id: int | None = None) -> list[dict[str, Any]]:
    if artwork_id is None:
        rows = conn.execute("SELECT * FROM transport_plans ORDER BY version").fetchall()
    else:
        rows = conn.execute(
            """SELECT DISTINCT p.* FROM transport_plans p
               JOIN transport_plan_artworks pa ON pa.plan_id = p.id
               WHERE pa.artwork_id = ? ORDER BY p.version""",
            (artwork_id,),
        ).fetchall()
    return [serialize_plan(conn, row["id"]) for row in rows]


def latest_plan_for_artwork(conn: sqlite3.Connection, artwork_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT p.* FROM transport_plans p
           JOIN transport_plan_artworks pa ON pa.plan_id = p.id
           WHERE pa.artwork_id = ?
           ORDER BY p.version DESC LIMIT 1""",
        (artwork_id,),
    ).fetchone()


def serialize_plan(conn: sqlite3.Connection, plan_id: int) -> dict[str, Any]:
    plan = conn.execute("SELECT * FROM transport_plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise DomainError(404, "运输安排不存在")
    bookings = conn.execute(
        """SELECT b.*, t.origin_museum, t.destination_museum, t.depart_minute,
                  t.arrive_minute, t.capacity
           FROM transport_bookings b
           JOIN transport_trips t ON t.id = b.trip_id
           WHERE b.plan_id = ?
           ORDER BY b.artwork_id, b.leg_index, b.id""",
        (plan_id,),
    ).fetchall()
    by_artwork: dict[int, list[dict[str, Any]]] = {}
    # Every artwork in the batch appears, even when its feasible chain is empty
    # (the paper already sits in the right museum for every remaining window).
    artwork_ids = [
        row["artwork_id"]
        for row in conn.execute(
            "SELECT DISTINCT artwork_id FROM transport_plan_artworks WHERE plan_id = ? ORDER BY artwork_id",
            (plan_id,),
        ).fetchall()
    ]
    for artwork_id in artwork_ids:
        by_artwork.setdefault(artwork_id, [])
    for booking in bookings:
        by_artwork.setdefault(booking["artwork_id"], []).append(
            serialize_booking(conn, booking)
        )
    return {
        "plan_id": plan["id"],
        "version": plan["version"],
        "schedule_minute": plan["schedule_minute"],
        "created_at": plan["created_at"],
        "artworks": [
            {"artwork_id": artwork_id, "bookings": legs}
            for artwork_id, legs in sorted(by_artwork.items())
        ],
    }


def serialize_booking(conn: sqlite3.Connection, booking: sqlite3.Row) -> dict[str, Any]:
    shipment = conn.execute(
        "SELECT * FROM shipments WHERE booking_id = ?", (booking["id"],)
    ).fetchone()
    receipt = None
    if shipment is not None:
        receipt = conn.execute(
            "SELECT * FROM receipts WHERE shipment_id = ?", (shipment["id"],)
        ).fetchone()
    return {
        "booking_id": booking["id"],
        "artwork_id": booking["artwork_id"],
        "leg_index": booking["leg_index"],
        "status": booking["status"],
        "trip": {
            "trip_id": booking["trip_id"],
            "origin_museum": booking["origin_museum"],
            "destination_museum": booking["destination_museum"],
            "depart_minute": booking["depart_minute"],
            "arrive_minute": booking["arrive_minute"],
            "capacity": booking["capacity"],
        },
        "shipped_minute": shipment["shipped_minute"] if shipment else None,
        "received_minute": receipt["received_minute"] if receipt else None,
    }


# ---------------------------------------------------------------------------
# handovers: shipment and receipt confirmations
# ---------------------------------------------------------------------------


def _replay_idempotent(
    conn: sqlite3.Connection, request_key: str, kind: str, payload: dict[str, Any]
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM handover_idempotency WHERE request_key = ?", (request_key,)
    ).fetchone()
    if row is None:
        return None
    if row["kind"] != kind or json.loads(row["payload_json"]) != payload:
        raise DomainError(409, f"请求号 {request_key} 已存在但内容不同；同号不同内容将被拒绝")
    if kind == "shipment":
        return serialize_handover(conn, shipment_id=row["target_id"])
    return serialize_handover(conn, receipt_id=row["target_id"])


def _remember_idempotent(
    conn: sqlite3.Connection, request_key: str, kind: str, target_id: int, payload: dict[str, Any]
) -> None:
    conn.execute(
        """INSERT INTO handover_idempotency(request_key, kind, target_id, payload_json, created_at)
           VALUES (?,?,?,?,?)""",
        (request_key, kind, target_id, json.dumps(payload, separators=(",", ":")), _now()),
    )


def confirm_shipment(
    conn: sqlite3.Connection,
    *,
    request_key: str,
    artwork_id: int,
    trip_id: int,
    shipped_minute: int,
    confirmed_by: str,
) -> dict[str, Any]:
    if not confirmed_by:
        raise DomainError(422, "确认人不能为空")
    payload = {
        "artwork_id": artwork_id,
        "trip_id": trip_id,
        "shipped_minute": shipped_minute,
        "confirmed_by": confirmed_by,
    }
    replay = _replay_idempotent(conn, request_key, "shipment", payload)
    if replay is not None:
        return replay

    require_enrolled(conn, artwork_id)
    # A pending leak inspection blocks new physical departure.  An already
    # shipped object remains receivable: receipt has no analogous guard.
    incidents.ensure_not_blocked(conn, artwork_id, "实际发运")
    trip = get_trip(conn, trip_id)
    if shipped_minute != trip["depart_minute"]:
        raise DomainError(
            422,
            f"发运分钟必须等于班次发运分钟 {trip['depart_minute']}（收到 {shipped_minute}）",
        )

    # Must correspond to a booking of the current (latest) plan version.
    plan = latest_plan_for_artwork(conn, artwork_id)
    if plan is None:
        raise DomainError(409, "该纸本没有已发布的运输安排，不能确认发运")
    booking = conn.execute(
        "SELECT * FROM transport_bookings WHERE plan_id = ? AND artwork_id = ? AND trip_id = ?",
        (plan["id"], artwork_id, trip_id),
    ).fetchone()
    if booking is None:
        raise DomainError(409, "该班次不是当前版本为该纸本订阅的班次，不能确认发运")
    if booking["status"] != "booked":
        raise DomainError(409, f"席位状态为 {booking['status']}，不能再次发运")

    custody = current_custody(conn, artwork_id)
    if custody["museum"] != trip["origin_museum"]:
        raise DomainError(
            409,
            f"纸本当前由 {custody['museum']} 保管，与始发馆 {trip['origin_museum']} 不符",
        )
    open_case = conn.execute(
        "SELECT id, end_minute FROM segments WHERE artwork_id = ? AND status = 'open' LIMIT 1",
        (artwork_id,),
    ).fetchone()
    if open_case is not None:
        raise DomainError(409, f"展段 id={open_case['id']} 仍在开柜中，不能发运")
    if shipped_minute < latest_actual_minute(conn, artwork_id):
        raise DomainError(422, "发运分钟不得早于最近的闭柜或保管记录")

    now = _now()
    cur = conn.execute(
        """INSERT INTO shipments(booking_id, artwork_id, trip_id, shipped_minute,
                                 confirmed_by, created_at)
           VALUES (?,?,?,?,?,?)""",
        (booking["id"], artwork_id, trip_id, shipped_minute, confirmed_by, now),
    )
    shipment_id = int(cur.lastrowid)
    conn.execute(
        "UPDATE transport_bookings SET status = 'shipped' WHERE id = ?", (booking["id"],)
    )
    conn.execute(
        """INSERT INTO custody_records(artwork_id, museum, record_minute, kind,
                                       booking_id, confirmed_by, created_at)
           VALUES (?,?,?, 'shipment', ?, ?, ?)""",
        (artwork_id, trip["origin_museum"], shipped_minute, booking["id"], confirmed_by, now),
    )
    incidents.expire_stale_releases(conn, artwork_id=artwork_id)
    _remember_idempotent(conn, request_key, "shipment", shipment_id, payload)
    return serialize_handover(conn, shipment_id=shipment_id)


def confirm_receipt(
    conn: sqlite3.Connection,
    *,
    request_key: str,
    artwork_id: int,
    trip_id: int,
    received_minute: int,
    confirmed_by: str,
) -> dict[str, Any]:
    if not confirmed_by:
        raise DomainError(422, "确认人不能为空")
    payload = {
        "artwork_id": artwork_id,
        "trip_id": trip_id,
        "received_minute": received_minute,
        "confirmed_by": confirmed_by,
    }
    replay = _replay_idempotent(conn, request_key, "receipt", payload)
    if replay is not None:
        return replay

    require_enrolled(conn, artwork_id)
    trip = get_trip(conn, trip_id)
    # Match the shipment that actually happened — even if later legs were
    # re-planned afterwards.
    shipment = conn.execute(
        "SELECT * FROM shipments WHERE artwork_id = ? AND trip_id = ? ORDER BY id DESC LIMIT 1",
        (artwork_id, trip_id),
    ).fetchone()
    if shipment is None:
        raise DomainError(409, "该纸本在该班次上没有已发生的发运，不能签收")
    existing_receipt = conn.execute(
        "SELECT id FROM receipts WHERE shipment_id = ?", (shipment["id"],)
    ).fetchone()
    if existing_receipt is not None:
        raise DomainError(409, "该次发运已经签收")
    if received_minute < trip["arrive_minute"]:
        raise DomainError(
            422,
            f"签收分钟不得早于预计抵达分钟 {trip['arrive_minute']}（收到 {received_minute}）",
        )

    now = _now()
    cur = conn.execute(
        """INSERT INTO receipts(shipment_id, artwork_id, trip_id, received_minute,
                                confirmed_by, created_at)
           VALUES (?,?,?,?,?,?)""",
        (shipment["id"], artwork_id, trip_id, received_minute, confirmed_by, now),
    )
    receipt_id = int(cur.lastrowid)
    conn.execute(
        "UPDATE transport_bookings SET status = 'received' WHERE id = ?",
        (shipment["booking_id"],),
    )
    conn.execute(
        """INSERT INTO custody_records(artwork_id, museum, record_minute, kind,
                                       booking_id, confirmed_by, created_at)
           VALUES (?,?,?, 'receipt', ?, ?, ?)""",
        (
            artwork_id,
            trip["destination_museum"],
            received_minute,
            shipment["booking_id"],
            confirmed_by,
            now,
        ),
    )
    incidents.expire_stale_releases(conn, artwork_id=artwork_id)
    _remember_idempotent(conn, request_key, "receipt", receipt_id, payload)
    return serialize_handover(conn, receipt_id=receipt_id)


def serialize_handover(
    conn: sqlite3.Connection,
    *,
    shipment_id: int | None = None,
    receipt_id: int | None = None,
) -> dict[str, Any]:
    if receipt_id is not None:
        receipt = conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        if receipt is None:
            raise DomainError(404, "签收记录不存在")
        shipment = conn.execute(
            "SELECT * FROM shipments WHERE id = ?", (receipt["shipment_id"],)
        ).fetchone()
        return {
            "kind": "receipt",
            "receipt_id": receipt["id"],
            "shipment_id": shipment["id"],
            "artwork_id": receipt["artwork_id"],
            "trip_id": receipt["trip_id"],
            "received_minute": receipt["received_minute"],
            "confirmed_by": receipt["confirmed_by"],
            "created_at": receipt["created_at"],
        }
    shipment = conn.execute("SELECT * FROM shipments WHERE id = ?", (shipment_id,)).fetchone()
    if shipment is None:
        raise DomainError(404, "发运记录不存在")
    receipt = conn.execute(
        "SELECT * FROM receipts WHERE shipment_id = ?", (shipment["id"],)
    ).fetchone()
    return {
        "kind": "shipment",
        "shipment_id": shipment["id"],
        "receipt_id": receipt["id"] if receipt else None,
        "artwork_id": shipment["artwork_id"],
        "trip_id": shipment["trip_id"],
        "shipped_minute": shipment["shipped_minute"],
        "confirmed_by": shipment["confirmed_by"],
        "created_at": shipment["created_at"],
    }


def list_handovers(conn: sqlite3.Connection, artwork_id: int) -> list[dict[str, Any]]:
    require_enrolled(conn, artwork_id)
    out: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT id FROM shipments WHERE artwork_id = ? ORDER BY id", (artwork_id,)
    ).fetchall():
        out.append(serialize_handover(conn, shipment_id=row["id"]))
    for row in conn.execute(
        "SELECT id FROM receipts WHERE artwork_id = ? ORDER BY id", (artwork_id,)
    ).fetchall():
        out.append(serialize_handover(conn, receipt_id=row["id"]))
    out.sort(key=lambda item: item["created_at"])
    return out


# ---------------------------------------------------------------------------
# managed-artwork view
# ---------------------------------------------------------------------------


def transport_view(conn: sqlite3.Connection, artwork_id: int) -> dict[str, Any]:
    enrollment = require_enrolled(conn, artwork_id)
    custody = current_custody(conn, artwork_id)
    plan = latest_plan_for_artwork(conn, artwork_id)
    bookings: list[dict[str, Any]] = []
    if plan is not None:
        rows = conn.execute(
            """SELECT b.*, t.origin_museum, t.destination_museum, t.depart_minute,
                      t.arrive_minute, t.capacity
               FROM transport_bookings b
               JOIN transport_trips t ON t.id = b.trip_id
               WHERE b.plan_id = ? AND b.artwork_id = ?
               ORDER BY b.leg_index, b.id""",
            (plan["id"], artwork_id),
        ).fetchall()
        bookings = [serialize_booking(conn, row) for row in rows]
    in_flight = _in_flight_booking(conn, artwork_id)
    return {
        "artwork_id": artwork_id,
        "enrolled": True,
        "enrolled_minute": enrollment["enrolled_minute"],
        "custody": custody,
        "in_flight": in_flight is not None,
        "current_plan_version": plan["version"] if plan is not None else None,
        "current_bookings": bookings,
        "handovers": list_handovers(conn, artwork_id),
    }
