"""Exposure-ledger domain service.

Arithmetic invariant, per artwork and per protection period:

    verified actual exposure (closed segments, unmeasured minutes at the
    segment's committed maximum)
  + current exposure of open segments (the larger of their full commitment and
    readings received so far, so early low readings never release the unclosed
    tail)
  + commitments of reserved (not yet started) segments
  <= the museum-supplied integer budget for that period.

Budgets never move between periods.  Reservations are split at period
boundaries and admitted only when every resulting segment fits.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable

from .errors import DomainError

# A planned segment in one of these states occupies wall-clock time on the
# paper.  Suspended / canceled segments no longer commit the object.
CONFLICTING_STATUSES = ("reserved", "open", "closed")


@contextmanager
def transaction(conn: sqlite3.Connection):
    """Run BEGIN IMMEDIATE .. COMMIT.  Refund obligations enqueued during the
    transaction are persisted in the same commit; the HTTP layer discovers and
    drives them afterwards, so no in-memory bucket has to cross the FastAPI
    dependency-generator boundary."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# lookups
# ---------------------------------------------------------------------------


def get_artwork(conn: sqlite3.Connection, artwork_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM artworks WHERE id = ?", (artwork_id,)).fetchone()
    if row is None:
        raise DomainError(404, "纸本不存在")
    return row


def get_segment(conn: sqlite3.Connection, segment_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
    if row is None:
        raise DomainError(404, "展段不存在")
    return row


def get_period(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM periods WHERE id = ?", (period_id,)).fetchone()
    if row is None:
        raise DomainError(404, "保护期不存在")
    return row


def list_periods(conn: sqlite3.Connection, artwork_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM periods WHERE artwork_id = ? ORDER BY start_minute, id",
        (artwork_id,),
    ).fetchall()


def list_segments(conn: sqlite3.Connection, artwork_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM segments WHERE artwork_id = ? ORDER BY start_minute, id",
        (artwork_id,),
    ).fetchall()


def list_readings(conn: sqlite3.Connection, segment_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM readings WHERE segment_id = ? ORDER BY start_minute, id",
        (segment_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# artwork / periods
# ---------------------------------------------------------------------------


def create_artwork(conn, name: str, illuminance_unit: str, budget_per_period: int) -> dict:
    cur = conn.execute(
        "INSERT INTO artworks(name, illuminance_unit, budget_per_period) VALUES (?,?,?)",
        (name, illuminance_unit, budget_per_period),
    )
    return dict(get_artwork(conn, int(cur.lastrowid)))


def add_period(conn, artwork_id: int, start_minute: int, end_minute: int) -> dict:
    get_artwork(conn, artwork_id)
    if end_minute <= start_minute:
        raise DomainError(422, "保护期结束必须晚于开始")
    clash = conn.execute(
        """SELECT * FROM periods
           WHERE artwork_id = ? AND start_minute < ? AND end_minute > ?
           LIMIT 1""",
        (artwork_id, end_minute, start_minute),
    ).fetchone()
    if clash is not None:
        raise DomainError(
            409,
            f"保护期与已登记保护期重叠（{clash['start_minute']}..{clash['end_minute']}）",
        )
    cur = conn.execute(
        "INSERT INTO periods(artwork_id, start_minute, end_minute) VALUES (?,?,?)",
        (artwork_id, start_minute, end_minute),
    )
    return dict(get_period(conn, int(cur.lastrowid)))


# ---------------------------------------------------------------------------
# exposure arithmetic
# ---------------------------------------------------------------------------


def commitment(segment: sqlite3.Row | dict) -> int:
    return segment["max_illuminance"] * (segment["end_minute"] - segment["start_minute"])


def measured_exposure(readings: Iterable[sqlite3.Row | dict]) -> int:
    total = 0
    for reading in readings:
        minutes = reading["end_minute"] - reading["start_minute"]
        total += reading["illuminance"] * minutes
    return total


def closed_actual(segment: sqlite3.Row | dict, readings: list) -> int:
    """Verified exposure between opening and closing.

    Measured slices count at their recorded illuminance; every unmeasured
    minute between opening and closing is charged at the segment's committed
    maximum.  Time before opening was not exposed at all.
    """
    start = segment["open_minute"]
    close = segment["close_minute"]
    measured = 0
    covered = 0
    for reading in readings:
        lo = max(reading["start_minute"], start)
        hi = min(reading["end_minute"], close)
        if hi > lo:
            measured += reading["illuminance"] * (hi - lo)
            covered += hi - lo
    unmeasured = max((close - start) - covered, 0)
    return measured + segment["max_illuminance"] * unmeasured


def segment_usage(segment: sqlite3.Row | dict, readings: list) -> int:
    """Exposure currently charged against the period for one segment."""
    status = segment["status"]
    if status == "closed":
        return closed_actual(segment, readings)
    if status == "open":
        # Full commitment stays charged while the case is open: partial low
        # readings must not release the not-yet-closed remainder.
        return max(commitment(segment), measured_exposure(readings))
    if status == "reserved":
        return commitment(segment)
    return 0  # suspended / canceled


def _readings_by_segment(conn: sqlite3.Connection, artwork_id: int) -> dict[int, list]:
    rows = conn.execute(
        """SELECT r.* FROM readings r
           JOIN segments s ON s.id = r.segment_id
           WHERE s.artwork_id = ?
           ORDER BY r.segment_id, r.start_minute, r.id""",
        (artwork_id,),
    ).fetchall()
    grouped: dict[int, list] = {}
    for row in rows:
        grouped.setdefault(row["segment_id"], []).append(row)
    return grouped


def ledger(conn: sqlite3.Connection, artwork_id: int) -> dict:
    """Single source of truth for opening, reading backfill and admission."""
    artwork = get_artwork(conn, artwork_id)
    periods = list_periods(conn, artwork_id)
    segments = list_segments(conn, artwork_id)
    readings = _readings_by_segment(conn, artwork_id)
    by_period: dict[int, list] = {}
    for segment in segments:
        by_period.setdefault(segment["period_id"], []).append(segment)

    budget = artwork["budget_per_period"]
    out_periods = []
    for period in periods:
        closed = 0
        open_usage = 0
        reserved = 0
        for segment in by_period.get(period["id"], []):
            usage = segment_usage(segment, readings.get(segment["id"], []))
            if segment["status"] == "closed":
                closed += usage
            elif segment["status"] == "open":
                open_usage += usage
            elif segment["status"] == "reserved":
                reserved += usage
        used = closed + open_usage + reserved
        out_periods.append(
            {
                "period_id": period["id"],
                "start_minute": period["start_minute"],
                "end_minute": period["end_minute"],
                "budget": budget,
                "closed_actual": closed,
                "open_charged": open_usage,
                "reserved_committed": reserved,
                "used": used,
                "remaining": budget - used,
                "over_budget": used > budget,
            }
        )
    return {
        "artwork_id": artwork_id,
        "budget_per_period": budget,
        "illuminance_unit": artwork["illuminance_unit"],
        "periods": out_periods,
    }


def _usage_by_period(conn: sqlite3.Connection, artwork_id: int) -> dict[int, int]:
    return {p["period_id"]: p["used"] for p in ledger(conn, artwork_id)["periods"]}


# ---------------------------------------------------------------------------
# reservation admission
# ---------------------------------------------------------------------------


def _split_to_periods(periods: list[sqlite3.Row], start: int, end: int) -> list[tuple[int, int, int]]:
    pieces: list[tuple[int, int, int]] = []
    cursor = start
    for period in periods:
        if cursor >= end:
            break
        if period["end_minute"] <= cursor:
            continue
        if period["start_minute"] > cursor:
            break
        piece_end = min(end, period["end_minute"])
        pieces.append((period["id"], cursor, piece_end))
        cursor = piece_end
    if cursor < end:
        raise DomainError(
            422,
            "计划区间未完全落在已登记保护期内；所有展段必须落在保护期内",
        )
    return pieces


def _admit_reservation(
    conn: sqlite3.Connection,
    artwork_id: int,
    start: int,
    end: int,
    max_illuminance: int,
    deposit_request_id: int | None = None,
    venue: str | None = None,
) -> dict:
    """Validate and write a reservation plus its split segments.

    Shared by the historical no-deposit entry (``deposit_request_id is None``)
    and by deposit-backed admission, so the exposure arithmetic, overlap rules
    and splitting order stay identical.  A deposit-backed reservation carries
    its deposit request id; historical rows keep NULL.  ``venue`` is an optional
    fixed museum used by managed artworks for case opening and transport
    planning; it stays NULL for the historical entry.
    """
    get_artwork(conn, artwork_id)
    if end <= start:
        raise DomainError(422, "计划结束必须晚于开始")

    clash = conn.execute(
        f"""SELECT * FROM segments
            WHERE artwork_id = ?
              AND status IN ({','.join('?' * len(CONFLICTING_STATUSES))})
              AND start_minute < ? AND end_minute > ?
            ORDER BY start_minute LIMIT 1""",
        (artwork_id, *CONFLICTING_STATUSES, end, start),
    ).fetchone()
    if clash is not None:
        raise DomainError(
            409,
            f"同一真品在该时段已有展段（id={clash['id']}，"
            f"{clash['start_minute']}..{clash['end_minute']}）",
        )

    periods = list_periods(conn, artwork_id)
    pieces = _split_to_periods(periods, start, end)

    usage = _usage_by_period(conn, artwork_id)
    budget = get_artwork(conn, artwork_id)["budget_per_period"]
    for period_id, piece_start, piece_end in pieces:
        need = max_illuminance * (piece_end - piece_start)
        have = usage.get(period_id, 0)
        if have + need > budget:
            period = get_period(conn, period_id)
            raise DomainError(
                409,
                "预算不足：保护期 "
                f"{period['start_minute']}..{period['end_minute']} 已用 {have}，"
                f"本展段需 {need}，上限 {budget}；整笔预约未签发",
            )

    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """INSERT INTO reservations(artwork_id, requested_start, requested_end,
                                     max_illuminance, status, created_at,
                                     deposit_request_id, venue)
           VALUES (?,?,?,?, 'active', ?, ?, ?)""",
        (artwork_id, start, end, max_illuminance, now, deposit_request_id, venue),
    )
    reservation_id = int(cur.lastrowid)
    segment_ids = []
    for period_id, piece_start, piece_end in pieces:
        seg = conn.execute(
            """INSERT INTO segments(reservation_id, artwork_id, period_id,
                                    start_minute, end_minute, max_illuminance, status)
               VALUES (?,?,?,?,?,?, 'reserved')""",
            (reservation_id, artwork_id, period_id, piece_start, piece_end, max_illuminance),
        )
        segment_ids.append(int(seg.lastrowid))
    return {
        "reservation_id": reservation_id,
        "artwork_id": artwork_id,
        "requested_start": start,
        "requested_end": end,
        "max_illuminance": max_illuminance,
        "deposit_request_id": deposit_request_id,
        "venue": venue,
        "segments": [serialize_segment(conn, get_segment(conn, sid)) for sid in segment_ids],
    }


def create_reservation(
    conn: sqlite3.Connection,
    artwork_id: int,
    start: int,
    end: int,
    max_illuminance: int,
    venue: str | None = None,
) -> dict:
    # Historical entry: no deposit, exactly the original behaviour.  ``venue``
    # is optional and changes nothing for artworks not under transport
    # management.
    return _admit_reservation(conn, artwork_id, start, end, max_illuminance, None, venue)


def _derived_reservation_status(segments: list[sqlite3.Row]) -> str:
    statuses = {s["status"] for s in segments}
    if "open" in statuses:
        return "open"
    if "reserved" in statuses:
        return "active"
    if "suspended" in statuses:
        return "suspended"
    if statuses and statuses <= {"closed"}:
        return "completed"
    if statuses == {"canceled"}:
        return "canceled"
    return "partial"


def list_reservations(conn: sqlite3.Connection, artwork_id: int) -> list[dict]:
    get_artwork(conn, artwork_id)
    rows = conn.execute(
        "SELECT * FROM reservations WHERE artwork_id = ? ORDER BY id", (artwork_id,)
    ).fetchall()
    out = []
    for row in rows:
        segments = conn.execute(
            "SELECT * FROM segments WHERE reservation_id = ? ORDER BY start_minute, id",
            (row["id"],),
        ).fetchall()
        out.append(
            {
                "id": row["id"],
                "artwork_id": row["artwork_id"],
                "requested_start": row["requested_start"],
                "requested_end": row["requested_end"],
                "max_illuminance": row["max_illuminance"],
                "status": _derived_reservation_status(segments),
                "created_at": row["created_at"],
                # NULL for historical no-deposit reservations; set for every
                # reservation created through a deposit request.
                "deposit_request_id": row["deposit_request_id"],
                # Fixed museum for opening and transport planning; NULL when
                # the reservation was never given one.
                "venue": row["venue"],
                "segments": [serialize_segment(conn, s) for s in segments],
            }
        )
    return out


# ---------------------------------------------------------------------------
# reconciliation (keep complete segments in reservation order)
# ---------------------------------------------------------------------------


def reconcile(conn: sqlite3.Connection, artwork_id: int) -> dict:
    """When confirmed actuals push commitments past budget, stop whole
    not-yet-started reservations in original reservation order.

    Greedy over reservations by id (their effective order): a reservation is
    kept only if every one of its reserved pieces fits in its own period.  If
    one period cannot take its piece, the whole reservation's not-yet-started
    pieces are suspended, and the next reservation is still tried.  Suspended
    pieces never revive automatically.  Open pieces cannot be canceled or
    faked closed; any open piece left in an over-budget period is flagged for
    manual handling.
    """
    artwork = get_artwork(conn, artwork_id)
    budget = artwork["budget_per_period"]
    segments = list_segments(conn, artwork_id)
    readings = _readings_by_segment(conn, artwork_id)

    consumed: dict[int, int] = {}
    for segment in segments:
        if segment["status"] in ("closed", "open"):
            usage = segment_usage(segment, readings.get(segment["id"], []))
            consumed[segment["period_id"]] = consumed.get(segment["period_id"], 0) + usage

    # Group still-reserved pieces by reservation, preserving reservation order.
    groups: dict[int, list[sqlite3.Row]] = {}
    for segment in segments:
        if segment["status"] == "reserved":
            groups.setdefault(segment["reservation_id"], []).append(segment)

    suspended: list[int] = []
    for reservation_id in sorted(groups):
        pieces = sorted(groups[reservation_id], key=lambda s: (s["start_minute"], s["id"]))
        trial = dict(consumed)
        fits = True
        for piece in pieces:
            need = commitment(piece)
            have = trial.get(piece["period_id"], 0)
            if have + need > budget:
                fits = False
                break
            trial[piece["period_id"]] = have + need
        if fits:
            consumed = trial
            continue
        for piece in pieces:
            conn.execute(
                "UPDATE segments SET status = 'suspended' WHERE id = ?", (piece["id"],)
            )
            suspended.append(piece["id"])

    flagged: list[int] = []
    for segment in segments:
        if segment["status"] == "open" and consumed.get(segment["period_id"], 0) > budget:
            if not segment["manual_review"]:
                conn.execute(
                    "UPDATE segments SET manual_review = 1 WHERE id = ?", (segment["id"],)
                )
            flagged.append(segment["id"])

    # Segments that just became suspended/canceled may settle a whole
    # deposit-backed reservation: enqueue its full refund inside this same
    # transaction.  This is the single hook shared by open, readings, close,
    # shorten, cancel and reading corrections (all of which call reconcile).
    refund_due = enqueue_due_refunds(conn, artwork_id)

    return {
        "suspended_segments": suspended,
        "manual_review_segments": flagged,
        "refund_due_deposit_ids": refund_due,
    }


def _reconcile(conn: sqlite3.Connection, artwork_id: int) -> dict:
    return reconcile(conn, artwork_id)


# ---------------------------------------------------------------------------
# deposit refund eligibility
# ---------------------------------------------------------------------------

# Segment states in which the paper is still committed to the case: either it
# has not started or the case is currently open.  While any such segment of a
# deposit-backed reservation exists, its deposit must not be refunded.  A
# segment settles (and stops holding the deposit) once it is closed, canceled
# or suspended — including suspensions caused by reading corrections.
ACTIVE_SEGMENT_STATUSES = ("reserved", "open")


def deposit_refund_due(conn: sqlite3.Connection, deposit_request_id: int) -> bool:
    """A full refund becomes due only when every segment of the reservation
    backed by this deposit is closed, canceled or suspended.

    Open segments can never be faked closed to reach this state, and reserved
    segments keep the deposit held.
    """
    row = conn.execute(
        "SELECT reservation_id FROM deposit_requests WHERE id = ?",
        (deposit_request_id,),
    ).fetchone()
    if row is None or row["reservation_id"] is None:
        return False
    active = conn.execute(
        f"""SELECT 1 FROM segments
            WHERE reservation_id = ?
              AND status IN ({','.join('?' * len(ACTIVE_SEGMENT_STATUSES))})
            LIMIT 1""",
        (row["reservation_id"], *ACTIVE_SEGMENT_STATUSES),
    ).fetchone()
    return active is None


def list_refund_due_deposits(conn: sqlite3.Connection, artwork_id: int | None = None) -> list[int]:
    """Deposit requests whose money is still held although every segment has
    settled.  Refund operations for these are enqueued inside the same
    transaction that changed segment state, so the obligation can never be
    lost by a crash between the segment update and the refund request.
    """
    sql = """
        SELECT d.id AS id, d.reservation_id AS reservation_id
        FROM deposit_requests d
        WHERE d.reservation_id IS NOT NULL
          AND d.status IN ('reserved', 'refund_failed')
          AND NOT EXISTS (
              SELECT 1 FROM segments s
              WHERE s.reservation_id = d.reservation_id
                AND s.status IN ('reserved', 'open')
          )
    """
    params: tuple = ()
    if artwork_id is not None:
        sql += " AND d.artwork_id = ?"
        params = (artwork_id,)
    return [row["id"] for row in conn.execute(sql, params).fetchall()]


def enqueue_due_refunds(conn: sqlite3.Connection, artwork_id: int | None = None) -> list[int]:
    """Create the single refund gateway operation for every due deposit.

    Imported lazily to avoid a circular import at module load.  At most one
    refund operation exists per deposit (unique partial index), so repeated
    suspension/cancel events — including duplicate budget suspensions — cannot
    refund the same money twice; the gateway additionally caps cumulative
    refunds per charge_id as a second line of defence.
    """
    from . import deposits

    due = list_refund_due_deposits(conn, artwork_id)
    for deposit_request_id in due:
        deposits.ensure_refund_operation(conn, deposit_request_id)
    return due


# ---------------------------------------------------------------------------
# segment lifecycle
# ---------------------------------------------------------------------------


def open_segment(
    conn: sqlite3.Connection,
    segment_id: int,
    opened_at: int,
    confirmed_by: str,
    venue: str | None = None,
) -> dict:
    segment = get_segment(conn, segment_id)
    if segment["status"] != "reserved":
        raise DomainError(
            409,
            f"展段状态为 {segment['status']}，只有尚未开始（reserved）的展段可以开柜",
        )
    if not (segment["start_minute"] <= opened_at < segment["end_minute"]):
        raise DomainError(422, "开柜时间必须落在本展段时间内")

    # Transport-management guard: a managed artwork may open a case only at the
    # reservation's fixed museum, while the paper is physically held there, and
    # never before the latest physical custody fact.  Non-managed artworks keep
    # their original behaviour (venue stays optional and ignored).
    from . import incidents, transport

    if transport.is_enrolled(conn, segment["artwork_id"]):
        incidents.ensure_not_blocked(conn, segment["artwork_id"], "开柜")
        if not venue:
            raise DomainError(422, "受管纸本开柜必须提供场馆")
        reservation = conn.execute(
            "SELECT venue FROM reservations WHERE id = ?", (segment["reservation_id"],)
        ).fetchone()
        if reservation is None or reservation["venue"] is None:
            raise DomainError(
                409,
                "该预约尚未登记固定场馆，受管纸本不能开柜；请先补登场馆",
            )
        if venue != reservation["venue"]:
            raise DomainError(
                409,
                f"开柜场馆 {venue} 与预约场馆 {reservation['venue']} 不符，不能开柜",
            )
        custody = transport.current_custody(conn, segment["artwork_id"])
        if custody["museum"] != venue:
            raise DomainError(
                409,
                f"纸本当前由 {custody['museum']} 保管，不能在 {venue} 开柜",
            )
        if opened_at < custody["as_of_minute"]:
            raise DomainError(422, "开柜分钟不得早于最近的实际保管记录")

    # Deposit guard: a case may open only while its whole-reservation deposit
    # is actually held.  A refund that is in flight, failed (money may already
    # be moving back) or completed forbids opening — money returned and an
    # openable case must never coexist.  Historical reservations have no
    # deposit row and keep their original behaviour.
    reservation = conn.execute(
        "SELECT deposit_request_id FROM reservations WHERE id = ?",
        (segment["reservation_id"],),
    ).fetchone()
    if reservation is not None and reservation["deposit_request_id"] is not None:
        deposit = conn.execute(
            "SELECT status FROM deposit_requests WHERE id = ?",
            (reservation["deposit_request_id"],),
        ).fetchone()
        if deposit is None or deposit["status"] != "reserved":
            raise DomainError(
                409,
                f"该预约的押金未处于持有状态（押金请求 {reservation['deposit_request_id']} "
                f"状态为 {deposit['status'] if deposit is not None else 'missing'}），不能开柜",
            )
    artwork = get_artwork(conn, segment["artwork_id"])
    usage = _usage_by_period(conn, segment["artwork_id"])
    if usage.get(segment["period_id"], 0) > artwork["budget_per_period"]:
        raise DomainError(
            409,
            "该保护期实际与承诺余额已超预算，展段不能开柜；请先按原预约顺序停展或人工处理",
        )
    separate = conn.execute(
        "SELECT * FROM segments WHERE artwork_id = ? AND status = 'open' AND id <> ? LIMIT 1",
        (segment["artwork_id"], segment_id),
    ).fetchone()
    if separate is not None:
        raise DomainError(
            409,
            f"同一真品已有开柜未闭柜的展段（id={separate['id']}），不能同时承诺两个展段",
        )
    conn.execute(
        """UPDATE segments
           SET status = 'open', open_minute = ?, opened_by = ?
           WHERE id = ?""",
        (opened_at, confirmed_by, segment_id),
    )
    _reconcile(conn, segment["artwork_id"])
    return serialize_segment(conn, get_segment(conn, segment_id))


def _validate_reading_window(segment: sqlite3.Row, start: int, end: int) -> None:
    if segment["status"] not in ("open", "closed"):
        raise DomainError(409, "只有已开柜或已闭柜的展段可以录入/更正实际照度")
    if end <= start:
        raise DomainError(422, "读数结束必须晚于开始")
    if start < segment["start_minute"]:
        raise DomainError(422, "读数早于展段开始，超出展段")
    if segment["status"] == "open":
        if start < segment["open_minute"]:
            raise DomainError(422, "读数早于开柜时间")
        if end > segment["end_minute"]:
            raise DomainError(422, "读数超出展段范围")
    else:
        limit = segment["close_minute"]
        if end > limit:
            raise DomainError(422, "读数超出闭柜时间，超出展段的数据不予接受")
        if start < segment["open_minute"]:
            raise DomainError(422, "读数早于开柜时间")


def _check_overlap(
    conn: sqlite3.Connection, segment_id: int, start: int, end: int, exclude_id: int | None
) -> None:
    rows = conn.execute(
        "SELECT * FROM readings WHERE segment_id = ? AND id IS NOT ?", (segment_id, exclude_id)
    ).fetchall()
    for row in rows:
        if start < row["end_minute"] and end > row["start_minute"]:
            raise DomainError(409, "读数区间与其他读数重叠")


def add_reading(
    conn: sqlite3.Connection,
    segment_id: int,
    reading_key: str,
    start: int,
    end: int,
    illuminance: int,
    confirmed_by: str,
) -> dict:
    segment = get_segment(conn, segment_id)
    _validate_reading_window(segment, start, end)
    if illuminance < 0:
        raise DomainError(422, "照度不能为负")
    existing = conn.execute(
        "SELECT id FROM readings WHERE segment_id = ? AND reading_key = ?",
        (segment_id, reading_key),
    ).fetchone()
    if existing is not None:
        raise DomainError(409, "该读数键已存在；更正请使用替换接口")
    _check_overlap(conn, segment_id, start, end, None)
    cur = conn.execute(
        """INSERT INTO readings(segment_id, reading_key, start_minute, end_minute,
                                illuminance, revision, confirmed_by)
           VALUES (?,?,?,?,?,1,?)""",
        (segment_id, reading_key, start, end, illuminance, confirmed_by),
    )
    _reconcile(conn, segment["artwork_id"])
    return serialize_reading(conn.execute("SELECT * FROM readings WHERE id = ?", (cur.lastrowid,)).fetchone())


def replace_reading(
    conn: sqlite3.Connection,
    segment_id: int,
    reading_key: str,
    start: int,
    end: int,
    illuminance: int,
    confirmed_by: str,
) -> dict:
    segment = get_segment(conn, segment_id)
    existing = conn.execute(
        "SELECT * FROM readings WHERE segment_id = ? AND reading_key = ?",
        (segment_id, reading_key),
    ).fetchone()
    if existing is None:
        raise DomainError(404, "读数不存在")
    _validate_reading_window(segment, start, end)
    if illuminance < 0:
        raise DomainError(422, "照度不能为负")
    _check_overlap(conn, segment_id, start, end, existing["id"])
    conn.execute(
        """UPDATE readings
           SET start_minute = ?, end_minute = ?, illuminance = ?,
               revision = revision + 1, confirmed_by = ?
           WHERE id = ?""",
        (start, end, illuminance, confirmed_by, existing["id"]),
    )
    _reconcile(conn, segment["artwork_id"])
    return serialize_reading(conn.execute("SELECT * FROM readings WHERE id = ?", (existing["id"],)).fetchone())


def close_segment(conn: sqlite3.Connection, segment_id: int, closed_at: int, confirmed_by: str) -> dict:
    segment = get_segment(conn, segment_id)
    if segment["status"] != "open":
        raise DomainError(409, "只有已开柜的展段可以闭柜核销")
    if closed_at <= segment["start_minute"]:
        raise DomainError(422, "闭柜时间必须晚于展段开始")
    if closed_at > segment["end_minute"]:
        raise DomainError(422, "闭柜时间超出展段，超出展段的数据不予接受")
    if closed_at < segment["open_minute"]:
        raise DomainError(422, "闭柜时间不能早于开柜时间")
    late = conn.execute(
        "SELECT * FROM readings WHERE segment_id = ? AND end_minute > ? LIMIT 1",
        (segment_id, closed_at),
    ).fetchone()
    if late is not None:
        raise DomainError(409, "存在超出闭柜时间的读数，不能核销")
    conn.execute(
        """UPDATE segments
           SET status = 'closed', close_minute = ?, closed_by = ?
           WHERE id = ?""",
        (closed_at, confirmed_by, segment_id),
    )
    _reconcile(conn, segment["artwork_id"])
    return serialize_segment(conn, get_segment(conn, segment_id))


def shorten_segment(conn: sqlite3.Connection, segment_id: int, new_end: int) -> dict:
    segment = get_segment(conn, segment_id)
    if segment["status"] == "open":
        raise DomainError(409, "已开柜的展段不能缩短或取消，须人工处理")
    if segment["status"] != "reserved":
        raise DomainError(409, "只有尚未开始的展段可以缩短")
    if new_end <= segment["start_minute"]:
        raise DomainError(422, "缩短后的结束时间必须晚于开始时间")
    if new_end > segment["end_minute"]:
        raise DomainError(422, "缩短只能提前结束时间")
    conn.execute("UPDATE segments SET end_minute = ? WHERE id = ?", (new_end, segment_id))
    _reconcile(conn, segment["artwork_id"])
    return serialize_segment(conn, get_segment(conn, segment_id))


def cancel_segment(conn: sqlite3.Connection, segment_id: int) -> dict:
    segment = get_segment(conn, segment_id)
    if segment["status"] == "open":
        raise DomainError(409, "已开柜的展段不能取消，也不能在系统里假装关闭，须标待人工处理")
    if segment["status"] != "reserved":
        raise DomainError(409, "只有尚未开始的展段可以取消")
    conn.execute("UPDATE segments SET status = 'canceled' WHERE id = ?", (segment_id,))
    _reconcile(conn, segment["artwork_id"])
    return serialize_segment(conn, get_segment(conn, segment_id))


# ---------------------------------------------------------------------------
# serialization
# ---------------------------------------------------------------------------


def serialize_reading(row: sqlite3.Row) -> dict:
    return dict(row)


def serialize_segment(conn: sqlite3.Connection, segment: sqlite3.Row) -> dict:
    readings = list_readings(conn, segment["id"])
    data: dict[str, Any] = dict(segment)
    data["manual_review"] = bool(segment["manual_review"])
    data["commitment"] = commitment(segment)
    data["readings"] = [serialize_reading(r) for r in readings]
    reservation = conn.execute(
        "SELECT venue FROM reservations WHERE id = ?", (segment["reservation_id"],)
    ).fetchone()
    data["venue"] = reservation["venue"] if reservation is not None else None
    if segment["status"] == "closed":
        data["actual_exposure"] = closed_actual(segment, readings)
    elif segment["status"] == "open":
        data["measured_exposure"] = measured_exposure(readings)
        data["charged_exposure"] = segment_usage(segment, readings)
    return data
