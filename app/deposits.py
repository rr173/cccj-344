"""Deposit-backed reservations: orchestration over SQLite and the payment gateway.

Money facts and reservation facts must always correspond.  The design keeps
those facts aligned with two rules:

1. **The gateway is never called inside a database transaction.**  Network
   calls happen between short SQLite transactions, so a slow or blocked
   gateway never holds the database write lock and other artworks keep
   admitting/reserving normally.
2. **Every local state transition is a short, idempotent transaction.**  Each
   gateway operation is stored locally with its idempotency key; timeouts and
   5xx are recorded as "unknown", never as failure, and a later GET (the
   authority on terminal state) reconciles it.  Re-running any step converges
   to the same outcome.

Lifecycle of a deposit request::

    charging        charge posted / pending / unknown
      ├─ succeeded  -> reserved (one reservation, segments admitted)
      │                ... segments close / cancel / suspend ...
      │                -> refunding -> refunded   (or refund_failed -> retry)
      └─ failed     -> payment_failed (no reservation, no money held)

A charge that succeeds but whose reservation can no longer be admitted turns
straight into a full refund; no exposure quota is held without a reservation
and no money is ever kept without one.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from .errors import DomainError
from .gateway import GatewayConflict, GatewayUnavailable, PaymentGateway
from . import service

# Process-wide pump guard: explicit syncs, callbacks and request submissions
# racing in the same process run one driver at a time.  Cross-process safety
# comes from the idempotent keys and short transactions themselves.
_pump_lock = threading.Lock()

_PUMP_STEPS = 25

def _unposted_operations(
    conn: sqlite3.Connection, deposit_request_id: int | None = None
) -> list[sqlite3.Row]:
    """Operations persisted locally but never POSTed (no gateway operation id
    yet).  These are exactly the obligations a just-committed transaction may
    have created, e.g. a refund enqueued by closing/canceling/suspending."""
    sql = "SELECT * FROM gateway_operations WHERE operation_id IS NULL"
    params: list = []
    if deposit_request_id is not None:
        sql += " AND deposit_request_id = ?"
        params.append(deposit_request_id)
    sql += " ORDER BY id"
    return conn.execute(sql, params).fetchall()



def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# lookups / serialization
# ---------------------------------------------------------------------------


def get_deposit_request(conn: sqlite3.Connection, deposit_request_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM deposit_requests WHERE id = ?", (deposit_request_id,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "押金请求不存在")
    return row


def get_deposit_request_by_key(conn: sqlite3.Connection, request_key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM deposit_requests WHERE request_key = ?", (request_key,)
    ).fetchone()


def list_deposit_requests(
    conn: sqlite3.Connection, artwork_id: int | None = None
) -> list[sqlite3.Row]:
    if artwork_id is None:
        return conn.execute("SELECT * FROM deposit_requests ORDER BY id").fetchall()
    return conn.execute(
        "SELECT * FROM deposit_requests WHERE artwork_id = ? ORDER BY id", (artwork_id,)
    ).fetchall()


def list_operations(conn: sqlite3.Connection, deposit_request_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM gateway_operations WHERE deposit_request_id = ? ORDER BY id",
        (deposit_request_id,),
    ).fetchall()


def serialize_operation(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "operation_key": row["operation_key"],
        "kind": row["kind"],
        "amount": row["amount"],
        "operation_id": row["operation_id"],
        "charge_id": row["charge_id"],
        "status": row["status"],
        "last_error": row["last_error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def serialize_deposit_request(
    conn: sqlite3.Connection, row: sqlite3.Row, *, include_reservation: bool = True
) -> dict[str, Any]:
    data = {
        "id": row["id"],
        "request_key": row["request_key"],
        "artwork_id": row["artwork_id"],
        "requested_start": row["requested_start"],
        "requested_end": row["requested_end"],
        "max_illuminance": row["max_illuminance"],
        "deposit_amount": row["deposit_amount"],
        "status": row["status"],
        "venue": row["venue"],
        "charge_operation_id": row["charge_operation_id"],
        "charge_id": row["charge_id"],
        "reservation_id": row["reservation_id"],
        "refund_operation_id": row["refund_operation_id"],
        "last_error": row["last_error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "operations": [serialize_operation(o) for o in list_operations(conn, row["id"])],
    }
    if include_reservation and row["reservation_id"] is not None:
        reservation = conn.execute(
            "SELECT * FROM reservations WHERE id = ?", (row["reservation_id"],)
        ).fetchone()
        if reservation is not None:
            segments = conn.execute(
                "SELECT * FROM segments WHERE reservation_id = ? ORDER BY start_minute, id",
                (reservation["id"],),
            ).fetchall()
            data["reservation"] = {
                "id": reservation["id"],
                "status": service._derived_reservation_status(segments),
                "segments": [service.serialize_segment(conn, s) for s in segments],
            }
    return data


# ---------------------------------------------------------------------------
# request registration (idempotent on request_key)
# ---------------------------------------------------------------------------


def register_or_get(
    conn: sqlite3.Connection,
    *,
    request_key: str,
    artwork_id: int,
    start: int,
    end: int,
    max_illuminance: int,
    deposit_amount: int,
    venue: str | None = None,
) -> tuple[sqlite3.Row, bool]:
    """Insert a deposit request and its charge operation, or return the
    existing one.  Same key + same parameters is idempotent; a reused key with
    conflicting parameters is rejected (the gateway's 409 gives the same
    guarantee at its layer).

    Concurrent first-submissions with the same key are serialised by the
    UNIQUE(request_key) index: the losing transaction hits an IntegrityError,
    rolls back, and re-reads the winner's row rather than failing.
    """
    service.get_artwork(conn, artwork_id)
    if end <= start:
        raise DomainError(422, "计划结束必须晚于开始")
    if deposit_amount <= 0:
        raise DomainError(422, "押金必须为正整数")

    existing = get_deposit_request_by_key(conn, request_key)
    if existing is not None:
        return _match_or_conflict(existing, request_key, artwork_id, start, end,
                                  max_illuminance, deposit_amount, venue), False

    now = _now()
    try:
        cur = conn.execute(
            """INSERT INTO deposit_requests(request_key, artwork_id, requested_start,
                                            requested_end, max_illuminance, deposit_amount,
                                            status, created_at, updated_at, venue)
               VALUES (?,?,?,?,?,?,'charging',?,?,?)""",
            (request_key, artwork_id, start, end, max_illuminance, deposit_amount, now, now, venue),
        )
    except sqlite3.IntegrityError as exc:
        # Lost the race to create this request_key.  The current transaction is
        # unusable after the constraint error; signal the caller to retry the
        # read in a fresh transaction.
        raise _RequestKeyRace(request_key) from exc

    deposit_request_id = int(cur.lastrowid)
    conn.execute(
        """INSERT INTO gateway_operations(operation_key, kind, amount, status,
                                          deposit_request_id, created_at, updated_at)
           VALUES (?, 'charge', ?, 'pending', ?, ?, ?)""",
        (
            f"charge:{request_key}",
            deposit_amount,
            deposit_request_id,
            now,
            now,
        ),
    )
    return get_deposit_request(conn, deposit_request_id), True


class _RequestKeyRace(Exception):
    """Internal: a concurrent insert won the request_key uniqueness race."""

    def __init__(self, request_key: str):
        super().__init__(request_key)
        self.request_key = request_key


def _match_or_conflict(
    existing: sqlite3.Row,
    request_key: str,
    artwork_id: int,
    start: int,
    end: int,
    max_illuminance: int,
    deposit_amount: int,
    venue: str | None = None,
) -> sqlite3.Row:
    mismatch = (
        existing["artwork_id"] != artwork_id
        or existing["requested_start"] != start
        or existing["requested_end"] != end
        or existing["max_illuminance"] != max_illuminance
        or existing["deposit_amount"] != deposit_amount
        or existing["venue"] != venue
    )
    if mismatch:
        raise DomainError(
            409,
            f"请求号 {request_key} 已存在但参数不同；请求号重复且参数冲突将被拒绝",
        )
    return existing


# ---------------------------------------------------------------------------
# local operation records
# ---------------------------------------------------------------------------


def _touch(conn: sqlite3.Connection, gateway_pk: int, **fields) -> None:
    fields["updated_at"] = _now()
    assignments = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE gateway_operations SET {assignments} WHERE id = ?",
        (*fields.values(), gateway_pk),
    )
    conn.execute(
        "UPDATE deposit_requests SET updated_at = ? WHERE id = "
        "(SELECT deposit_request_id FROM gateway_operations WHERE id = ?)",
        (fields["updated_at"], gateway_pk),
    )


def ensure_refund_operation(conn: sqlite3.Connection, deposit_request_id: int) -> int | None:
    """Create the next refund attempt for a due deposit, unless one is already
    in flight or one has succeeded.

    The partial unique index guarantees one live refund per deposit; failed
    attempts remain on record and each retry gets a fresh idempotency key.
    """
    deposit = get_deposit_request(conn, deposit_request_id)
    if deposit["charge_id"] is None:
        return None
    live = conn.execute(
        """SELECT * FROM gateway_operations
           WHERE deposit_request_id = ? AND kind = 'refund'
             AND status NOT IN ('succeeded', 'failed')
           ORDER BY id LIMIT 1""",
        (deposit_request_id,),
    ).fetchone()
    if live is not None:
        return int(live["id"])
    succeeded = conn.execute(
        """SELECT 1 FROM gateway_operations
           WHERE deposit_request_id = ? AND kind = 'refund' AND status = 'succeeded'
           LIMIT 1""",
        (deposit_request_id,),
    ).fetchone()
    if succeeded is not None:
        return None

    attempt = (
        conn.execute(
            "SELECT COUNT(*) AS n FROM gateway_operations WHERE deposit_request_id = ? AND kind = 'refund'",
            (deposit_request_id,),
        ).fetchone()["n"]
        + 1
    )
    now = _now()
    cur = conn.execute(
        """INSERT INTO gateway_operations(operation_key, kind, amount, status,
                                          charge_id, deposit_request_id,
                                          created_at, updated_at)
           VALUES (?, 'refund', ?, 'pending', ?, ?, ?, ?)""",
        (
            f"refund:{deposit['request_key']}:{attempt}",
            deposit["deposit_amount"],
            deposit["charge_id"],
            deposit_request_id,
            now,
            now,
        ),
    )
    conn.execute(
        "UPDATE deposit_requests SET status = 'refunding', updated_at = ? WHERE id = ?",
        (now, deposit_request_id),
    )
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# driver: one gateway call per step, all persistence in short transactions
# ---------------------------------------------------------------------------


def _next_unsettled_operation(
    conn: sqlite3.Connection, deposit_request_id: int | None
) -> sqlite3.Row | None:
    sql = """SELECT * FROM gateway_operations
             WHERE status IN ('pending', 'submitted', 'unknown')"""
    params: list = []
    if deposit_request_id is not None:
        sql += " AND deposit_request_id = ?"
        params.append(deposit_request_id)
    sql += " ORDER BY id LIMIT 1"
    return conn.execute(sql, params).fetchone()


def _post_operation(database, gateway: PaymentGateway, row: sqlite3.Row) -> bool:
    """Make one idempotent POST outside any transaction. Returns True if real
    progress was made, False if the gateway result stays unknown and the pump
    should stop rather than spin."""
    try:
        if row["kind"] == "charge":
            operation_id = gateway.create_charge(row["operation_key"], row["amount"])
        else:
            operation_id = gateway.create_refund(
                row["operation_key"], row["charge_id"], row["amount"]
            )
    except GatewayConflict as exc:
        # Deterministic keys make this unexpected; record and stop. A later
        # manual/sync inspection decides; no money fact is assumed.
        conn = database.connect()
        try:
            with service.transaction(conn):
                _touch(conn, row["id"], status="unknown", last_error=f"网关409冲突：{exc}")
        finally:
            conn.close()
        return False
    except GatewayUnavailable as exc:
        conn = database.connect()
        try:
            with service.transaction(conn):
                if exc.operation_id:
                    _touch(
                        conn,
                        row["id"],
                        status="submitted",
                        operation_id=exc.operation_id,
                        last_error=str(exc),
                    )
                    progressed = True
                else:
                    _touch(conn, row["id"], last_error=str(exc))  # stays pending
                    progressed = False
        finally:
            conn.close()
        return progressed

    conn = database.connect()
    try:
        with service.transaction(conn):
            _touch(conn, row["id"], status="submitted", operation_id=operation_id, last_error=None)
    finally:
        conn.close()
    return True


def _apply_gateway_result(
    conn: sqlite3.Connection, gateway_op_row: sqlite3.Row, remote
) -> None:
    """Persist an authoritative GET result and move the deposit request on.

    Runs inside the caller's short transaction together with any reservation
    admission or refund state change, so money and reservation facts commit
    atomically.
    """
    if remote.status not in ("pending", "succeeded", "failed"):
        raise DomainError(502, f"网关返回未知状态：{remote.status}")

    deposit = get_deposit_request(conn, gateway_op_row["deposit_request_id"])

    if remote.status == "pending":
        _touch(conn, gateway_op_row["id"], status="submitted", last_error=None)
        return

    if gateway_op_row["kind"] == "charge":
        if remote.status == "failed":
            _touch(conn, gateway_op_row["id"], status="failed", last_error=None)
            if deposit["status"] == "charging":
                # Definite failure: no money held, no quota ever reserved.
                conn.execute(
                    "UPDATE deposit_requests SET status = 'payment_failed', updated_at = ? WHERE id = ?",
                    (_now(), deposit["id"]),
                )
            return

        # succeeded charge
        charge_id = remote.charge_id
        if not charge_id:
            raise DomainError(502, "网关收款成功但未返回 charge_id")
        _touch(
            conn,
            gateway_op_row["id"],
            status="succeeded",
            charge_id=charge_id,
            last_error=None,
        )
        if deposit["status"] != "charging":
            return  # admission/refund already handled by an earlier sync
        conn.execute(
            """UPDATE deposit_requests
               SET status = 'reserved', charge_id = ?,
                   charge_operation_id = ?, updated_at = ?
               WHERE id = ?""",
            (charge_id, remote.operation_id, _now(), deposit["id"]),
        )
        try:
            admitted = service._admit_reservation(
                conn,
                deposit["artwork_id"],
                deposit["requested_start"],
                deposit["requested_end"],
                deposit["max_illuminance"],
                deposit_request_id=deposit["id"],
                venue=deposit["venue"],
            )
        except DomainError as exc:
            # Money is in but the quota is gone: hold nothing, refund in full.
            conn.execute(
                """UPDATE deposit_requests
                   SET status = 'refunding', last_error = ?, updated_at = ?
                   WHERE id = ?""",
                (f"收款成功但预约未能签发：{exc.message}", _now(), deposit["id"]),
            )
            ensure_refund_operation(conn, deposit["id"])
            return
        conn.execute(
            "UPDATE deposit_requests SET reservation_id = ?, updated_at = ? WHERE id = ?",
            (admitted["reservation_id"], _now(), deposit["id"]),
        )
        return

    # refund operation
    if remote.status == "succeeded":
        _touch(conn, gateway_op_row["id"], status="succeeded", last_error=None)
        conn.execute(
            """UPDATE deposit_requests
               SET status = 'refunded', refund_operation_id = ?,
                   last_error = NULL, updated_at = ?
               WHERE id = ?""",
            (remote.operation_id, _now(), deposit["id"]),
        )
    else:  # failed refund: obligation stands; next sync opens a fresh attempt
        _touch(conn, gateway_op_row["id"], status="failed", last_error="网关退款失败")
        conn.execute(
            "UPDATE deposit_requests SET status = 'refund_failed', updated_at = ? WHERE id = ?",
            (_now(), deposit["id"]),
        )


def _refresh_operation(database, gateway: PaymentGateway, row: sqlite3.Row) -> bool:
    try:
        remote = gateway.get_operation(row["operation_id"])
    except GatewayUnavailable as exc:
        conn = database.connect()
        try:
            with service.transaction(conn):
                _touch(conn, row["id"], status="unknown", last_error=str(exc))
        finally:
            conn.close()
        return False

    conn = database.connect()
    try:
        with service.transaction(conn):
            _apply_gateway_result(conn, row, remote)
    finally:
        conn.close()
    return True


def _step(database, gateway: PaymentGateway, operation_pk: int) -> bool:
    conn = database.connect()
    try:
        row = conn.execute(
            "SELECT * FROM gateway_operations WHERE id = ?", (operation_pk,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return False
    if row["operation_id"] is None:
        return _post_operation(database, gateway, row)
    return _refresh_operation(database, gateway, row)


def drive_unposted(database, gateway: PaymentGateway) -> dict[str, Any]:
    """Post-commit hook for ordinary write requests: fully drive the gateway
    operations that this request just created (in practice, the refund
    obligation enqueued by closing/canceling/suspending) until they reach a
    terminal state or the gateway blocks.  Operations that were already
    submitted/unknown before this request are left to the explicit sync
    endpoints, so a troubled gateway on an unrelated artwork cannot make this
    request wait.
    """
    if not _pump_lock.acquire(blocking=False):
        return {"ran": False, "reason": "another sync is already running"}
    try:
        conn = database.connect()
        try:
            fresh = _unposted_operations(conn)
            target_ids = {row["id"] for row in fresh}
        finally:
            conn.close()

        steps = 0
        # First POST every freshly enqueued operation ...
        for row in fresh:
            if steps >= _PUMP_STEPS:
                break
            steps += 1
            _step(database, gateway, row["id"])

        # ... then reconcile exactly those operations via authoritative GETs,
        # so a normal close/cancel ends with a confirmed refunded state rather
        # than a half-driven "submitted" one.
        for target_id in list(target_ids):
            if steps >= _PUMP_STEPS:
                break
            conn = database.connect()
            try:
                row = conn.execute(
                    "SELECT * FROM gateway_operations WHERE id = ?", (target_id,)
                ).fetchone()
            finally:
                conn.close()
            if row is None or row["status"] in ("succeeded", "failed"):
                continue
            steps += 1
            if not _step(database, gateway, target_id):
                break
        return {"ran": True, "steps": steps, "fresh": len(target_ids)}
    finally:
        _pump_lock.release()


def reconcile_submitted(database, gateway: PaymentGateway, deposit_request_id: int) -> bool:
    """Best-effort, non-blocking reconciliation for read endpoints: reconcile
    already-submitted operations via the authoritative GET, but never open a
    fresh POST (which could block on an unreachable gateway).  A timeout/5xx
    simply leaves the stored state untouched and the read still returns.
    """
    if not _pump_lock.acquire(blocking=False):
        return False
    try:
        conn = database.connect()
        try:
            row = conn.execute(
                """SELECT * FROM gateway_operations
                   WHERE deposit_request_id = ?
                     AND operation_id IS NOT NULL
                     AND status IN ('submitted', 'unknown')
                   ORDER BY id LIMIT 1""",
                (deposit_request_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return False
        return _refresh_operation(database, gateway, row)
    finally:
        _pump_lock.release()


def drive(database, gateway: PaymentGateway, *, deposit_request_id: int | None = None,
          max_steps: int = _PUMP_STEPS) -> dict[str, Any]:
    """Advance every unsettled gateway operation until settled or blocked.

    Repeated calls converge: idempotent POST keys, authoritative GETs and
    single-shot local transitions make restarts, client retries and
    duplicate/out-of-order callbacks safe.
    """
    if not _pump_lock.acquire(blocking=False):
        return {"ran": False, "reason": "another sync is already running"}

    steps = 0
    try:
        # Crash-safety net: any deposit whose segments all settled must have a
        # live refund operation, even if the enclosing request died early.
        conn = database.connect()
        try:
            with service.transaction(conn):
                service.enqueue_due_refunds(conn, None)
        finally:
            conn.close()

        progressed_any = False
        while steps < max_steps:
            conn = database.connect()
            try:
                row = _next_unsettled_operation(conn, deposit_request_id)
            finally:
                conn.close()
            if row is None:
                break
            steps += 1
            if not _step(database, gateway, row["id"]):
                break
            progressed_any = True
        return {"ran": True, "steps": steps, "progressed": progressed_any}
    finally:
        _pump_lock.release()


# ---------------------------------------------------------------------------
# top-level entry points used by the HTTP layer
# ---------------------------------------------------------------------------


def submit_deposit(
    database,
    gateway: PaymentGateway,
    *,
    request_key: str,
    artwork_id: int,
    start: int,
    end: int,
    max_illuminance: int,
    deposit_amount: int,
    venue: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Register (or return the idempotent twin of) a deposit request and try
    to advance it immediately.  Never raises on gateway trouble: the caller
    reports ``processing`` and the sync endpoint / callback finishes it."""
    for attempt in range(3):
        conn = database.connect()
        try:
            try:
                with service.transaction(conn):
                    row, created = register_or_get(
                        conn,
                        request_key=request_key,
                        artwork_id=artwork_id,
                        start=start,
                        end=end,
                        max_illuminance=max_illuminance,
                        deposit_amount=deposit_amount,
                        venue=venue,
                    )
                    snapshot = serialize_deposit_request(conn, row)
            except _RequestKeyRace:
                # Another concurrent submission won the unique-key race;
                # retry and return its row instead.
                continue
        finally:
            conn.close()
        break
    else:  # pragma: no cover - bounded retries exhausted
        raise DomainError(503, "押金请求并发冲突，重试后仍未完成登记")

    drive(database, gateway, deposit_request_id=snapshot["id"])

    conn = database.connect()
    try:
        row = get_deposit_request(conn, snapshot["id"])
        return serialize_deposit_request(conn, row), created
    finally:
        conn.close()


