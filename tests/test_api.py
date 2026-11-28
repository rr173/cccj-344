"""End-to-end tests over the HTTP API with a temporary SQLite database."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(Settings(db_path=str(tmp_path / "test.db")))
    with TestClient(app) as c:
        yield c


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


def reserve(client, artwork_id, start, end, flux=1):
    return client.post(
        f"/artworks/{artwork_id}/reservations",
        json={"start_minute": start, "end_minute": end, "max_illuminance": flux},
    )


def ledger(client, artwork_id):
    r = client.get(f"/artworks/{artwork_id}/ledger")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# budget / periods / admission
# ---------------------------------------------------------------------------


def test_artwork_keeps_museum_supplied_unit_and_budget(client):
    artwork_id = make_artwork(client, budget=777, unit="μW/lm")
    row = client.get(f"/artworks/{artwork_id}").json()
    assert row["illuminance_unit"] == "μW/lm"
    assert row["budget_per_period"] == 777


def test_reservation_uses_max_illuminance_times_minutes(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    r = reserve(client, artwork_id, 10, 40, flux=3)
    assert r.status_code == 201, r.text
    body = r.json()
    assert len(body["segments"]) == 1
    assert body["segments"][0]["commitment"] == 90
    assert ledger(client, artwork_id)["periods"][0]["used"] == 90


def test_over_budget_reservation_rejected_as_a_whole(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    assert reserve(client, artwork_id, 0, 50, flux=2).status_code == 201
    assert reserve(client, artwork_id, 100, 110, flux=5).status_code == 409
    # First reservation is untouched, nothing partially written.
    assert len(client.get(f"/artworks/{artwork_id}/segments").json()) == 1


def test_planned_range_must_lie_inside_registered_periods(client):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 100)
    add_period(client, artwork_id, 200, 300)
    r = reserve(client, artwork_id, 50, 220, flux=1)
    assert r.status_code == 422
    assert "保护期" in r.json()["detail"]
    # Nothing was split out of a rejected request.
    assert client.get(f"/artworks/{artwork_id}/segments").json() == []


def test_reservation_split_at_period_boundary_and_no_carryover(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 50)
    add_period(client, artwork_id, 50, 100)
    r = reserve(client, artwork_id, 30, 70, flux=2)
    assert r.status_code == 201, r.text
    segments = r.json()["segments"]
    assert [(s["period_id"], s["start_minute"], s["end_minute"]) for s in segments] == [
        (1, 30, 50),
        (2, 50, 70),
    ]
    # 40 in each period, both exactly at budget; the earlier period's unused
    # room was not transferred.
    periods = ledger(client, artwork_id)["periods"]
    assert [p["used"] for p in periods] == [40, 40]
    assert [p["remaining"] for p in periods] == [60, 60]


def test_boundary_leftover_is_not_transferable(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 50)
    add_period(client, artwork_id, 50, 100)
    assert reserve(client, artwork_id, 0, 10, flux=1).status_code == 201  # uses 10 in p1
    # p2 has a fresh 100 budget regardless of p1's 90 left over.
    assert reserve(client, artwork_id, 50, 100, flux=2).status_code == 201
    assert reserve(client, artwork_id, 10, 40, flux=4).status_code == 409  # p1 -> 130


def test_same_object_cannot_commit_two_overlapping_segments(client):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 1000)
    assert reserve(client, artwork_id, 10, 50, flux=1).status_code == 201
    assert reserve(client, artwork_id, 40, 60, flux=1).status_code == 409
    assert reserve(client, artwork_id, 50, 60, flux=1).status_code == 201  # half-open


def test_cancel_or_shorten_only_before_start(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    sid = reserve(client, artwork_id, 0, 50, flux=1).json()["segments"][0]["id"]
    r = client.post(f"/segments/{sid}/shorten", json={"new_end_minute": 20})
    assert r.status_code == 200 and r.json()["commitment"] == 20
    assert client.post(f"/segments/{sid}/cancel").status_code == 200
    assert ledger(client, artwork_id)["periods"][0]["used"] == 0


# ---------------------------------------------------------------------------
# open / readings / close
# ---------------------------------------------------------------------------


def open_segment(client, sid, at, who="值班员甲"):
    return client.post(f"/segments/{sid}/open", json={"opened_at": at, "confirmed_by": who})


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
        f"/segments/{sid}/close", json={"closed_at": at, "confirmed_by": "值班员丙"}
    )


def test_closed_actual_charges_unmeasured_minutes_at_committed_max(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    sid = reserve(client, artwork_id, 0, 60, flux=1).json()["segments"][0]["id"]
    assert open_segment(client, sid, 0).status_code == 200
    assert add_reading(client, sid, "a", 10, 20, 0).status_code == 201
    r = close_segment(client, sid, 60)
    assert r.status_code == 200, r.text
    # measured 10 min at 0 + 50 unmeasured min at 1 = 50
    assert r.json()["actual_exposure"] == 50
    assert ledger(client, artwork_id)["periods"][0]["closed_actual"] == 50


def test_open_segment_keeps_full_commitment_until_closed(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    sid = reserve(client, artwork_id, 0, 100, flux=1).json()["segments"][0]["id"]
    open_segment(client, sid, 0)
    add_reading(client, sid, "early", 0, 10, 0)
    p = ledger(client, artwork_id)["periods"][0]
    assert p["open_charged"] == 100  # the whole commitment, not just the low slice
    assert p["remaining"] == 0
    # Cannot cancel, cannot pretend it closed early.
    assert client.post(f"/segments/{sid}/cancel").status_code == 409
    assert client.post(f"/segments/{sid}/shorten", json={"new_end_minute": 10}).status_code == 409


def test_readings_cannot_go_negative_overlap_or_exceed_segment(client):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 1000)
    sid = reserve(client, artwork_id, 100, 200, flux=1).json()["segments"][0]["id"]
    assert open_segment(client, sid, 100).status_code == 200
    assert add_reading(client, sid, "a", 110, 130, 2).status_code == 201
    assert add_reading(client, sid, "neg", 130, 140, -1).status_code == 422
    assert add_reading(client, sid, "overlap", 120, 150, 1).status_code == 409
    assert add_reading(client, sid, "late", 190, 210, 1).status_code == 422
    assert add_reading(client, sid, "early", 90, 110, 1).status_code == 422


def test_reading_revision_replaces_and_never_creates_negative_balance(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    sid = reserve(client, artwork_id, 0, 100, flux=1).json()["segments"][0]["id"]
    open_segment(client, sid, 0)
    add_reading(client, sid, "a", 0, 100, 5)
    # A correction may lower the recorded illuminance.
    r = client.put(
        f"/segments/{sid}/readings/a",
        json={
            "start_minute": 0,
            "end_minute": 100,
            "illuminance": 0,
            "confirmed_by": "值班员丁",
        },
    )
    assert r.status_code == 200 and r.json()["revision"] == 2
    # A correction cannot widen past the segment.
    assert (
        client.put(
            f"/segments/{sid}/readings/a",
            json={
                "start_minute": 0,
                "end_minute": 101,
                "illuminance": 0,
                "confirmed_by": "值班员丁",
            },
        ).status_code
        == 422
    )
    assert ledger(client, artwork_id)["periods"][0]["remaining"] >= 0


def test_closing_rejects_readings_past_close_and_time_outside_segment(client):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 1000)
    sid = reserve(client, artwork_id, 100, 200, flux=1).json()["segments"][0]["id"]
    assert open_segment(client, sid, 99).status_code == 422  # before segment start
    assert open_segment(client, sid, 100).status_code == 200
    add_reading(client, sid, "a", 100, 180, 1)
    assert close_segment(client, sid, 170).status_code == 409  # reading past close
    assert close_segment(client, sid, 250).status_code == 422  # close past segment
    assert close_segment(client, sid, 180).status_code == 200


# ---------------------------------------------------------------------------
# over-budget reconciliation
# ---------------------------------------------------------------------------


def test_actual_over_commitment_stops_whole_reservations_in_order(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    # Reservation order: R1 is opened and its actual blows the budget; R2 and
    # R3 were each admitted against the original commitment.
    r1 = reserve(client, artwork_id, 0, 10, flux=1).json()["segments"][0]["id"]  # 10
    r2 = reserve(client, artwork_id, 10, 50, flux=1).json()["segments"][0]["id"]  # 40
    r3 = reserve(client, artwork_id, 50, 80, flux=1).json()["segments"][0]["id"]  # 30
    assert open_segment(client, r1, 0).status_code == 200
    add_reading(client, r1, "hot", 0, 10, 20)  # 200 actual, far over committed 10
    close_segment(client, r1, 10)
    # Used = 200 > 100: both later reservations stop whole.
    statuses = {
        s["id"]: s["status"] for s in client.get(f"/artworks/{artwork_id}/segments").json()
    }
    assert statuses[r1] == "closed"
    assert statuses[r2] == "suspended"
    assert statuses[r3] == "suspended"


def test_stopping_whole_reservation_uses_its_other_period_too(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 100)
    add_period(client, artwork_id, 100, 200)
    # Straddles the boundary: 50 in p1, 50 in p2.  Admitted first.
    straddle = reserve(client, artwork_id, 50, 150, flux=1).json()
    first, second = [s["id"] for s in straddle["segments"]]
    hot = reserve(client, artwork_id, 0, 5, flux=10).json()["segments"][0]["id"]  # p1 50
    open_segment(client, hot, 0)
    add_reading(client, hot, "x", 0, 5, 12)  # 60 actual, over its 50 commitment
    close_segment(client, hot, 5)
    statuses = {
        s["id"]: s["status"] for s in client.get(f"/artworks/{artwork_id}/segments").json()
    }
    # p1 used 60, first piece needs 50 -> 110 > 100: whole reservation stops
    # even though p2 had ample room.
    assert statuses[first] == "suspended"
    assert statuses[second] == "suspended"


def test_greedy_keeps_later_segment_when_one_does_not_fit(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    hot = reserve(client, artwork_id, 0, 5, flux=1).json()["segments"][0]["id"]  # 5
    big = reserve(client, artwork_id, 5, 35, flux=3).json()["segments"][0]["id"]  # 90
    small = reserve(client, artwork_id, 35, 40, flux=1).json()["segments"][0]["id"]  # 5
    # All three were admitted against 100 total commitment.
    open_segment(client, hot, 0)
    add_reading(client, hot, "x", 0, 5, 8)  # 40 actual
    close_segment(client, hot, 5)
    segments = {s["id"]: s for s in client.get(f"/artworks/{artwork_id}/segments").json()}
    # 40 used; big needs 90 -> no; small needs 5 -> 45 <= 100 -> kept.
    assert segments[big]["status"] == "suspended"
    assert segments[small]["status"] == "reserved"


def test_suspended_never_revives_automatically(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    hot = reserve(client, artwork_id, 0, 5, flux=10).json()["segments"][0]["id"]  # 50
    later = reserve(client, artwork_id, 5, 10, flux=10).json()["segments"][0]["id"]  # 50
    # Both admitted (5 + 50 + 50 > 100? no: 50+50 = 100 exactly).
    open_segment(client, hot, 0)
    add_reading(client, hot, "x", 0, 5, 20)  # 100 actual, over 50 committed
    close_segment(client, hot, 5)  # used 100 -> later suspended
    db = client.app.state.database
    conn = db.connect()
    try:
        conn.execute("UPDATE segments SET max_illuminance = 1 WHERE id = ?", (hot,))
    finally:
        conn.close()
    assert client.post(f"/artworks/{artwork_id}/reconcile").json()["suspended_segments"] == []
    statuses = {
        s["id"]: s["status"] for s in client.get(f"/artworks/{artwork_id}/segments").json()
    }
    assert statuses[later] == "suspended"


def test_suspended_segment_cannot_be_opened_and_reservation_reports_it(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    hot = reserve(client, artwork_id, 0, 5, flux=10).json()["segments"][0]["id"]  # 50
    stopped = reserve(client, artwork_id, 5, 10, flux=10).json()["segments"][0]["id"]  # 50
    open_segment(client, hot, 0)
    add_reading(client, hot, "x", 0, 5, 20)  # 100 actual
    close_segment(client, hot, 5)
    assert open_segment(client, stopped, 5).status_code == 409
    reservations = client.get(f"/artworks/{artwork_id}/reservations").json()
    assert [r["status"] for r in reservations] == ["completed", "suspended"]


def test_correcting_reading_on_closed_segment_rechecks_same_balance(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    first = reserve(client, artwork_id, 0, 10, flux=5).json()["segments"][0]["id"]  # 50
    later = reserve(client, artwork_id, 10, 20, flux=5).json()["segments"][0]["id"]  # 50
    open_segment(client, first, 0)
    add_reading(client, first, "a", 0, 10, 5)
    close_segment(client, first, 10)  # exactly 50, later keeps its 50 -> 100
    assert ledger(client, artwork_id)["periods"][0]["used"] == 100
    # A downward correction frees room, but the reserved segment was never
    # stopped, so nothing changes; an upward correction pushes it out.
    client.put(
        f"/segments/{first}/readings/a",
        json={
            "start_minute": 0,
            "end_minute": 10,
            "illuminance": 8,
            "confirmed_by": "值班员丁",
        },
    )
    statuses = {
        s["id"]: s["status"] for s in client.get(f"/artworks/{artwork_id}/segments").json()
    }
    assert statuses[later] == "suspended"
    assert ledger(client, artwork_id)["periods"][0]["used"] == 80 + 0 + 0


def test_open_segment_in_overbudget_period_is_flagged_not_closed(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    sid = reserve(client, artwork_id, 0, 100, flux=1).json()["segments"][0]["id"]
    open_segment(client, sid, 0)
    add_reading(client, sid, "x", 0, 100, 2)  # measured 200 > budget
    body = client.get(f"/segments/{sid}").json()
    assert body["status"] == "open"
    assert body["manual_review"] is True
    # Opening another segment is refused because the shared actual/committed
    # balance is already over budget.
    other = reserve(client, artwork_id, 200, 210, flux=1)
    assert other.status_code == 409


def test_open_refused_when_real_balance_lacks_room(client):
    artwork_id = make_artwork(client, budget=100)
    add_period(client, artwork_id, 0, 1000)
    first = reserve(client, artwork_id, 0, 100, flux=1).json()["segments"][0]["id"]
    # Force an over-budget open segment by lowering budget directly, then try
    # to open a reserved segment.
    open_segment(client, first, 0)
    add_reading(client, first, "x", 0, 100, 2)
    db = client.app.state.database
    conn = db.connect()
    try:
        conn.execute("UPDATE artworks SET budget_per_period = 50 WHERE id = ?", (artwork_id,))
    finally:
        conn.close()
    second = client.post(
        f"/artworks/{artwork_id}/reservations",
        json={"start_minute": 300, "end_minute": 310, "max_illuminance": 1},
    )
    # Admission already sees the over-budget usage and refuses.
    assert second.status_code == 409


def test_opening_requires_reserved_and_one_open_case_per_object(client):
    artwork_id = make_artwork(client, budget=1000)
    add_period(client, artwork_id, 0, 1000)
    a = reserve(client, artwork_id, 0, 100, flux=1).json()["segments"][0]["id"]
    b = reserve(client, artwork_id, 100, 200, flux=1).json()["segments"][0]["id"]
    assert open_segment(client, a, 0).status_code == 200
    assert open_segment(client, a, 5).status_code == 409  # already open
    assert open_segment(client, b, 100).status_code == 409  # another open case
    assert close_segment(client, a, 100).status_code == 200
    assert open_segment(client, b, 100).status_code == 200
