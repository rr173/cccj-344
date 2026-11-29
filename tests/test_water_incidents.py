"""Business tests for water-leak incident isolation.

The tests exercise the feature through HTTP and use only the existing transport
facts (enrolment, actual shipment/receipt).  Planned trips and estimated
arrivals are present in several cases specifically to prove they cannot serve
as custody evidence.
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


MUSEUM = "漏水馆"
OTHER = "其他馆"


@pytest.fixture()
def client(tmp_path):
    app = create_app(Settings(db_path=str(tmp_path / "water.db")))
    with TestClient(app) as c:
        yield c


def artwork(client, name="纸本"):
    r = client.post(
        "/artworks",
        json={"name": name, "illuminance_unit": "lux", "budget_per_period": 1000},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def period(client, aid, start=0, end=1000):
    r = client.post(
        f"/artworks/{aid}/periods",
        json={"start_minute": start, "end_minute": end},
    )
    assert r.status_code == 201, r.text


def enroll(client, aid, museum=MUSEUM, minute=0):
    r = client.post(
        f"/artworks/{aid}/transport/enroll",
        json={"custody_museum": museum, "as_of_minute": minute},
    )
    assert r.status_code == 201, r.text
    return r


def reserve(client, aid, start, end, venue=None):
    body = {"start_minute": start, "end_minute": end, "max_illuminance": 1}
    if venue is not None:
        body["venue"] = venue
    r = client.post(f"/artworks/{aid}/reservations", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def trip(client, origin=MUSEUM, destination=OTHER, depart=50, arrive=60):
    r = client.post(
        "/transport/trips",
        json={
            "origin_museum": origin,
            "destination_museum": destination,
            "depart_minute": depart,
            "arrive_minute": arrive,
            "capacity": 2,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def plan(client, aid, minute=0):
    r = client.post(
        "/transport/plans",
        json={"artwork_ids": [aid], "schedule_minute": minute},
    )
    assert r.status_code == 201, r.text
    return r.json()


def ship(client, aid, tid, minute, key=None):
    key = key or f"ship-{aid}-{tid}-{minute}"
    r = client.post(
        "/transport/shipments",
        json={
            "request_key": key,
            "artwork_id": aid,
            "trip_id": tid,
            "shipped_minute": minute,
            "confirmed_by": "发运员",
        },
    )
    return r


def receive(client, aid, tid, minute, key=None):
    key = key or f"receipt-{aid}-{tid}-{minute}"
    r = client.post(
        "/transport/receipts",
        json={
            "request_key": key,
            "artwork_id": aid,
            "trip_id": tid,
            "received_minute": minute,
            "confirmed_by": "接收员",
        },
    )
    assert r.status_code == 201, r.text
    return r


def incident(client, start=60, end=80, number="LEAK-1", museum=MUSEUM):
    r = client.post(
        "/water-incidents",
        json={
            "incident_number": number,
            "museum": museum,
            "start_minute": start,
            "end_minute": end,
            "registered_by": "保管员甲",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["incident_id"]


def incident_body(client, incident_id):
    r = client.get(f"/water-incidents/{incident_id}")
    assert r.status_code == 200, r.text
    return r.json()


def revise(client, incident_id, start, end, who="保管员乙"):
    r = client.put(
        f"/water-incidents/{incident_id}/range",
        json={"start_minute": start, "end_minute": end, "registered_by": who},
    )
    assert r.status_code == 200, r.text
    return r.json()


def only_basis(body, aid, require_pending=True):
    result = next(item for item in body["artworks"] if item["artwork_id"] == aid)
    assert result["hit"] is True
    if require_pending:
        assert result["pending"] is True
    assert len(result["bases"]) == 1
    return result["bases"][0]


def pending_basis(client, incident_id, aid):
    body = incident_body(client, incident_id)
    basis = only_basis(body, aid)
    assert basis["basis_id"] is not None
    return basis


def release(client, incident_id, basis_id, who="保管员丙"):
    return client.post(
        f"/water-incidents/{incident_id}/releases",
        json={"basis_id": basis_id, "confirmed_by": who},
    )


class TestIncidentMatching:
    def test_incident_numbers_are_unique_and_all_range_revisions_are_retained(self, client):
        first = incident(client, 60, 80, number="DUP")
        duplicate = client.post(
            "/water-incidents",
            json={
                "incident_number": "DUP",
                "museum": MUSEUM,
                "start_minute": 61,
                "end_minute": 79,
                "registered_by": "保管员丁",
            },
        )
        assert duplicate.status_code == 409
        invalid = client.post(
            "/water-incidents",
            json={
                "incident_number": "BAD",
                "museum": MUSEUM,
                "start_minute": 80,
                "end_minute": 80,
                "registered_by": "保管员丁",
            },
        )
        assert invalid.status_code == 422
        revise(client, first, 61, 79)
        revisions = client.get("/water-incidents").json()[0]["revisions"]
        assert [item["revision_no"] for item in revisions] == [1, 2]

    def test_actual_custody_intersection_evidence_and_revisions_are_persisted(self, client):
        aid = artwork(client)
        period(client, aid)
        enroll(client, aid, MUSEUM, 10)
        incident_id = incident(client, 60, 80)

        body = incident_body(client, incident_id)
        basis = only_basis(body, aid)
        assert basis["intersection"] == {"start_minute": 60, "end_minute": 80}
        assert basis["stay_interval"] == {"start_minute": 10, "end_minute": None}
        assert basis["basis_id"] is not None
        assert basis["intersection"] == {"start_minute": 60, "end_minute": 80}
        assert basis["stay_interval"] == {"start_minute": 10, "end_minute": None}
        assert basis["inbound_evidence"] == {
            "kind": "enroll",
            "custody_record_id": 1,
            "museum": MUSEUM,
            "as_of_minute": 10,
            "confirmed_by": "系统登记",
            "created_at": basis["inbound_evidence"]["created_at"],
        }
        assert basis["departure_evidence"] is None
        assert body["incident"]["revisions"] == [
            {
                "id": 1,
                "revision_no": 1,
                "start_minute": 60,
                "end_minute": 80,
                "registered_by": "保管员甲",
                "created_at": body["incident"]["revisions"][0]["created_at"],
            }
        ]

        revise(client, incident_id, 55, 75)
        body = incident_body(client, incident_id)
        assert [r["revision_no"] for r in body["incident"]["revisions"]] == [1, 2]
        assert body["incident"]["start_minute"] == 55
        basis = only_basis(body, aid)
        assert basis["intersection"] == {"start_minute": 55, "end_minute": 75}

    def test_transit_before_actual_receipt_and_other_museum_are_not_hits(self, client):
        in_transit = artwork(client, "在途纸本")
        period(client, in_transit)
        reserve(client, in_transit, 100, 120, venue=OTHER)
        enroll(client, in_transit, MUSEUM, 0)
        tid = trip(client, MUSEUM, OTHER, 50, 60)
        plan(client, in_transit)
        assert ship(client, in_transit, tid, 50).status_code == 201

        elsewhere = artwork(client, "外馆纸本")
        period(client, elsewhere)
        enroll(client, elsewhere, OTHER, 0)

        incident_id = incident(client, 60, 80)
        body = incident_body(client, incident_id)
        by_artwork = {item["artwork_id"]: item for item in body["artworks"]}
        assert by_artwork[in_transit]["hit"] is False
        assert by_artwork[elsewhere]["hit"] is False
        assert body["pending_basis_count"] == 0
        assert any(
            notice["artwork_id"] == in_transit
            for notice in body["notices"]["in_flight_shipments"]
        )

        # ETA was minute 60, but actual receipt is minute 70: only [70, 80) is
        # a positive-length presence at the destination, and the planned ETA is
        # ignored.
        receive(client, in_transit, tid, 70)
        other_incident = incident(client, 70, 90, number="LEAK-OTHER", museum=OTHER)
        body = incident_body(client, other_incident)
        basis = pending_basis(client, other_incident, in_transit)
        assert basis["intersection"] == {"start_minute": 70, "end_minute": 90}
        assert basis["inbound_evidence"]["kind"] == "receipt"
        assert basis["inbound_evidence"]["receipt_id"] == 1
        assert basis["departure_evidence"] is None

    def test_actual_shipment_ends_presence_and_only_early_departure_is_listed(self, client):
        aid = artwork(client)
        period(client, aid)
        reserve(client, aid, 100, 120, venue=OTHER)
        enroll(client, aid, MUSEUM, 0)
        tid = trip(client, MUSEUM, OTHER, 70, 80)
        plan(client, aid)
        assert ship(client, aid, tid, 70).status_code == 201
        incident_id = incident(client, 60, 80)

        basis = only_basis(incident_body(client, incident_id), aid)
        assert basis["intersection"] == {"start_minute": 60, "end_minute": 70}
        assert basis["stay_interval"] == {"start_minute": 0, "end_minute": 70}
        assert basis["departure_evidence"]["kind"] == "shipment"
        assert basis["departure_evidence"]["shipped_minute"] == 70

        # A departure at the incident end leaves a zero-length final overlap
        # and is not an early departure basis for that incident.
        aid2 = artwork(client, "第二件")
        period(client, aid2)
        reserve(client, aid2, 100, 120, venue=OTHER)
        enroll(client, aid2, MUSEUM, 0)
        tid2 = trip(client, MUSEUM, OTHER, 80, 90)
        plan(client, aid2)
        assert ship(client, aid2, tid2, 80).status_code == 201
        body = incident_body(client, incident_id)
        result = next(item for item in body["artworks"] if item["artwork_id"] == aid2)
        assert result["hit"] is False

    def test_half_open_touching_intervals_do_not_hit(self, client):
        aid = artwork(client)
        period(client, aid)
        enroll(client, aid, MUSEUM, 80)
        incident_id = incident(client, 60, 80)
        body = incident_body(client, incident_id)
        result = next(item for item in body["artworks"] if item["artwork_id"] == aid)
        assert result["hit"] is False and result["bases"] == []


class TestReleaseLifecycle:
    def _pending(self, client):
        aid = artwork(client)
        period(client, aid)
        reserve(client, aid, 120, 140, venue=OTHER)
        enroll(client, aid, MUSEUM, 50)
        incident_id = incident(client, 60, 80)
        basis = only_basis(incident_body(client, incident_id), aid)
        return aid, incident_id, basis["basis_id"]

    def test_release_is_idempotent_and_then_unblocks(self, client):
        aid, incident_id, basis_id = self._pending(client)
        first = release(client, incident_id, basis_id, "保管员丙")
        assert first.status_code == 201, first.text
        assert first.json()["status"] == "active"
        assert first.json()["confirmed_by"] == "保管员丙"
        # Same valid confirmation resent is a replay and retains one record.
        again = release(client, incident_id, basis_id, "重复请求")
        assert again.status_code == 201
        assert again.json()["id"] == first.json()["id"]
        assert again.json()["confirmed_by"] == "保管员丙"

        body = incident_body(client, incident_id)
        basis = only_basis_for(body, aid)
        assert basis["status"] == "released"
        assert basis["release"]["id"] == first.json()["id"]
        assert body["pending_basis_count"] == 0
        # Shipment is now allowed.
        tid = trip(client, MUSEUM, OTHER, 100, 110)
        plan(client, aid, 90)
        assert ship(client, aid, tid, 100).status_code == 201

    def test_range_revision_outside_physical_stay_keeps_clearance(self, client):
        aid, incident_id, basis_id = self._pending(client)
        assert release(client, incident_id, basis_id).status_code == 201
        # Widen the incident before the actual enrolment stay.  The positive
        # intersection remains [60, 80), so this correction retains clearance.
        revise(client, incident_id, 40, 80)
        basis = only_basis_for(incident_body(client, incident_id), aid)
        assert basis["status"] == "released"
        assert basis["basis_id"] == basis_id
        assert basis["intersection"] == {"start_minute": 60, "end_minute": 80}

    def test_range_revision_changing_intersection_expires_clearance(self, client):
        aid, incident_id, basis_id = self._pending(client)
        assert release(client, incident_id, basis_id).status_code == 201
        revise(client, incident_id, 59, 80)
        body = incident_body(client, incident_id)
        basis = only_basis_for(body, aid)
        assert basis["status"] == "pending"
        assert basis["basis_id"] != basis_id
        assert basis["intersection"] == {"start_minute": 59, "end_minute": 80}
        assert release(client, incident_id, basis_id).status_code == 409

    def test_no_hit_then_hit_again_requires_new_generation(self, client):
        aid, incident_id, basis_id = self._pending(client)
        assert release(client, incident_id, basis_id).status_code == 201
        # Move the incident before the enrolment custody fact: the paper was
        # not actually present, so the old basis expires.
        revise(client, incident_id, 20, 40)
        body = incident_body(client, incident_id)
        result = next(item for item in body["artworks"] if item["artwork_id"] == aid)
        assert result["hit"] is False
        assert release(client, incident_id, basis_id).status_code == 409

        # Re-hitting later requires a fresh generation/basis id, proving the
        # gap must be reinspected.
        revise(client, incident_id, 60, 80)
        body = incident_body(client, incident_id)
        new_basis = only_basis(body, aid, require_pending=False)
        assert new_basis["basis_id"] != basis_id
        assert release(client, incident_id, new_basis["basis_id"]).status_code == 201
        stored = client.app.state.database.connect()
        try:
            rows = stored.execute(
                "SELECT status, expired_reason FROM water_incident_releases ORDER BY id"
            ).fetchall()
        finally:
            stored.close()
        assert [dict(row) for row in rows] == [
            {"status": "expired", "expired_reason": "no_longer_hit"},
            {"status": "active", "expired_reason": None},
        ]

    def test_backfilled_actual_shipment_changes_basis_and_rejects_stale_id(self, client):
        aid = artwork(client)
        period(client, aid)
        reserve(client, aid, 100, 120, venue=OTHER)
        enroll(client, aid, MUSEUM, 50)
        incident_id = incident(client, 60, 80)
        basis_id = only_basis(incident_body(client, incident_id), aid)["basis_id"]
        assert release(client, incident_id, basis_id).status_code == 201

        tid = trip(client, MUSEUM, OTHER, 70, 75)
        plan(client, aid, 50)
        r = ship(client, aid, tid, 70)
        assert r.status_code == 201, r.text
        body = incident_body(client, incident_id)
        new_basis = only_basis(body, aid, require_pending=False)
        assert new_basis["basis_id"] != basis_id
        assert new_basis["departure_evidence"]["shipped_minute"] == 70
        assert release(client, incident_id, basis_id).status_code == 409
        assert release(client, incident_id, new_basis["basis_id"]).status_code == 201


class TestOperationalBlocking:
    def test_pending_incident_blocks_opening_and_shipment_but_receipt_and_close_continue(self, client):
        aid = artwork(client)
        period(client, aid)
        reserve(client, aid, 100, 140, venue=MUSEUM)
        reserve(client, aid, 150, 160, venue=OTHER)
        enroll(client, aid, MUSEUM, 50)
        incident_id = incident(client, 60, 80)
        sid = client.get(f"/artworks/{aid}/segments").json()[0]["id"]

        open_resp = client.post(
            f"/segments/{sid}/open",
            json={"opened_at": 100, "confirmed_by": "值班员", "venue": MUSEUM},
        )
        assert open_resp.status_code == 409
        assert "LEAK-1" in open_resp.json()["detail"]
        # Nothing has been opened yet; after release below, the query will keep
        # an already-open case visible until normal closure handles it.
        assert incident_body(client, incident_id)["notices"]["open_cases"] == []

        tid = trip(client, MUSEUM, OTHER, 90, 95)
        # The later 乙馆 reservation makes the trip a feasible plan; the leak
        # guard still rejects the actual shipment before clearance.
        plan(client, aid, 80)
        ship_resp = ship(client, aid, tid, 90)
        assert ship_resp.status_code == 409
        assert "实际发运" in ship_resp.json()["detail"]

        # Release, then opening is allowed and remains closable.
        basis = only_basis(incident_body(client, incident_id), aid)
        assert release(client, incident_id, basis["basis_id"]).status_code == 201
        assert client.post(
            f"/segments/{sid}/open",
            json={"opened_at": 100, "confirmed_by": "值班员", "venue": MUSEUM},
        ).status_code == 200
        open_notice = incident_body(client, incident_id)["notices"]["open_cases"]
        assert open_notice == [
            {"artwork_id": aid, "segment_id": sid,
             "notice": "纸本已开柜；事故隔离不阻止闭柜核销，请值班员处理"}
        ]
        close_resp = client.post(
            f"/segments/{sid}/close",
            json={"closed_at": 120, "confirmed_by": "值班员"},
        )
        assert close_resp.status_code == 200
        open_notice = incident_body(client, incident_id)["notices"]["open_cases"]
        # The case was just closed, so no open-case handling notice remains.
        assert open_notice == []

        # Another later leak is registered after departure while the paper is
        # still in flight.  Its pending inspection cannot undo a shipment that
        # already happened, and receipt remains allowed.
        tid2 = trip(client, MUSEUM, OTHER, 145, 148)
        plan(client, aid, 125)
        assert ship(client, aid, tid2, 145, key="ship-second").status_code == 201
        second = incident(client, 150, 170, number="LEAK-2")
        query = incident_body(client, second)
        assert any(
            notice["artwork_id"] == aid
            for notice in query["notices"]["in_flight_shipments"]
        )
        receive(client, aid, tid2, 148, key="receive-second")
        after_receipt = incident_body(client, second)
        assert after_receipt["notices"]["in_flight_shipments"] == []

    def test_isolation_does_not_change_reservation_seat_or_deposit_state(self, client):
        aid = artwork(client)
        period(client, aid)
        reserve(client, aid, 200, 220, venue=OTHER)
        enroll(client, aid, MUSEUM, 0)
        tid = trip(client, MUSEUM, OTHER, 100, 150)
        plan(client, aid, 0)
        incident_id = incident(client, 60, 80)

        assert client.get(f"/transport/trips/{tid}").json()["seats_used"] == 1
        reservations_before = client.get(f"/artworks/{aid}/reservations").json()
        assert reservations_before[0]["status"] == "active"
        assert reservations_before[0]["venue"] == OTHER
        assert reservations_before[0]["deposit_request_id"] is None
        # Incident registration/revision changes no reservation or seat state.
        revise(client, incident_id, 61, 79)
        assert client.get(f"/transport/trips/{tid}").json()["seats_used"] == 1
        assert client.get(f"/artworks/{aid}/reservations").json() == reservations_before


class TestConcurrency:
    def test_incident_revision_and_release_have_one_serial_interpretation(self, client):
        aid = artwork(client)
        period(client, aid)
        enroll(client, aid, MUSEUM, 50)
        incident_id = incident(client, 60, 80)
        basis_id = only_basis(incident_body(client, incident_id), aid)["basis_id"]
        barrier = threading.Barrier(2)
        outcomes = []

        def do_release():
            barrier.wait()
            outcomes.append(("release", release(client, incident_id, basis_id).status_code))

        def do_revise():
            barrier.wait()
            try:
                revise(client, incident_id, 20, 40)
                outcomes.append(("revise", 200))
            except Exception as exc:  # pragma: no cover - diagnostic only
                outcomes.append(("revise", exc))

        threads = [threading.Thread(target=do_release), threading.Thread(target=do_revise)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        body = incident_body(client, incident_id)
        db = client.app.state.database.connect()
        try:
            releases = db.execute(
                "SELECT status FROM water_incident_releases ORDER BY id"
            ).fetchall()
        finally:
            db.close()
        # If release commits first, the later no-hit revision expires it.  If
        # the revision commits first, the release sees a stale basis and fails.
        if body["incident"]["start_minute"] == 20:
            assert any(code == 200 for name, code in outcomes if name == "revise")
            if releases:
                assert [row["status"] for row in releases] == ["expired"]
        else:
            assert [row["status"] for row in releases] == ["active"]


def only_basis_for(body, aid):
    result = next(item for item in body["artworks"] if item["artwork_id"] == aid)
    assert len(result["bases"]) == 1
    return result["bases"][0]