def sync_one(database, gateway: PaymentGateway, deposit_request_id: int) -> dict[str, Any]:
    conn = database.connect()
    try:
        row = get_deposit_request(conn, deposit_request_id)
        before = serialize_deposit_request(conn, row)
    finally:
        conn.close()
    outcome = drive(database, gateway, deposit_request_id=deposit_request_id)
    conn = database.connect()
    try:
        row = get_deposit_request(conn, deposit_request_id)
        after = serialize_deposit_request(conn, row)
    finally:
        conn.close()
    outcome["before_status"] = before["status"]
    outcome["after_status"] = after["status"]
    outcome["deposit_request"] = after
    return outcome


def handle_callback(database, gateway: PaymentGateway, operation_id: str) -> dict[str, Any]:
    """Callbacks carry only an operation id and may be duplicated, reordered or
    lost.  A locally-known id reconciles through the authoritative GET.  When
    the id is not stored locally yet (the original reply was lost before we
    saw it), a full drive re-posts the idempotent key and recovers the same
    gateway operation; an id that matches nothing locally is acknowledged but
    changes nothing."""
    conn = database.connect()
    try:
        row = conn.execute(
            "SELECT * FROM gateway_operations WHERE operation_id = ? LIMIT 1",
            (operation_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is not None:
        drive(database, gateway, deposit_request_id=row["deposit_request_id"])
        return {"accepted": True, "known": True, "operation_id": operation_id}

    # Possibly a reply-loss case: a pending local operation corresponds to this
    # gateway-side operation.  Re-driving re-posts the same key and the gateway
    # returns the identical operation id.
    conn = database.connect()
    try:
        pending = conn.execute(
            "SELECT deposit_request_id FROM gateway_operations "
            "WHERE operation_id IS NULL ORDER BY id LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    if pending is not None:
        drive(database, gateway, deposit_request_id=pending["deposit_request_id"])
        conn = database.connect()
        try:
            now_known = conn.execute(
                "SELECT 1 FROM gateway_operations WHERE operation_id = ? LIMIT 1",
                (operation_id,),
            ).fetchone()
        finally:
            conn.close()
        if now_known is not None:
            return {"accepted": True, "known": True, "operation_id": operation_id}
    return {"accepted": True, "known": False, "operation_id": operation_id}
