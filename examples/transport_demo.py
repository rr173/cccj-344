"""Runnable HTTP call examples for cross-museum transport management.

The script boots the real FastAPI app against a temporary SQLite database
(no external payment gateway is needed — the transport flow does not call it)
and walks one artwork through the whole lifecycle:

    enrolment -> trip registration -> venue back-fill -> batch planning
    -> re-planning after an early close -> shipment -> receipt -> custody view

Run it directly:

    python3 -m examples.transport_demo
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def show(title: str, response) -> None:
    print(f"\n=== {title} -> HTTP {response.status_code} ===")
    import json

    print(json.dumps(response.json(), ensure_ascii=False, indent=2))


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="transport-demo-"))
    settings = Settings(db_path=str(tmp / "demo.db"))
    with TestClient(create_app(settings)) as client:
        # 1. Register the artwork and a protection period.
        artwork_id = client.post(
            "/artworks",
            json={"name": "宋人小品", "illuminance_unit": "lux", "budget_per_period": 1000},
        ).json()["id"]
        client.post(
            f"/artworks/{artwork_id}/periods",
            json={"start_minute": 0, "end_minute": 2000},
        )

        # 2. Two future reservations: first at 甲馆, then 乙馆.  The first one
        #    is created without a venue to demonstrate back-fill.
        first = client.post(
            f"/artworks/{artwork_id}/reservations",
            json={"start_minute": 100, "end_minute": 140, "max_illuminance": 1},
        ).json()
        client.post(
            f"/artworks/{artwork_id}/reservations",
            json={
                "start_minute": 400,
                "end_minute": 440,
                "max_illuminance": 1,
                "venue": "乙馆",
            },
        )

        # 3. Enable transport management: one-time custody registration.  The
        #    paper currently sits at 甲馆 as of minute 0.
        show(
            "启用运输管理",
            client.post(
                f"/artworks/{artwork_id}/transport/enroll",
                json={"custody_museum": "甲馆", "as_of_minute": 0},
            ),
        )

        # 4. Back-fill the missing venue on the historical reservation.
        show(
            "补登预约场馆",
            client.put(
                f"/reservations/{first['reservation_id']}/venue",
                json={"venue": "甲馆"},
            ),
        )

        # 5. Register carrier trips, including a 丙馆 transfer option.
        direct = client.post(
            "/transport/trips",
            json={
                "origin_museum": "甲馆",
                "destination_museum": "乙馆",
                "depart_minute": 200,
                "arrive_minute": 260,
                "capacity": 2,
            },
        ).json()["id"]
        client.post(
            "/transport/trips",
            json={
                "origin_museum": "甲馆",
                "destination_museum": "丙馆",
                "depart_minute": 180,
                "arrive_minute": 220,
                "capacity": 1,
            },
        )
        client.post(
            "/transport/trips",
            json={
                "origin_museum": "丙馆",
                "destination_museum": "乙馆",
                "depart_minute": 220,  # same-minute connection allowed
                "arrive_minute": 300,
                "capacity": 1,
            },
        )

        # 6. Publish a batch arrangement at schedule minute 0.
        plan = client.post(
            "/transport/plans",
            json={
                "request_key": "batch-001",
                "artwork_ids": [artwork_id],
                "schedule_minute": 0,
            },
        )
        show("发布运输安排（版本 1）", plan)

        # 7. Origin museum confirms departure at the trip's departure minute.
        trip = client.get(f"/transport/trips/{direct}").json()
        show(
            "发运确认（幂等请求号 ship-001）",
            client.post(
                "/transport/shipments",
                json={
                    "request_key": "ship-001",
                    "artwork_id": artwork_id,
                    "trip_id": direct,
                    "shipped_minute": trip["depart_minute"],
                    "confirmed_by": "甲馆库房主管",
                },
            ),
        )
        # Re-sending the identical request replays the same handover once.
        replay = client.post(
            "/transport/shipments",
            json={
                "request_key": "ship-001",
                "artwork_id": artwork_id,
                "trip_id": direct,
                "shipped_minute": trip["depart_minute"],
                "confirmed_by": "甲馆库房主管",
            },
        )
        print(f"\n同号重送发运 -> HTTP {replay.status_code}（只产生一次交接）")

        # 8. Destination museum confirms receipt at/after the ETA.
        show(
            "签收确认",
            client.post(
                "/transport/receipts",
                json={
                    "request_key": "recv-001",
                    "artwork_id": artwork_id,
                    "trip_id": direct,
                    "received_minute": trip["arrive_minute"],
                    "confirmed_by": "乙馆接收员",
                },
            ),
        )

        # 9. Query the authoritative custody state and full handover trail.
        show("当前保管状态", client.get(f"/artworks/{artwork_id}/transport/custody"))
        show("运输总览（安排版本 + 交接记录）", client.get(f"/artworks/{artwork_id}/transport"))


if __name__ == "__main__":
    main()
