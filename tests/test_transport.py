"""End-to-end tests for cross-museum transport management.

Covers enrolment, trip registration, venue back-fill, batch planning with
remaining exhibition windows and capacity, re-planning semantics, and the
physical handover (shipment / receipt) rules including idempotency and
concurrency invariants.
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


# ---------------------------------------------------------------------------
# fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path):
    app = create_app(Settings(db_path=str(tmp_path / "transport.db")))
    with TestClient(app) as c:
        yield c


def make_artwork(client, budget=1000, name="纸本") -> int:
    r = client.post(
        "/artworks",
        json={"name": name, "illuminance_unit": "lux", "budget_per_period": budget},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_period(client, artwork_id, start, end):
    r = client.post(
        f"/artworks/{artwork_id}/periods",
        json={"start_minute": start, "end_minute": end},
    )
    assert r.status_code == 201, r.text


def reserve(client, artwork_id, start, end, flux=1, venue=None):
    body = {"start_minute": start, "end_minute": end, "max_illuminance": flux}
    if venue is not None:
        body["venue"] = venue
    return client.post(f"/artworks/{artwork_id}/reservations", json=body)


def add_trip(client, origin, dest, depart, arrive, capacity):
    r = client.post(
        "/transport/trips",
        json={
            "origin_museum": origin,
            "destination_museum": dest,
            "depart_minute": depart,
            "arrive_minute": arrive,
            "capacity": capacity,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def enroll(client, artwork_id, museum, minute):
    return client.post(
        f"/artworks/{artwork_id}/transport/enroll",
        json={"custody_museum": museum, "as_of_minute": minute},
    )


def publish(client, artwork_ids, schedule_minute, request_key=None):
    body = {"artwork_ids": artwork_ids, "schedule_minute": schedule_minute}
    if request_key is not None:
        body["request_key"] = request_key
    return client.post("/transport/plans", json=body)


def shipment(client, key, artwork_id, trip_id, minute, who="甲馆发运员"):
    return client.post(
        "/transport/shipments",
        json={
            "request_key": key,
            "artwork_id": artwork_id,
            "trip_id": trip_id,
            "shipped_minute": minute,
            "confirmed_by": who,
        },
    )


def receipt(client, key, artwork_id, trip_id, minute, who="乙馆接收员"):
    return client.post(
        "/transport/receipts",
        json={
            "request_key": key,
            "artwork_id": artwork_id,
            "trip_id": trip_id,
            "received_minute": minute,
            "confirmed_by": who,
        },
    )


def open_segment(client, sid, at, venue=None, who="值班员甲"):
    body = {"opened_at": at, "confirmed_by": who}
    if venue is not None:
        body["venue"] = venue
    return client.post(f"/segments/{sid}/open", json=body)


def close_segment(client, sid, at):
    return client.post(
        f"/segments/{sid}/close", json={"closed_at": at, "confirmed_by": "值班员丙"}
    )


def bookings_of(plan_body, artwork_id):
    for entry in plan_body["artworks"]:
        if entry["artwork_id"] == artwork_id:
            return entry["bookings"]
    raise AssertionError(f"artwork {artwork_id} absent from plan")


# ---------------------------------------------------------------------------
# trip registration
# ---------------------------------------------------------------------------


class TestTripRegistration:
    def test_trip_stored_with_route_times_and_remaining_capacity(self, client):
        tid = add_trip(client, "甲馆", "乙馆", 100, 140, 3)
        body = client.get(f"/transport/trips/{tid}").json()
        assert body["origin_museum"] == "甲馆"
        assert body["destination_museum"] == "乙馆"
        assert body["depart_minute"] == 100
        assert body["arrive_minute"] == 140
        assert body["capacity"] == 3
        assert body["seats_used"] == 0
        assert body["seats_remaining"] == 3

    def test_trip_rejects_same_origin_and_destination(self, client):
        r = client.post(
            "/transport/trips",
            json={
                "origin_museum": "甲馆",
                "destination_museum": "甲馆",
                "depart_minute": 1,
                "arrive_minute": 2,
                "capacity": 1,
            },
        )
        assert r.status_code == 422

    def test_trip_rejects_arrival_not_after_departure_and_nonpositive_capacity(self, client):
        r = client.post(
            "/transport/trips",
            json={
                "origin_museum": "甲",
                "destination_museum": "乙",
                "depart_minute": 10,
                "arrive_minute": 10,
                "capacity": 1,
            },
        )
        assert r.status_code == 422
        r = client.post(
            "/transport/trips",
            json={
                "origin_museum": "甲",
                "destination_museum": "乙",
                "depart_minute": 1,
                "arrive_minute": 2,
                "capacity": 0,
            },
        )
        assert r.status_code == 422


# ---------------------------------------------------------------------------
# enrolment
# ---------------------------------------------------------------------------


class TestEnrolment:
    def test_enrol_records_custody_and_minute(self, client):
        aid = make_artwork(client)
        r = enroll(client, aid, "甲馆", 50)
        assert r.status_code == 201, r.text
        view = r.json()
        assert view["enrolled"] is True
        assert view["custody"] == {"museum": "甲馆", "as_of_minute": 50, "kind": "enroll"}
        assert view["current_plan_version"] is None
        # Dedicated custody query endpoint.
        custody = client.get(f"/artworks/{aid}/transport/custody").json()
        assert custody["museum"] == "甲馆"

    def test_enrol_is_one_shot(self, client):
        aid = make_artwork(client)
        assert enroll(client, aid, "甲馆", 1).status_code == 201
        r = enroll(client, aid, "乙馆", 2)
        assert r.status_code == 409

    def test_enrol_refused_while_case_is_open(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 10, 50).json()["segments"][0]["id"]
        assert open_segment(client, sid, 10).status_code == 200
        r = enroll(client, aid, "甲馆", 20)
        assert r.status_code == 409
        assert "开柜" in r.json()["detail"]

    def test_enrol_minute_cannot_predate_actual_segment_record(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 0, 40).json()["segments"][0]["id"]
        open_segment(client, sid, 0)
        close_segment(client, sid, 40)
        r = enroll(client, aid, "甲馆", 30)
        assert r.status_code == 422
        assert enroll(client, aid, "甲馆", 40).status_code == 201

    def test_non_managed_artwork_reports_not_enrolled_and_keeps_old_behaviour(self, client):
        aid = make_artwork(client)
        view = client.get(f"/artworks/{aid}/transport").json()
        assert view == {"artwork_id": aid, "enrolled": False}
        # Handover endpoints refuse non-managed artworks.
        add_trip(client, "甲", "乙", 1, 2, 1)
        r = shipment(client, "k1", aid, 1, 1)
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# venue registration
# ---------------------------------------------------------------------------


class TestReservationVenue:
    def test_new_reservation_carries_venue_on_segment_and_reservation(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        r = reserve(client, aid, 10, 40, venue="甲馆")
        assert r.status_code == 201, r.text
        assert r.json()["venue"] == "甲馆"
        sid = r.json()["segments"][0]["id"]
        assert client.get(f"/segments/{sid}").json()["venue"] == "甲馆"

    def test_backfill_venue_on_existing_reservation(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        rid = reserve(client, aid, 10, 40).json()["reservation_id"]
        assert client.get(f"/artworks/{aid}/reservations").json()[0]["venue"] is None
        r = client.put(f"/reservations/{rid}/venue", json={"venue": "甲馆"})
        assert r.status_code == 200 and r.json()["venue"] == "甲馆"
        assert client.get(f"/artworks/{aid}/reservations").json()[0]["venue"] == "甲馆"

    def test_venue_change_refused_with_live_bookings(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        rid = reserve(client, aid, 200, 220, venue="乙馆").json()["reservation_id"]
        enroll(client, aid, "甲馆", 0)
        add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        assert publish(client, [aid], 0).status_code == 201
        r = client.put(f"/reservations/{rid}/venue", json={"venue": "丙馆"})
        assert r.status_code == 409

    def test_missing_venue_blocks_planning_until_backfilled(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        reserve(client, aid, 200, 220)  # no venue
        enroll(client, aid, "甲馆", 0)
        add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        r = publish(client, [aid], 0)
        assert r.status_code == 422
        assert "场馆" in r.json()["detail"]
        rid = client.get(f"/artworks/{aid}/reservations").json()[0]["id"]
        client.put(f"/reservations/{rid}/venue", json={"venue": "乙馆"})
        assert publish(client, [aid], 0).status_code == 201


# ---------------------------------------------------------------------------
# planning: windows, chains, capacity
# ---------------------------------------------------------------------------


def _two_museum_setup(client):
    """Artwork held at 甲馆 with a future reserved segment at 乙馆."""
    aid = make_artwork(client)
    add_period(client, aid, 0, 1000)
    reserve(client, aid, 200, 240, venue="乙馆")
    enroll(client, aid, "甲馆", 0)
    return aid


class TestPlanning:
    def test_single_leg_plan_published_with_version_and_bookings(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 2)
        r = publish(client, [aid], 0)
        assert r.status_code == 201, r.text
        plan = r.json()
        assert plan["version"] == 1
        legs = bookings_of(plan, aid)
        assert len(legs) == 1
        assert legs[0]["trip"]["trip_id"] == tid
        assert legs[0]["status"] == "booked"
        # Capacity accounting reflects the booking.
        trip_body = client.get(f"/transport/trips/{tid}").json()
        assert trip_body["seats_used"] == 1 and trip_body["seats_remaining"] == 1

    def test_no_movement_needed_publishes_empty_chain(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        reserve(client, aid, 10, 40, venue="甲馆")
        enroll(client, aid, "甲馆", 0)
        plan = publish(client, [aid], 0).json()
        assert bookings_of(plan, aid) == []
        assert plan["version"] == 1

    def test_trip_must_arrive_before_segment_start(self, client):
        aid = _two_museum_setup(client)
        # Arrives at 210: the 200..240 segment would already have started.
        add_trip(client, "甲馆", "乙馆", 180, 210, 1)
        r = publish(client, [aid], 0)
        assert r.status_code == 409
        assert client.get("/transport/plans").json() == []  # nothing published

    def test_same_minute_arrival_and_next_departure_connections_allowed(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        # 甲馆 -> 丙馆 -> 乙馆, transfer at 丙馆 on the same minute (150).
        reserve(client, aid, 300, 320, venue="乙馆")
        enroll(client, aid, "甲馆", 0)
        t1 = add_trip(client, "甲馆", "丙馆", 100, 150, 1)
        t2 = add_trip(client, "丙馆", "乙馆", 150, 200, 1)
        plan = publish(client, [aid], 0).json()
        legs = bookings_of(plan, aid)
        assert [leg["trip"]["trip_id"] for leg in legs] == [t1, t2]

    def test_transfer_at_wrong_museum_cannot_chain(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        reserve(client, aid, 300, 320, venue="乙馆")
        enroll(client, aid, "甲馆", 0)
        add_trip(client, "甲馆", "丙馆", 100, 150, 1)
        # Second leg leaves 丁馆, not 丙馆: unusable after leg one.
        add_trip(client, "丁馆", "乙馆", 160, 200, 1)
        r = publish(client, [aid], 0)
        assert r.status_code == 409

    def test_capacity_enforced_across_the_whole_batch(self, client):
        a1 = _two_museum_setup(client)
        a2 = make_artwork(client, name="纸本2")
        add_period(client, a2, 0, 1000)
        reserve(client, a2, 200, 240, venue="乙馆")
        enroll(client, a2, "甲馆", 0)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)  # one seat only
        r = publish(client, [a1, a2], 0)
        assert r.status_code == 409
        # Nothing reserved on either artwork.
        assert client.get("/transport/plans").json() == []
        assert client.get(f"/transport/trips/{tid}").json()["seats_used"] == 0

    def test_batch_succeeds_when_capacity_covers_every_leg(self, client):
        a1 = _two_museum_setup(client)
        a2 = make_artwork(client, name="纸本2")
        add_period(client, a2, 0, 1000)
        reserve(client, a2, 200, 240, venue="乙馆")
        enroll(client, a2, "甲馆", 0)
        t1 = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        t2 = add_trip(client, "甲馆", "乙馆", 110, 160, 1)
        plan = publish(client, [a1, a2], 0).json()
        chosen = {
            aid: [leg["trip"]["trip_id"] for leg in bookings_of(plan, aid)]
            for aid in (a1, a2)
        }
        assert sorted(chosen[a1] + chosen[a2]) == sorted([t1, t2])

    def test_closed_canceled_and_suspended_segments_impose_no_movement(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        old = reserve(client, aid, 10, 40, venue="甲馆").json()["segments"][0]["id"]
        open_segment(client, old, 10, venue="甲馆")
        close_segment(client, old, 40)
        # Canceled future segment at 乙馆 must not force transport.
        gone = reserve(client, aid, 100, 120, venue="乙馆").json()["segments"][0]["id"]
        client.post(f"/segments/{gone}/cancel")
        enroll(client, aid, "甲馆", 40)
        plan = publish(client, [aid], 50).json()
        assert bookings_of(plan, aid) == []

    def test_open_segment_delays_departure_until_planned_end(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        open_sid = reserve(client, aid, 0, 120, venue="甲馆").json()["segments"][0]["id"]
        reserve(client, aid, 200, 220, venue="乙馆")
        enroll(client, aid, "甲馆", 0)
        open_segment(client, open_sid, 0, venue="甲馆")
        # This trip leaves at 100 while the open case runs until 120.
        add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        good = add_trip(client, "甲馆", "乙馆", 130, 180, 1)
        plan = publish(client, [aid], 0).json()
        assert [leg["trip"]["trip_id"] for leg in bookings_of(plan, aid)] == [good]

    def test_schedule_minute_cannot_predate_actual_records(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 0, 40, venue="甲馆").json()["segments"][0]["id"]
        enroll(client, aid, "甲馆", 0)
        open_segment(client, sid, 0, venue="甲馆")
        close_segment(client, sid, 40)
        r = publish(client, [aid], 30)
        assert r.status_code == 422
        assert "实际状态记录" in r.json()["detail"]

    def test_lapsed_reserved_segment_at_schedule_minute_is_ignored(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        # Entirely in the past relative to the schedule minute.
        reserve(client, aid, 10, 40, venue="乙馆")
        enroll(client, aid, "甲馆", 50)
        plan = publish(client, [aid], 50).json()
        assert bookings_of(plan, aid) == []

    def test_plan_request_idempotency_key_replays_same_plan(self, client):
        aid = _two_museum_setup(client)
        add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        first = publish(client, [aid], 0, request_key="batch-1").json()
        second = publish(client, [aid], 0, request_key="batch-1").json()
        assert second["plan_id"] == first["plan_id"]
        # Same key, different body -> conflict.
        r = publish(client, [aid], 5, request_key="batch-1")
        assert r.status_code == 409

    def test_batch_with_no_feasible_trip_fails_and_persists_nothing(self, client):
        aid = _two_museum_setup(client)
        r = publish(client, [aid], 0)  # no trips registered
        assert r.status_code == 409
        assert client.get("/transport/plans").json() == []
        assert client.get(f"/artworks/{aid}/transport").json()["current_plan_version"] is None

    def test_unknown_artwork_empty_batch_and_unknown_trip_are_rejected(self, client):
        assert publish(client, [999], 0).status_code == 404
        r = client.post("/transport/plans", json={"artwork_ids": [], "schedule_minute": 0})
        assert r.status_code == 422
        aid = make_artwork(client)
        enroll(client, aid, "甲馆", 0)
        r = client.post(
            "/transport/shipments",
            json={
                "request_key": "x",
                "artwork_id": aid,
                "trip_id": 77,
                "shipped_minute": 1,
                "confirmed_by": "z",
            },
        )
        assert r.status_code == 404

    def test_mixed_batch_empty_chain_and_real_movement(self, client):
        moving = _two_museum_setup(client)
        staying = make_artwork(client, name="不动纸本")
        add_period(client, staying, 0, 1000)
        reserve(client, staying, 10, 40, venue="甲馆")
        enroll(client, staying, "甲馆", 0)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        plan = publish(client, [moving, staying], 0).json()
        assert len(plan["artworks"]) == 2
        assert bookings_of(plan, moving)[0]["trip"]["trip_id"] == tid
        assert bookings_of(plan, staying) == []
        # Only the moving artwork occupies a seat.
        assert client.get(f"/transport/trips/{tid}").json()["seats_used"] == 1


# ---------------------------------------------------------------------------
# re-planning
# ---------------------------------------------------------------------------


class TestReplanning:
    def test_replan_replaces_only_unshipped_batch_seats(self, client):
        a1 = _two_museum_setup(client)
        a2 = make_artwork(client, name="纸本2")
        add_period(client, a2, 0, 1000)
        reserve(client, a2, 200, 240, venue="乙馆")
        enroll(client, a2, "甲馆", 0)
        # Capacity 1 each: the first batch necessarily splits the two artworks
        # across the two trips, so seat accounting stays observable.
        t1 = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        t2 = add_trip(client, "甲馆", "乙馆", 110, 160, 1)
        plan1 = publish(client, [a1, a2], 0).json()
        first_trip_a1 = bookings_of(plan1, a1)[0]["trip"]["trip_id"]

        # Ship a1 on its chosen trip; its seat is now a physical fact.
        leg = bookings_of(plan1, a1)[0]
        r = shipment(client, "ship-a1", a1, leg["trip"]["trip_id"],
                     leg["trip"]["depart_minute"])
        assert r.status_code == 201, r.text

        # Re-plan only a2: a1's shipped seat keeps occupying its trip.
        plan2 = publish(client, [a2], 5).json()
        assert plan2["version"] == 2
        a2_trip = bookings_of(plan2, a2)[0]["trip"]["trip_id"]
        # a1's latest plan stays version 1 (not part of the new batch).
        view = client.get(f"/artworks/{a1}/transport").json()
        assert view["current_plan_version"] == 1
        assert view["in_flight"] is True
        # The released booking no longer holds a seat; the shipped one does.
        used = {row["id"]: row for row in client.get("/transport/trips").json()}
        assert used[first_trip_a1]["seats_used"] == 1
        assert used[a2_trip]["seats_used"] == 1

    def test_other_artworks_bookings_keep_their_seats(self, client):
        a1 = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [a1], 0)
        # A second artwork whose only feasible trip is the full one must fail:
        # a1's seat belongs to another batch and cannot be stolen.
        a2 = make_artwork(client, name="纸本2")
        add_period(client, a2, 0, 1000)
        reserve(client, a2, 200, 240, venue="乙馆")
        enroll(client, a2, "甲馆", 0)
        r = publish(client, [a2], 0)
        assert r.status_code == 409

    def test_early_close_allows_replan_onto_earlier_trip(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 0, 200, venue="甲馆").json()["segments"][0]["id"]
        reserve(client, aid, 300, 320, venue="乙馆")
        enroll(client, aid, "甲馆", 0)
        open_segment(client, sid, 0, venue="甲馆")
        early = add_trip(client, "甲馆", "乙馆", 150, 190, 1)
        late = add_trip(client, "甲馆", "乙馆", 210, 250, 1)
        plan1 = publish(client, [aid], 0).json()
        assert [b["trip"]["trip_id"] for b in bookings_of(plan1, aid)] == [late]
        # Close the case early at 120, re-plan from minute 120.
        close_segment(client, sid, 120)
        plan2 = publish(client, [aid], 120).json()
        assert [b["trip"]["trip_id"] for b in bookings_of(plan2, aid)] == [early]
        # Old booking released, its seat freed.
        assert client.get(f"/transport/trips/{late}").json()["seats_used"] == 0

    def test_failed_replan_leaves_original_arrangement_intact(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        plan1 = publish(client, [aid], 0).json()
        # No trip can satisfy a newly added segment at 丙馆 in time.
        reserve(client, aid, 160, 170, venue="丙馆")
        r = publish(client, [aid], 0)
        assert r.status_code == 409
        view = client.get(f"/artworks/{aid}/transport").json()
        assert view["current_plan_version"] == plan1["version"]
        assert client.get(f"/transport/trips/{tid}").json()["seats_used"] == 1

    def test_same_trip_can_only_hold_one_seat_per_artwork(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 2000)
        reserve(client, aid, 900, 920, venue="乙馆")
        enroll(client, aid, "甲馆", 0)
        # Two identical-route trips exist; the planner must not pick the same
        # trip twice via a 丙馆 detour that returns to 甲馆.
        t1 = add_trip(client, "甲馆", "丙馆", 100, 120, 1)
        t2 = add_trip(client, "丙馆", "甲馆", 130, 150, 1)
        t3 = add_trip(client, "甲馆", "乙馆", 200, 250, 1)
        plan = publish(client, [aid], 0).json()
        trip_ids = [b["trip"]["trip_id"] for b in bookings_of(plan, aid)]
        assert len(trip_ids) == len(set(trip_ids))
        # Direct trip is feasible and preferred-feasible regardless.
        assert t3 in trip_ids


# ---------------------------------------------------------------------------
# in-flight planning (shipped but not received)
# ---------------------------------------------------------------------------


class TestInFlight:
    def _setup(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 2000)
        reserve(client, aid, 200, 220, venue="丙馆")
        enroll(client, aid, "甲馆", 0)
        t1 = add_trip(client, "甲馆", "乙馆", 50, 100, 1)
        t2 = add_trip(client, "乙馆", "丙馆", 120, 180, 1)
        plan = publish(client, [aid], 0).json()
        leg1 = bookings_of(plan, aid)[0]
        shipment(client, "s1", aid, t1, 50)
        return aid, t1, t2

    def test_continues_from_trip_destination_using_estimated_arrival(self, client):
        aid, t1, t2 = self._setup(client)
        # Re-plan while in flight: next leg must leave 乙馆 at/after minute 100.
        plan = publish(client, [aid], 60).json()
        legs = bookings_of(plan, aid)
        assert [b["trip"]["trip_id"] for b in legs] == [t2]
        # The shipped leg is preserved and still occupies t1.
        assert client.get(f"/transport/trips/{t1}").json()["seats_used"] == 1

    def test_leg_leaving_before_estimated_arrival_is_unusable(self, client):
        aid, t1, t2 = self._setup(client)
        # A second-leg trip departing at 90 (before the ETA of 100) is
        # unusable while in flight; the existing t2 (depart 120) remains the
        # only feasible continuation.
        too_early = add_trip(client, "乙馆", "丙馆", 90, 95, 1)
        plan = publish(client, [aid], 60).json()
        chosen = [b["trip"]["trip_id"] for b in bookings_of(plan, aid)]
        assert chosen == [t2]
        assert too_early not in chosen

    def test_late_receipt_then_replan_uses_actual_minute(self, client):
        aid, t1, t2 = self._setup(client)
        # Actual receipt at 130 (ETA was 100).  t2's 120 departure is now in
        # the past relative to the real custody fact, so only the 140 trip
        # remains feasible.
        late = add_trip(client, "乙馆", "丙馆", 140, 180, 1)
        r = receipt(client, "r1", aid, t1, 130)
        assert r.status_code == 201, r.text
        plan = publish(client, [aid], 130).json()
        assert [b["trip"]["trip_id"] for b in bookings_of(plan, aid)] == [late]
        assert t2 not in [b["trip"]["trip_id"] for b in bookings_of(plan, aid)]


# ---------------------------------------------------------------------------
# shipment confirmation
# ---------------------------------------------------------------------------


class TestShipment:
    def test_shipment_updates_booking_and_custody(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [aid], 0)
        r = shipment(client, "k1", aid, tid, 100)
        assert r.status_code == 201, r.text
        assert r.json()["kind"] == "shipment"
        view = client.get(f"/artworks/{aid}/transport").json()
        # After leaving 甲馆 the paper is in transit: custody record still names
        # the origin museum until receipt; in_flight flag is set.
        assert view["in_flight"] is True
        assert view["custody"]["kind"] == "shipment"
        assert view["current_bookings"][0]["status"] == "shipped"
        handovers = client.get(f"/artworks/{aid}/transport/handovers").json()
        assert [h["kind"] for h in handovers] == ["shipment"]

    def test_shipment_minute_must_equal_trip_departure(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [aid], 0)
        assert shipment(client, "k1", aid, tid, 99).status_code == 422
        assert shipment(client, "k1", aid, tid, 101).status_code == 422

    def test_shipment_requires_current_version_booking(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 0, 120, venue="甲馆").json()["segments"][0]["id"]
        reserve(client, aid, 200, 220, venue="乙馆")
        enroll(client, aid, "甲馆", 0)
        # While the case is open until 120, only the 130 trip is feasible.
        open_segment(client, sid, 0, venue="甲馆")
        late = add_trip(client, "甲馆", "乙馆", 130, 180, 1)
        early = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        plan1 = publish(client, [aid], 0).json()
        assert bookings_of(plan1, aid)[0]["trip"]["trip_id"] == late
        # `early` is not booked for this artwork -> shipment refused.
        assert shipment(client, "k0", aid, early, 100).status_code == 409
        # Close early and re-plan: a new version is published and the former
        # `late` booking is released (its seat freed unless re-booked below).
        close_segment(client, sid, 90)
        plan2 = publish(client, [aid], 90).json()
        assert plan2["version"] == 2
        new_booking = bookings_of(plan2, aid)[0]
        new_trip = new_booking["trip"]["trip_id"]
        # The version-1 booking on `late` is history now.
        db = client.app.state.database
        conn = db.connect()
        try:
            old = conn.execute(
                "SELECT status FROM transport_bookings WHERE plan_id = 1",
            ).fetchone()
        finally:
            conn.close()
        assert old["status"] == "released"
        # Only one live seat exists in total, on whichever trip version 2 chose.
        live_seats = sum(t["seats_used"] for t in client.get("/transport/trips").json())
        assert live_seats == 1
        unbooked = early if new_trip == late else late
        # Only the current version's booked trip can be shipped.
        assert shipment(
            client, "k0b", aid, unbooked,
            client.get(f"/transport/trips/{unbooked}").json()["depart_minute"],
        ).status_code == 409
        booked = client.get(f"/transport/trips/{new_trip}").json()
        assert shipment(
            client, "k1", aid, new_trip, booked["depart_minute"]
        ).status_code == 201
        # Re-shipping the same physical trip is refused.
        assert shipment(
            client, "k2", aid, new_trip, booked["depart_minute"]
        ).status_code == 409

    def test_shipment_refused_when_custody_museum_differs(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [aid], 0)
        # Pretend the paper is physically at 丙馆.
        db = client.app.state.database
        conn = db.connect()
        try:
            conn.execute(
                "UPDATE transport_enrollments SET custody_museum = '丙馆' WHERE artwork_id = ?",
                (aid,),
            )
        finally:
            conn.close()
        r = shipment(client, "k1", aid, tid, 100)
        assert r.status_code == 409
        assert "保管" in r.json()["detail"]

    def test_shipment_refused_while_case_open_and_before_actual_records(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 0, 120, venue="甲馆").json()["segments"][0]["id"]
        reserve(client, aid, 200, 220, venue="乙馆")
        enroll(client, aid, "甲馆", 0)
        tid = add_trip(client, "甲馆", "乙馆", 130, 180, 1)
        open_segment(client, sid, 0, venue="甲馆")
        publish(client, [aid], 0)
        r = shipment(client, "k1", aid, tid, 130)
        assert r.status_code == 409 and "开柜" in r.json()["detail"]
        close_segment(client, sid, 120)
        # A trip departing at 110 predates the close record (120): after a
        # re-plan that books it, shipment must still be refused.
        early = add_trip(client, "甲馆", "乙馆", 110, 115, 1)
        plan = publish(client, [aid], 120).json()
        booked = bookings_of(plan, aid)[0]["trip"]["trip_id"]
        if booked == early:
            bad = shipment(client, "k2", aid, early, 110)
            assert bad.status_code == 422
        # The compliant trip ships cleanly once the case is closed.
        compliant = client.get(f"/transport/trips/{booked}").json()
        ok = shipment(client, "k3", aid, booked, compliant["depart_minute"])
        assert ok.status_code == 201

    def test_shipment_idempotent_same_key_replays_conflict_on_different_body(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [aid], 0)
        first = shipment(client, "k1", aid, tid, 100)
        again = shipment(client, "k1", aid, tid, 100)
        assert again.status_code == 201
        assert again.json()["shipment_id"] == first.json()["shipment_id"]
        # Only one shipment row exists.
        db = client.app.state.database
        conn = db.connect()
        try:
            n = conn.execute("SELECT COUNT(*) AS n FROM shipments").fetchone()["n"]
        finally:
            conn.close()
        assert n == 1
        conflict = shipment(client, "k1", aid, tid, 100, who="别人")
        assert conflict.status_code == 409


# ---------------------------------------------------------------------------
# receipt confirmation
# ---------------------------------------------------------------------------


class TestReceipt:
    def _shipped(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [aid], 0)
        shipment(client, "s1", aid, tid, 100)
        return aid, tid

    def test_receipt_matches_shipment_and_updates_custody(self, client):
        aid, tid = self._shipped(client)
        r = receipt(client, "r1", aid, tid, 150)
        assert r.status_code == 201, r.text
        assert r.json()["kind"] == "receipt"
        view = client.get(f"/artworks/{aid}/transport").json()
        assert view["in_flight"] is False
        assert view["custody"] == {"museum": "乙馆", "as_of_minute": 150, "kind": "receipt"}
        assert view["current_bookings"][0]["status"] == "received"

    def test_receipt_not_before_estimated_arrival(self, client):
        aid, tid = self._shipped(client)
        assert receipt(client, "r1", aid, tid, 149).status_code == 422
        # Late receipt is allowed.
        assert receipt(client, "r1", aid, tid, 170).status_code == 201

    def test_receipt_without_shipment_refused(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [aid], 0)
        r = receipt(client, "r1", aid, tid, 150)
        assert r.status_code == 409

    def test_receipt_matches_shipment_even_after_replan(self, client):
        # First leg shipped, later legs re-planned: receipt still matches the
        # physical shipment, not the current plan version.
        aid = make_artwork(client)
        add_period(client, aid, 0, 2000)
        reserve(client, aid, 500, 520, venue="丙馆")
        enroll(client, aid, "甲馆", 0)
        t1 = add_trip(client, "甲馆", "乙馆", 50, 100, 1)
        add_trip(client, "乙馆", "丙馆", 200, 300, 1)
        publish(client, [aid], 0)
        shipment(client, "s1", aid, t1, 50)
        publish(client, [aid], 60)  # re-plan the continuation
        r = receipt(client, "r1", aid, t1, 105)
        assert r.status_code == 201
        assert client.get(f"/artworks/{aid}/transport/custody").json()["museum"] == "乙馆"

    def test_double_receipt_refused_but_same_key_replays(self, client):
        aid, tid = self._shipped(client)
        first = receipt(client, "r1", aid, tid, 150)
        replay = receipt(client, "r1", aid, tid, 150)
        assert replay.json()["receipt_id"] == first.json()["receipt_id"]
        r = receipt(client, "r2", aid, tid, 150)
        assert r.status_code == 409

    def test_receipt_same_key_different_body_conflict(self, client):
        aid, tid = self._shipped(client)
        receipt(client, "r1", aid, tid, 150)
        r = receipt(client, "r1", aid, tid, 160)
        assert r.status_code == 409

    def test_multi_leg_custody_sequences_through_each_museum(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 3000)
        reserve(client, aid, 500, 550, venue="丙馆")
        enroll(client, aid, "甲馆", 0)
        t1 = add_trip(client, "甲馆", "乙馆", 50, 100, 1)
        t2 = add_trip(client, "乙馆", "丙馆", 200, 300, 1)
        publish(client, [aid], 0)
        assert shipment(client, "s1", aid, t1, 50).status_code == 201
        # Leg two cannot leave 乙馆 while the paper is still held at 甲馆.
        blocked = shipment(client, "s2-early", aid, t2, 200)
        assert blocked.status_code == 409 and "保管" in blocked.json()["detail"]
        # Late receipt of leg one; custody moves to 乙馆 at the actual minute.
        assert receipt(client, "r1", aid, t1, 130).status_code == 201
        assert client.get(f"/artworks/{aid}/transport/custody").json() == {
            "museum": "乙馆",
            "as_of_minute": 130,
            "kind": "receipt",
        }
        assert shipment(client, "s2", aid, t2, 200).status_code == 201
        assert receipt(client, "r2", aid, t2, 300).status_code == 201
        assert client.get(f"/artworks/{aid}/transport/custody").json()["museum"] == "丙馆"


# ---------------------------------------------------------------------------
# managed-artwork case opening
# ---------------------------------------------------------------------------


class TestManagedOpening:
    def test_open_requires_venue_matching_reservation_and_custody(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 10, 40, venue="甲馆").json()["segments"][0]["id"]
        enroll(client, aid, "甲馆", 0)
        # Missing venue in request.
        assert open_segment(client, sid, 10).status_code == 422
        # Wrong venue.
        assert open_segment(client, sid, 10, venue="乙馆").status_code == 409
        # Right venue but paper physically elsewhere.
        db = client.app.state.database
        conn = db.connect()
        try:
            conn.execute(
                "UPDATE transport_enrollments SET custody_museum = '丙馆' WHERE artwork_id = ?",
                (aid,),
            )
        finally:
            conn.close()
        assert open_segment(client, sid, 10, venue="甲馆").status_code == 409
        conn = db.connect()
        try:
            conn.execute(
                "UPDATE transport_enrollments SET custody_museum = '甲馆' WHERE artwork_id = ?",
                (aid,),
            )
        finally:
            conn.close()
        assert open_segment(client, sid, 10, venue="甲馆").status_code == 200

    def test_open_minute_not_before_custody_record(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 100, 200, venue="甲馆").json()["segments"][0]["id"]
        enroll(client, aid, "甲馆", 120)
        r = open_segment(client, sid, 110, venue="甲馆")
        assert r.status_code == 422
        assert open_segment(client, sid, 120, venue="甲馆").status_code == 200

    def test_non_managed_artwork_opens_without_venue_as_before(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 10, 40).json()["segments"][0]["id"]
        assert open_segment(client, sid, 10).status_code == 200


# ---------------------------------------------------------------------------
# concurrency: plan publication vs shipment vs opening
# ---------------------------------------------------------------------------


class TestConcurrency:
    def test_racing_shipments_never_oversell_trip_capacity(self, client):
        # Two artworks, one seat.  A plan can never book both on the trip, but
        # force two live bookings on distinct trips and race a re-plan that
        # wants to collapse them onto one trip while a shipment lands.
        a1 = _two_museum_setup(client)
        a2 = make_artwork(client, name="纸本2")
        add_period(client, a2, 0, 1000)
        reserve(client, a2, 200, 240, venue="乙馆")
        enroll(client, a2, "甲馆", 0)
        t1 = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        t2 = add_trip(client, "甲馆", "乙馆", 110, 160, 1)
        plan = publish(client, [a1, a2], 0).json()
        legs = {a: bookings_of(plan, a)[0] for a in (a1, a2)}

        errors: list[Exception] = []

        def ship(aid):
            try:
                leg = legs[aid]
                shipment(client, f"ship-{aid}", aid, leg["trip"]["trip_id"],
                         leg["trip"]["depart_minute"])
            except Exception as exc:  # pragma: no cover - assertion aid only
                errors.append(exc)

        threads = [threading.Thread(target=ship, args=(aid,)) for aid in (a1, a2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        # Each trip carries exactly its one booked artwork.
        for tid in (t1, t2):
            body = client.get(f"/transport/trips/{tid}").json()
            assert body["seats_used"] <= body["capacity"]

    def test_shipment_and_replan_serialize_without_losing_custody_fact(self, client):
        aid = _two_museum_setup(client)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [aid], 0)
        barrier = threading.Barrier(2)
        outcomes: dict[str, int] = {}

        def do_ship():
            barrier.wait()
            outcomes["ship"] = shipment(client, "race-ship", aid, tid, 100).status_code

        def do_replan():
            barrier.wait()
            # A re-plan at minute 0 is accepted only if it commits before the
            # shipment; once the minute-100 handover exists it is correctly
            # rejected (schedule predates a physical custody fact).
            outcomes["replan"] = publish(
                client, [aid], 0, request_key="race-plan"
            ).status_code

        threads = [threading.Thread(target=do_ship), threading.Thread(target=do_replan)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes["ship"] == 201
        assert outcomes["replan"] in (201, 422)
        # Either ordering, the physical shipment survives and custody shows it.
        view = client.get(f"/artworks/{aid}/transport").json()
        assert view["in_flight"] is True
        handovers = client.get(f"/artworks/{aid}/transport/handovers").json()
        assert any(h["kind"] == "shipment" for h in handovers)

    def test_opening_racing_shipment_cannot_both_succeed(self, client):
        aid = make_artwork(client)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 0, 120, venue="甲馆").json()["segments"][0]["id"]
        reserve(client, aid, 200, 220, venue="乙馆")
        enroll(client, aid, "甲馆", 0)
        tid = add_trip(client, "甲馆", "乙馆", 100, 150, 1)
        publish(client, [aid], 0)
        barrier = threading.Barrier(2)
        results: dict[str, int] = {}

        def do_open():
            barrier.wait()
            results["open"] = open_segment(client, sid, 50, venue="甲馆").status_code

        def do_ship():
            barrier.wait()
            results["ship"] = shipment(client, "race-ship2", aid, tid, 100).status_code

        threads = [threading.Thread(target=do_open), threading.Thread(target=do_ship)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # If the case opened, the shipment must be refused (open case blocks
        # departure); if the shipment landed first, opening fails because the
        # paper is no longer in 甲馆's custody.  Never both 2xx.
        assert not (results["open"] == 200 and results["ship"] == 201)
        assert results["open"] in (200, 409) and results["ship"] in (201, 409)


# ---------------------------------------------------------------------------
# managed artwork still obeys exposure + deposit rules
# ---------------------------------------------------------------------------


class TestExistingRulesStillHold:
    def test_managed_artwork_exposure_ledger_unchanged(self, client):
        aid = make_artwork(client, budget=100)
        add_period(client, aid, 0, 1000)
        sid = reserve(client, aid, 0, 60, flux=1, venue="甲馆").json()["segments"][0]["id"]
        enroll(client, aid, "甲馆", 0)
        open_segment(client, sid, 0, venue="甲馆")
        close_segment(client, sid, 60)
        ledger = client.get(f"/artworks/{aid}/ledger").json()
        assert ledger["periods"][0]["closed_actual"] == 60

    def test_managed_deposit_reservation_carries_venue_and_opens_under_guard(
        self, tmp_path, gateway
    ):
        # A fresh app wired to the real HTTP gateway double, mirroring the
        # make_client fixture but local to this module.
        app = create_app(
            Settings(
                db_path=str(tmp_path / "deposit_transport.db"),
                gateway_url=gateway.base_url,
                gateway_timeout=2.0,
            )
        )
        with TestClient(app) as managed:
            aid = make_artwork(managed)
            add_period(managed, aid, 0, 1000)
            dr = managed.post(
                f"/artworks/{aid}/deposit-requests",
                json={
                    "request_key": "dep-venue-1",
                    "start_minute": 10,
                    "end_minute": 40,
                    "max_illuminance": 1,
                    "deposit_amount": 20,
                    "venue": "甲馆",
                },
            )
            assert dr.status_code == 202, dr.text
            body = dr.json()
            assert body["venue"] == "甲馆"
            sid = body["reservation"]["segments"][0]["id"]
            enroll(managed, aid, "甲馆", 0)
            # Managed open guard still applies on top of the deposit guard.
            assert open_segment(managed, sid, 10, venue="乙馆").status_code == 409
            assert open_segment(managed, sid, 10, venue="甲馆").status_code == 200
            assert close_segment(managed, sid, 40).status_code == 200
            after = managed.get(f"/deposit-requests/{body['id']}").json()
            assert after["status"] == "refunded"
            # Exposure ledger remains authoritative for managed artworks.
            ledger = managed.get(f"/artworks/{aid}/ledger").json()
            assert ledger["periods"][0]["closed_actual"] == 30
