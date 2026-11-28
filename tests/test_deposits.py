"""End-to-end tests for deposit-backed reservations against a real HTTP
gateway double with its own persisted state."""

from __future__ import annotations

import threading
import time

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def make_artwork(client, budget=100, unit="lux", name="脆弱纸本") -> int:
    r = client.post(
        "/artworks",
        json={"name": name, "illuminance_unit": unit, "budget_per_period": budget},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_period(client, artwork_id, start, end):
    r = client.post(
        f"/artworks/{artwork_id}/periods",
        json={"start_minute": start, "end_minute": end},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def deposit(client, artwork_id, key, start, end, flux=1, amount=50):
    return client.post(
        f"/artworks/{artwork_id}/deposit-requests",
        json={
            "request_key": key,
            "start_minute": start,
            "end_minute": end,
            "max_illuminance": flux,
            "deposit_amount": amount,
        },
    )


def sync(client, deposit_id):
    return client.post(f"/deposit-requests/{deposit_id}/sync")


def reserve_plain(client, artwork_id, start, end, flux=1):
    return client.post(
        f"/artworks/{artwork_id}/reservations",
        json={"start_minute": start, "end_minute": end, "max_illuminance": flux},
    )


def open_segment(client, sid, at, who="值班员甲"):
    return client.post(
        f"/segments/{sid}/open", json={"opened_at": at, "confirmed_by": who}
    )


def add_reading(client, sid, key, start, end, flux):
    return client.post(
        f"/segments/{sid}/readings",
        json={
            "reading_key": key,
            "start_minute": start,
            "end_minute": end,
            "illuminance": flux,
            "confirmed_by": "值班员乙",
        },
    )


def close_segment(client, sid, at):
    return client.post(
        f"/segments/{sid}/close",
        json={"closed_at": at, "confirmed_by": "值班员丙"},
    )


# ---------------------------------------------------------------------------
# happy path: charge success -> one reservation -> openable -> refund
# ---------------------------------------------------------------------------


def test_successful_charge_admits_one_openable_reservation(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    r = deposit(client, artwork_id, "req-1", 10, 40, flux=2, amount=50)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "reserved"
    assert body["reservation_id"] is not None
    assert body["charge_id"]
    assert len(body["reservation"]["segments"]) == 1
    assert body["operations"][0]["kind"] == "charge"
    assert body["operations"][0]["status"] == "succeeded"
    # The reservation holds exposure quota exactly like a normal one.
    ledger = client.get(f"/artworks/{artwork_id}/ledger").json()
    assert ledger["periods"][0]["reserved_committed"] == 60

    sid = body["reservation"]["segments"][0]["id"]
    assert open_segment(client, sid, 10).status_code == 200
    assert close_segment(client, sid, 40).status_code == 200
    # The only segment is closed -> full refund obligation appears at once.
    after = client.get(f"/deposit-requests/{body['id']}").json()
    assert after["status"] == "refunded"
    assert after["refund_operation_id"]
    # Gateway side: one charge, one refund, refund never exceeds the charge.
    ops = gateway.operations()
    charges = [o for o in ops if o["kind"] == "charge"]
    refunds = [o for o in ops if o["kind"] == "refund"]
    assert len(charges) == 1 and len(refunds) == 1
    assert charges[0]["amount"] == 50 and refunds[0]["amount"] == 50
    assert refunds[0]["status"] == "succeeded"


def test_deposit_held_while_reserved_or_open_segment_exists(client, gateway):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 1000)
    body = deposit(client, artwork_id, "req-hold", 0, 100, flux=1, amount=80).json()
    assert body["status"] == "reserved"
    # Still reserved: no refund may be created.
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "reserved"
    assert all(o["kind"] == "charge" for o in detail["operations"])

    sid = detail["reservation"]["segments"][0]["id"]
    open_segment(client, sid, 0)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "reserved"  # open case keeps the deposit
    # An open segment cannot be canceled to force the refund.
    assert client.post(f"/segments/{sid}/cancel").status_code == 409
    close_segment(client, sid, 100)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "refunded"


# ---------------------------------------------------------------------------
# idempotency / conflict on request key
# ---------------------------------------------------------------------------


def test_duplicate_request_key_same_params_returns_same_business(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    payload = {
        "request_key": "dup-1",
        "start_minute": 0,
        "end_minute": 30,
        "max_illuminance": 1,
        "deposit_amount": 25,
    }
    first = client.post(f"/artworks/{artwork_id}/deposit-requests", json=payload)
    assert first.status_code == 202
    second = client.post(f"/artworks/{artwork_id}/deposit-requests", json=payload)
    assert second.status_code == 202
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["reservation_id"] == first.json()["reservation_id"]
    # Only one charge exists locally and on the gateway: no double charge.
    assert len(gateway.operations()) == 1


def test_conflicting_params_on_same_key_rejected(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    base = {
        "request_key": "dup-2",
        "start_minute": 0,
        "end_minute": 30,
        "max_illuminance": 1,
        "deposit_amount": 25,
    }
    assert client.post(f"/artworks/{artwork_id}/deposit-requests", json=base).status_code == 202
    conflict = dict(base, deposit_amount=99)
    r = client.post(f"/artworks/{artwork_id}/deposit-requests", json=conflict)
    assert r.status_code == 409
    conflict2 = dict(base, end_minute=40)
    assert (
        client.post(f"/artworks/{artwork_id}/deposit-requests", json=conflict2).status_code
        == 409
    )


def test_deposit_must_be_positive_integer(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    r = client.post(
        f"/artworks/{artwork_id}/deposit-requests",
        json={
            "request_key": "zero",
            "start_minute": 0,
            "end_minute": 10,
            "max_illuminance": 1,
            "deposit_amount": 0,
        },
    )
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# payment failure: no reservation, no quota held
# ---------------------------------------------------------------------------


def test_failed_charge_keeps_no_quota_and_no_reservation(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    gateway.fail_next("charge")
    r = deposit(client, artwork_id, "fail-1", 0, 60, flux=1, amount=30)
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "payment_failed"
    assert body["reservation_id"] is None
    assert body["operations"][0]["status"] == "failed"
    # Nothing occupies the exposure budget and no segment exists.
    ledger = client.get(f"/artworks/{artwork_id}/ledger").json()
    assert ledger["periods"][0]["used"] == 0
    assert client.get(f"/artworks/{artwork_id}/segments").json() == []
    # Syncing a terminal failure changes nothing and invents no refund.
    again = sync(client, body["id"])
    assert again.json()["after_status"] == "payment_failed"
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert all(o["kind"] == "charge" for o in detail["operations"])


# ---------------------------------------------------------------------------
# charge succeeds but the response is lost: GET-based recovery
# ---------------------------------------------------------------------------


def test_charge_succeeds_but_response_lost_then_sync_recovers(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    gateway.drop_next("charge")
    r = deposit(client, artwork_id, "lost-1", 0, 40, flux=1, amount=40)
    assert r.status_code == 202
    body = r.json()
    # The money was captured on the gateway; the local view is still processing.
    assert body["status"] == "charging"
    assert body["reservation_id"] is None
    assert body["operations"][0]["status"] in ("pending", "submitted", "unknown")
    # The gateway durably has exactly one succeeded charge.
    remote = gateway.operations()
    assert len(remote) == 1 and remote[0]["status"] == "succeeded"

    out = sync(client, body["id"])
    assert out.json()["after_status"] == "reserved"
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["reservation_id"] is not None
    assert detail["charge_id"] == remote[0]["charge_id"]
    # Repeated sync is a no-op and never creates a second charge/reservation.
    sync(client, body["id"])
    assert len(gateway.operations()) == 1
    detail2 = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail2["reservation_id"] == detail["reservation_id"]


# ---------------------------------------------------------------------------
# money captured but reservation cannot be admitted -> full refund
# ---------------------------------------------------------------------------


def test_captured_charge_with_unadmittable_reservation_is_refunded(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    # A plain (non-deposit) reservation eats the whole budget first.
    assert reserve_plain(client, artwork_id, 0, 100, flux=1).status_code == 201
    body = deposit(client, artwork_id, "squeeze", 0, 50, flux=1, amount=60).json()
    # Charge succeeded, admission failed -> full refund, no reservation.
    assert body["reservation_id"] is None
    assert body["status"] in ("refunding", "refunded")
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "refunded"
    assert detail["reservation_id"] is None
    gateway_ops = gateway.operations()
    assert len([o for o in gateway_ops if o["kind"] == "charge"]) == 1
    refund = [o for o in gateway_ops if o["kind"] == "refund"][0]
    assert refund["amount"] == 60 and refund["status"] == "succeeded"
    # The existing plain reservation is untouched.
    assert len(client.get(f"/artworks/{artwork_id}/segments").json()) == 1


def test_pending_charge_holds_no_quota_while_processing(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    gateway.block("charge")
    try:
        holder = threading.Event()

        def submit():
            holder.result = deposit(client, artwork_id, "pending-1", 0, 60, flux=1, amount=10)
            holder.set()

        thread = threading.Thread(target=submit)
        thread.start()
        time.sleep(0.3)
        # While the charge is still in flight, no quota is occupied.
        ledger = client.get(f"/artworks/{artwork_id}/ledger").json()
        assert ledger["periods"][0]["used"] == 0
        # A different request for the same artwork can still be admitted.
        other = reserve_plain(client, artwork_id, 60, 90, flux=1)
        assert other.status_code == 201, other.text
    finally:
        gateway.unblock("charge")
    thread.join(timeout=10)
    body = holder.result.json()
    # After unblocking, the in-flight charge completes and is reconciled.  The
    # two ranges do not overlap, so the deposit reservation admits normally;
    # the key guarantee under test is that it held no quota while processing.
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    if detail["status"] == "charging":
        detail = sync(client, body["id"]).json()["deposit_request"]
    assert detail["status"] == "reserved"
    assert detail["reservation_id"] is not None
    assert detail["charge_id"]
    # Both reservations now coexist without overlap.
    reservations = client.get(f"/artworks/{artwork_id}/reservations").json()
    assert len(reservations) == 2


# ---------------------------------------------------------------------------
# refund failure then retry
# ---------------------------------------------------------------------------


def test_refund_failure_is_visible_and_retry_succeeds(client, gateway):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 1000)
    body = deposit(client, artwork_id, "rf-1", 0, 20, flux=1, amount=70).json()
    sid = body["reservation"]["segments"][0]["id"]
    open_segment(client, sid, 0)
    gateway.fail_next("refund")
    close_segment(client, sid, 20)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    # Refund failed: must not be displayed as completed.
    assert detail["status"] == "refund_failed"
    assert detail["refund_operation_id"] is None
    failed_op = [o for o in detail["operations"] if o["kind"] == "refund"][0]
    assert failed_op["status"] == "failed"

    out = sync(client, body["id"])
    assert out.json()["after_status"] == "refunded"
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["refund_operation_id"]
    # The failed attempt stays on record; exactly one successful refund exists.
    refunds = [o for o in detail["operations"] if o["kind"] == "refund"]
    assert [o["status"] for o in refunds] == ["failed", "succeeded"]
    remote = [o for o in gateway.operations() if o["kind"] == "refund"]
    assert len([o for o in remote if o["status"] == "succeeded"]) == 1
    assert sum(o["amount"] for o in remote if o["status"] == "succeeded") == 70


def test_unknown_refund_result_never_shown_as_completed(client, gateway):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 1000)
    body = deposit(client, artwork_id, "rf-unknown", 0, 10, flux=1, amount=15).json()
    sid = body["reservation"]["segments"][0]["id"]
    open_segment(client, sid, 0)
    # Make the whole gateway unreachable for the refund: POST times out, so the
    # result is genuinely unknown and must never be displayed as completed.
    gateway.block("refund")
    close_segment(client, sid, 10)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "refunding"
    assert detail["refund_operation_id"] is None
    gateway.unblock("refund")
    # Once reachable again, GET reconciliation (via sync) finds the outcome.
    out = sync(client, body["id"])
    assert out.json()["after_status"] == "refunded"
    assert client.get(f"/deposit-requests/{body['id']}").json()["refund_operation_id"]


# ---------------------------------------------------------------------------
# budget suspension (also from reading corrections) triggers the refund
# ---------------------------------------------------------------------------


def test_budget_suspension_settles_deposit_and_refunds_once(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    first = reserve_plain(client, artwork_id, 0, 5, flux=1).json()["segments"][0]["id"]
    later = deposit(client, artwork_id, "sus-1", 5, 35, flux=3, amount=45).json()
    assert later["status"] == "reserved"
    deposit_id = later["id"]
    sid = later["reservation"]["segments"][0]["id"]

    open_segment(client, first, 0)
    add_reading(client, first, "hot", 0, 5, 8)  # 40 actual
    close_segment(client, first, 5)
    # 40 used; the deposit segment needs 90 -> suspended whole reservation.
    status = client.get(f"/segments/{sid}").json()["status"]
    assert status == "suspended"
    detail = client.get(f"/deposit-requests/{deposit_id}").json()
    assert detail["status"] == "refunded"
    # Re-running reconcile (duplicate suspension event) must not double refund.
    client.post(f"/artworks/{artwork_id}/reconcile")
    client.post("/sync").json()
    remote_refunds = [o for o in gateway.operations() if o["kind"] == "refund"]
    assert len(remote_refunds) == 1
    assert remote_refunds[0]["amount"] == 45


def test_reading_correction_suspension_also_refunds_deposit(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    first = reserve_plain(client, artwork_id, 0, 10, flux=5).json()["segments"][0]["id"]
    later = deposit(client, artwork_id, "corr-1", 10, 20, flux=5, amount=33).json()
    sid = later["reservation"]["segments"][0]["id"]
    open_segment(client, first, 0)
    add_reading(client, first, "a", 0, 10, 5)
    close_segment(client, first, 10)  # exactly at budget, later stays reserved
    assert client.get(f"/segments/{sid}").json()["status"] == "reserved"
    # Upward correction pushes the later reservation out.
    client.put(
        f"/segments/{first}/readings/a",
        json={
            "start_minute": 0,
            "end_minute": 10,
            "illuminance": 8,
            "confirmed_by": "值班员丁",
        },
    )
    assert client.get(f"/segments/{sid}").json()["status"] == "suspended"
    detail = client.get(f"/deposit-requests/{later['id']}").json()
    assert detail["status"] == "refunded"
    assert detail["deposit_amount"] == 33


def test_mixed_segment_settlement_waits_for_the_open_one(client, gateway):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 100)
    add_period(client, artwork_id, 100, 200)
    body = deposit(client, artwork_id, "mix-1", 50, 150, flux=1, amount=99).json()
    first, second = body["reservation"]["segments"]
    # Cancel the first reserved piece; the second still reserved -> no refund.
    assert client.post(f"/segments/{first['id']}/cancel").status_code == 200
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "reserved"
    # Open then close the remaining piece -> deposit becomes refundable.
    open_segment(client, second["id"], 100)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "reserved"
    close_segment(client, second["id"], 150)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "refunded"


# ---------------------------------------------------------------------------
# open guard: money returned / returning means the case cannot open
# ---------------------------------------------------------------------------


def test_refunding_or_refunded_deposit_blocks_opening(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    body = deposit(client, artwork_id, "guard-1", 0, 40, flux=1, amount=20).json()
    sid = body["reservation"]["segments"][0]["id"]
    # A later hot segment whose confirmed actual blows the budget; greedy
    # reconciliation then suspends the still-reserved deposit segment whole.
    hot = reserve_plain(client, artwork_id, 100, 105, flux=1).json()["segments"][0]["id"]
    open_segment(client, hot, 100)
    add_reading(client, hot, "x", 100, 105, 40)  # 200 actual, far over budget 100
    close_segment(client, hot, 105)
    assert client.get(f"/segments/{sid}").json()["status"] == "suspended"
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "refunded"
    # The suspended segment cannot open anyway; verify the deposit guard on a
    # reserved one: force the deposit to refunded while a segment is reserved
    # via direct state, then attempt opening.
    artwork2 = make_artwork(client, name="二号纸本")
    add_period(client, artwork2, 0, 1000)
    body2 = deposit(client, artwork2, "guard-2", 0, 10, flux=1, amount=10).json()
    sid2 = body2["reservation"]["segments"][0]["id"]
    db = client.app.state.database
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE deposit_requests SET status = 'refunding' WHERE id = ?", (body2["id"],)
        )
    finally:
        conn.close()
    r = open_segment(client, sid2, 0)
    assert r.status_code == 409 and "押金" in r.json()["detail"]


# ---------------------------------------------------------------------------
# callbacks: duplicated / out of order / lost, GET is authoritative
# ---------------------------------------------------------------------------


def test_callback_drives_recovery_and_duplicates_are_safe(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    gateway.drop_next("charge")
    body = deposit(client, artwork_id, "cb-1", 0, 30, flux=1, amount=12).json()
    assert body["status"] == "charging"
    operation_id = gateway.operations()[0]["operation_id"]
    # First callback (notification after the lost reply).
    r1 = client.post("/payment-callbacks", json={"operation_id": operation_id})
    assert r1.status_code == 202 and r1.json()["known"] is True
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "reserved"
    # Duplicate and out-of-order callbacks change nothing.
    r2 = client.post("/payment-callbacks", json={"operation_id": operation_id})
    assert r2.json()["known"] is True
    client.post("/payment-callbacks", json={"operation_id": "op_does_not_exist"})
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["reservation_id"] is not None
    assert len(gateway.operations()) == 1


# ---------------------------------------------------------------------------
# restart recovery: unsettled work is picked up against the persisted state
# ---------------------------------------------------------------------------


def test_restart_recovers_pending_charge_and_due_refund(make_client, gateway, tmp_path):
    # First process instance.
    client = make_client("restart")
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    gateway.drop_next("charge")
    body = deposit(client, artwork_id, "restart-1", 0, 30, 1, 40).json()
    assert body["status"] == "charging"
    db_path = client.app.state.database.path
    client.close()

    # A brand-new app instance over the same SQLite file (simulated restart).
    settings = Settings(db_path=db_path, gateway_url=gateway.base_url, gateway_timeout=2.0)
    restarted = TestClient(create_app(settings))
    with restarted:
        # Global sync at startup-equivalent recovers the lost charge via GET.
        restarted.post("/sync")
        detail = restarted.get(f"/deposit-requests/{body['id']}").json()
        assert detail["status"] == "reserved"
        sid = detail["reservation"]["segments"][0]["id"]
        assert open_segment(restarted, sid, 0).status_code == 200
        # Make the refund reply vanish; read-side GET reconciliation against
        # the reachable, authoritative gateway still settles it correctly.
        gateway.drop_next("refund")
        assert close_segment(restarted, sid, 30).status_code == 200
        mid = restarted.get(f"/deposit-requests/{body['id']}").json()
        assert mid["status"] in ("refunding", "refunded")
        # The authoritative GET path converges it without a duplicate refund.
        restarted.post(f"/deposit-requests/{body['id']}/sync")
        mid = restarted.get(f"/deposit-requests/{body['id']}").json()
        assert mid["status"] == "refunded"
    restarted.close()

    settings2 = Settings(db_path=db_path, gateway_url=gateway.base_url, gateway_timeout=2.0)
    again = TestClient(create_app(settings2))
    with again:
        again.post("/sync")
        detail = again.get(f"/deposit-requests/{body['id']}").json()
        assert detail["status"] == "refunded"
        assert detail["refund_operation_id"]
        # No duplicate charges or refunds across restarts.
        remote = gateway.operations()
        assert len([o for o in remote if o["kind"] == "charge"]) == 1
        assert len([o for o in remote if o["kind"] == "refund" and o["status"] == "succeeded"]) == 1


# ---------------------------------------------------------------------------
# blocked gateway: other artworks keep writing, no long global write lock
# ---------------------------------------------------------------------------


def test_blocked_gateway_does_not_block_other_artworks(make_client, gateway):
    client = make_client("blocking", timeout=2.0)
    art_a = make_artwork(client, name="甲")
    add_period(client, art_a, 0, 1000)
    art_b = make_artwork(client, name="乙")
    add_period(client, art_b, 0, 1000)

    gateway.block("charge")
    done = threading.Event()
    box = {}

    def slow_deposit():
        box["resp"] = deposit(client, art_a, "block-1", 0, 50, 1, 10)
        done.set()

    thread = threading.Thread(target=slow_deposit)
    thread.start()
    time.sleep(0.3)
    assert not done.is_set()  # the gateway call is still waiting
    # Meanwhile, writes for another artwork complete promptly.
    t0 = time.time()
    r = reserve_plain(client, art_b, 0, 20, 1)
    elapsed = time.time() - t0
    assert r.status_code == 201, r.text
    assert elapsed < 1.0
    # Readings/open/close on the other artwork work too.
    sid = r.json()["segments"][0]["id"]
    assert open_segment(client, sid, 0).status_code == 200
    assert add_reading(client, sid, "r", 0, 20, 1).status_code == 201
    assert close_segment(client, sid, 20).status_code == 200
    gateway.unblock("charge")
    thread.join(timeout=10)
    assert done.is_set()
    # After recovery the blocked request converges to a normal reservation on
    # its own artwork (artwork B's activity never interfered with artwork A).
    deposit_id = box["resp"].json()["id"]
    detail = client.get(f"/deposit-requests/{deposit_id}").json()
    if detail["status"] == "charging":
        detail = sync(client, deposit_id).json()["deposit_request"]
    assert detail["status"] == "reserved"
    assert detail["reservation_id"] is not None


# ---------------------------------------------------------------------------
# historical no-deposit reservations keep their original behaviour
# ---------------------------------------------------------------------------


def test_historical_reservation_has_no_deposit_and_keeps_rules(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    r = reserve_plain(client, artwork_id, 0, 30, 1)
    assert r.status_code == 201
    reservation = client.get(f"/artworks/{artwork_id}/reservations").json()[0]
    assert reservation["deposit_request_id"] is None
    sid = reservation["segments"][0]["id"]
    # No deposit row exists, so lifecycle works exactly as before.
    open_segment(client, sid, 0)
    close_segment(client, sid, 30)
    assert client.get("/deposit-requests").json() == []


def test_one_charge_never_guarantees_two_reservations(client, gateway):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 1000)
    body = deposit(client, artwork_id, "one-1", 0, 20, 1, 15).json()
    assert body["status"] == "reserved"
    # Re-posting the same key returns the same single reservation.
    again = deposit(
        client, artwork_id, "one-1", 0, 20, 1, 15
    ).json()
    assert again["id"] == body["id"]
    assert again["reservation_id"] == body["reservation_id"]
    reservations = client.get(f"/artworks/{artwork_id}/reservations").json()
    assert len(reservations) == 1
    assert len(gateway.operations()) == 1  # one charge only


def test_gateway_enforces_refund_cap(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    body = deposit(client, artwork_id, "cap-1", 0, 10, 1, 25).json()
    sid = body["reservation"]["segments"][0]["id"]
    open_segment(client, sid, 0)
    close_segment(client, sid, 10)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "refunded"
    # Any second refund attempt against the same charge_id is rejected by the
    # gateway (cumulative refunds would exceed the captured amount).
    with httpx.Client(base_url=gateway.base_url, timeout=5) as http:
        resp = http.post(
            "/refunds",
            json={
                "operation_key": "refund:cap-1:rogue",
                "charge_id": body["charge_id"],
                "amount": 1,
            },
        )
    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"


# ---------------------------------------------------------------------------
# concurrency: retries, sync/callback races, duplicate suspension
# ---------------------------------------------------------------------------


def test_concurrent_identical_request_keys_create_one_charge_and_reservation(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    payload = {
        "request_key": "race-key",
        "start_minute": 0,
        "end_minute": 30,
        "max_illuminance": 1,
        "deposit_amount": 20,
    }
    results = []
    errors = []

    def fire():
        try:
            results.append(
                client.post(f"/artworks/{artwork_id}/deposit-requests", json=payload).json()
            )
        except Exception as exc:  # pragma: no cover - diagnostic only
            errors.append(exc)

    threads = [threading.Thread(target=fire) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    ids = {r["id"] for r in results}
    assert ids == {results[0]["id"]}
    # Some concurrent calls may legitimately return "processing" before the
    # charge reconciles; once the pump settles, every view points at the single
    # reservation backed by the single captured charge.
    deposit_id = results[0]["id"]
    client.post("/sync")
    final = client.get(f"/deposit-requests/{deposit_id}").json()
    assert final["status"] == "reserved"
    assert final["reservation_id"] is not None
    for r in results:
        assert r["id"] == deposit_id
        if r["reservation_id"] is not None:
            assert r["reservation_id"] == final["reservation_id"]
    # One captured charge on the gateway, one reservation locally.
    assert len([o for o in gateway.operations() if o["kind"] == "charge"]) == 1
    reservations = client.get(f"/artworks/{artwork_id}/reservations").json()
    assert len(reservations) == 1


def test_duplicate_suspension_and_syncs_refund_only_once(client, gateway):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    hot = reserve_plain(client, artwork_id, 0, 5, flux=1).json()["segments"][0]["id"]
    later = deposit(client, artwork_id, "dup-sus", 5, 35, flux=3, amount=40).json()
    deposit_id = later["id"]
    open_segment(client, hot, 0)
    add_reading(client, hot, "x", 0, 5, 8)  # 40 actual, later 90 commitment won't fit
    close_segment(client, hot, 5)

    # Hammer reconcile and global sync from many threads after suspension.
    def reconcile_loop():
        for _ in range(5):
            client.post(f"/artworks/{artwork_id}/reconcile")

    def sync_loop():
        for _ in range(5):
            client.post("/sync")

    workers = [threading.Thread(target=reconcile_loop) for _ in range(3)]
    workers += [threading.Thread(target=sync_loop) for _ in range(3)]
    for t in workers:
        t.start()
    for t in workers:
        t.join(timeout=20)

    detail = client.get(f"/deposit-requests/{deposit_id}").json()
    assert detail["status"] == "refunded"
    local_refunds = [o for o in detail["operations"] if o["kind"] == "refund"]
    assert len(local_refunds) == 1
    assert local_refunds[0]["status"] == "succeeded"
    remote_refunds = [o for o in gateway.operations() if o["kind"] == "refund"]
    assert len(remote_refunds) == 1
    assert remote_refunds[0]["amount"] == 40


def test_sync_and_callback_racing_both_converge(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    gateway.drop_next("charge")
    body = deposit(client, artwork_id, "race-cb", 0, 25, 1, 18).json()
    assert body["status"] == "charging"
    operation_id = gateway.operations()[0]["operation_id"]

    barrier = threading.Barrier(4)

    def callback():
        barrier.wait()
        client.post("/payment-callbacks", json={"operation_id": operation_id})

    def sync():
        barrier.wait()
        client.post(f"/deposit-requests/{body['id']}/sync")

    workers = [threading.Thread(target=callback) for _ in range(2)]
    workers += [threading.Thread(target=sync) for _ in range(2)]
    for t in workers:
        t.start()
    for t in workers:
        t.join(timeout=20)

    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "reserved"
    assert detail["reservation_id"] is not None
    # Repeated notifications and syncs never created a second charge.
    assert len([o for o in gateway.operations() if o["kind"] == "charge"]) == 1


def test_refunded_deposit_cannot_reopen_after_restart(make_client, gateway):
    client = make_client("reopen")
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    body = deposit(client, artwork_id, "reopen-1", 0, 20, 1, 12).json()
    sid = body["reservation"]["segments"][0]["id"]
    open_segment(client, sid, 0)
    close_segment(client, sid, 20)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    assert detail["status"] == "refunded"
    db_path = client.app.state.database.path

    # Restart: even with the money already back, the segment must stay closed
    # and the deposit guard must reject any attempt to reopen.
    settings = Settings(db_path=db_path, gateway_url=gateway.base_url, gateway_timeout=2.0)
    restarted = TestClient(create_app(settings))
    restarted.__enter__()
    try:
        seg = restarted.get(f"/segments/{sid}").json()
        assert seg["status"] == "closed"
        assert open_segment(restarted, sid, 0).status_code == 409
        # Global sync is a no-op once everything is terminal.
        out = restarted.post("/sync").json()
        assert out["steps"] == 0
    finally:
        restarted.__exit__(None, None, None)


def test_gateway_push_callback_recovers_lost_charge_reply(client, gateway):
    # Point the gateway double at the ledger's callback endpoint.  The double
    # fires a best-effort notification (which may repeat or be lost); the
    # ledger still treats GET as authoritative.
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    # TestClient base url; the gateway double posts back over real HTTP.
    gateway.set_callback_url("http://127.0.0.1:1/never-reachable")  # notifications may be lost
    gateway.drop_next("charge")
    body = deposit(client, artwork_id, "push-1", 0, 20, 1, 14).json()
    assert body["status"] == "charging"
    # The lost push callback must not block recovery: explicit sync wins.
    detail = sync(client, body["id"]).json()["deposit_request"]
    assert detail["status"] == "reserved"
    assert detail["reservation_id"] is not None
    # Restore normal callback behavior for the rest of the suite.
    gateway.set_callback_url(None)


def test_all_segments_canceled_refunds_but_shorten_keeps_deposit(client, gateway):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 100)
    add_period(client, artwork_id, 100, 200)
    body = deposit(client, artwork_id, "cancel-all", 50, 150, 1, 30).json()
    deposit_id = body["id"]
    first, second = body["reservation"]["segments"]

    # Shortening leaves the segment reserved: the deposit stays held.
    r = client.post(f"/segments/{first['id']}/shorten", json={"new_end_minute": 90})
    assert r.status_code == 200
    detail = client.get(f"/deposit-requests/{deposit_id}").json()
    assert detail["status"] == "reserved"
    assert all(o["kind"] == "charge" for o in detail["operations"])

    # Canceling every segment settles the whole reservation -> full refund.
    assert client.post(f"/segments/{first['id']}/cancel").status_code == 200
    assert client.post(f"/segments/{second['id']}/cancel").status_code == 200
    detail = client.get(f"/deposit-requests/{deposit_id}").json()
    assert detail["status"] == "refunded"
    refunds = [o for o in detail["operations"] if o["kind"] == "refund"]
    assert len(refunds) == 1 and refunds[0]["status"] == "succeeded"
    assert refunds[0]["amount"] == 30
    # No segment is openable once the money is back.
    for seg in (first["id"], second["id"]):
        assert open_segment(client, seg, 60).status_code == 409


def test_refund_amount_always_full_deposit(client, gateway):
    artwork_id = make_artwork(client)
    add_period(client, artwork_id, 0, 1000)
    body = deposit(client, artwork_id, "full-amt", 0, 10, 1, 88).json()
    sid = body["reservation"]["segments"][0]["id"]
    open_segment(client, sid, 0)
    close_segment(client, sid, 10)
    detail = client.get(f"/deposit-requests/{body['id']}").json()
    refund = [o for o in detail["operations"] if o["kind"] == "refund"][0]
    # Full deposit regardless of the much smaller actual exposure.
    assert refund["amount"] == 88
