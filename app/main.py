"""FastAPI surface for the travelling-exhibition exposure ledger."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import deposits, incidents, service, transport
from .config import Settings
from .db import Database
from .errors import DomainError
from .gateway import PaymentGateway
from .models import (
    ArtworkCreate,
    CloseRequest,
    DepositRequestCreate,
    EnrollCreate,
    GatewayCallback,
    OpenRequest,
    PeriodCreate,
    PlanPublishRequest,
    ReadingCreate,
    ReadingReplace,
    ReceiptRequest,
    ReservationCreate,
    ReservationVenueRequest,
    ShipmentRequest,
    ShortenRequest,
    TripCreate,
    WaterIncidentCreate,
    WaterIncidentRangeUpdate,
    WaterIncidentReleaseRequest,
)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    database = Database(settings.db_path)
    gateway = PaymentGateway(settings.gateway_url, settings.gateway_timeout)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database.init()
        yield

    app = FastAPI(title="Museum Tour Exposure Ledger", version="1.3", lifespan=lifespan)
    app.state.database = database
    app.state.gateway = gateway

    @app.exception_handler(DomainError)
    async def _domain_error(_: Request, exc: DomainError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    def get_conn():
        conn = database.connect()
        try:
            yield conn
        finally:
            conn.close()

    def write_conn():
        conn = database.connect()
        try:
            with service.transaction(conn):
                yield conn
        finally:
            conn.close()
        # Gateway work happens strictly after the SQLite commit and only for
        # operations that have never been POSTed (typically the refund this
        # request just enqueued).  A blocked/slow gateway on an unrelated
        # artwork therefore never holds the database lock or stalls this
        # request; anything left unknown is recovered via the sync endpoints.
        try:
            deposits.drive_unposted(database, gateway)
        except Exception:  # pragma: no cover - sync endpoints recover
            pass

    @app.get("/health")
    def health():
        return {"status": "ok"}

    # -- artworks & periods -------------------------------------------------

    @app.post("/artworks", status_code=201)
    def create_artwork(body: ArtworkCreate, conn=Depends(write_conn)):
        return service.create_artwork(
            conn, body.name, body.illuminance_unit, body.budget_per_period
        )

    @app.get("/artworks/{artwork_id}")
    def read_artwork(artwork_id: int, conn=Depends(get_conn)):
        return dict(service.get_artwork(conn, artwork_id))

    @app.post("/artworks/{artwork_id}/periods", status_code=201)
    def create_period(artwork_id: int, body: PeriodCreate, conn=Depends(write_conn)):
        return service.add_period(conn, artwork_id, body.start_minute, body.end_minute)

    @app.get("/artworks/{artwork_id}/periods")
    def read_periods(artwork_id: int, conn=Depends(get_conn)):
        service.get_artwork(conn, artwork_id)
        return [dict(p) for p in service.list_periods(conn, artwork_id)]

    @app.get("/artworks/{artwork_id}/ledger")
    def read_ledger(artwork_id: int, conn=Depends(get_conn)):
        return service.ledger(conn, artwork_id)

    # -- reservations -------------------------------------------------------

    @app.post("/artworks/{artwork_id}/reservations", status_code=201)
    def create_reservation(artwork_id: int, body: ReservationCreate, conn=Depends(write_conn)):
        return service.create_reservation(
            conn,
            artwork_id,
            body.start_minute,
            body.end_minute,
            body.max_illuminance,
            body.venue,
        )

    @app.get("/artworks/{artwork_id}/reservations")
    def read_reservations(artwork_id: int, conn=Depends(get_conn)):
        return service.list_reservations(conn, artwork_id)

    @app.get("/artworks/{artwork_id}/segments")
    def read_segments(artwork_id: int, conn=Depends(get_conn)):
        service.get_artwork(conn, artwork_id)
        return [service.serialize_segment(conn, s) for s in service.list_segments(conn, artwork_id)]

    # -- case lifecycle -----------------------------------------------------

    @app.get("/segments/{segment_id}")
    def read_segment(segment_id: int, conn=Depends(get_conn)):
        return service.serialize_segment(conn, service.get_segment(conn, segment_id))

    @app.post("/segments/{segment_id}/open")
    def open_segment(segment_id: int, body: OpenRequest, conn=Depends(write_conn)):
        return service.open_segment(
            conn, segment_id, body.opened_at, body.confirmed_by, body.venue
        )

    @app.post("/segments/{segment_id}/readings", status_code=201)
    def add_reading(segment_id: int, body: ReadingCreate, conn=Depends(write_conn)):
        return service.add_reading(
            conn,
            segment_id,
            body.reading_key,
            body.start_minute,
            body.end_minute,
            body.illuminance,
            body.confirmed_by,
        )

    @app.put("/segments/{segment_id}/readings/{reading_key}")
    def replace_reading(
        segment_id: int, reading_key: str, body: ReadingReplace, conn=Depends(write_conn)
    ):
        return service.replace_reading(
            conn,
            segment_id,
            reading_key,
            body.start_minute,
            body.end_minute,
            body.illuminance,
            body.confirmed_by,
        )

    @app.post("/segments/{segment_id}/close")
    def close_segment(segment_id: int, body: CloseRequest, conn=Depends(write_conn)):
        return service.close_segment(conn, segment_id, body.closed_at, body.confirmed_by)

    @app.post("/segments/{segment_id}/shorten")
    def shorten_segment(segment_id: int, body: ShortenRequest, conn=Depends(write_conn)):
        return service.shorten_segment(conn, segment_id, body.new_end_minute)

    @app.post("/segments/{segment_id}/cancel")
    def cancel_segment(segment_id: int, conn=Depends(write_conn)):
        return service.cancel_segment(conn, segment_id)

    @app.post("/artworks/{artwork_id}/reconcile")
    def reconcile(artwork_id: int, conn=Depends(write_conn)):
        service.get_artwork(conn, artwork_id)
        return service.reconcile(conn, artwork_id)

    # -- deposit-backed reservations ---------------------------------------

    @app.post("/artworks/{artwork_id}/deposit-requests", status_code=202)
    def create_deposit_request(artwork_id: int, body: DepositRequestCreate):
        # 202: the request may still be processing; its final state is always
        # queryable and every request ends as exactly one reservation with the
        # money held, or no reservation with nothing held / fully refunded.
        data, _created = deposits.submit_deposit(
            app.state.database,
            app.state.gateway,
            request_key=body.request_key,
            artwork_id=artwork_id,
            start=body.start_minute,
            end=body.end_minute,
            max_illuminance=body.max_illuminance,
            deposit_amount=body.deposit_amount,
            venue=body.venue,
        )
        return data

    @app.get("/deposit-requests")
    def read_all_deposit_requests(conn=Depends(get_conn)):
        rows = deposits.list_deposit_requests(conn)
        return [deposits.serialize_deposit_request(conn, row) for row in rows]

    @app.get("/artworks/{artwork_id}/deposit-requests")
    def read_artwork_deposit_requests(artwork_id: int, conn=Depends(get_conn)):
        service.get_artwork(conn, artwork_id)
        return [
            deposits.serialize_deposit_request(conn, row)
            for row in deposits.list_deposit_requests(conn, artwork_id)
        ]

    @app.get("/deposit-requests/{deposit_request_id}")
    def read_deposit_request(deposit_request_id: int, conn=Depends(get_conn)):
        # Best-effort GET reconciliation before answering, so a refund/charge
        # that already settled on the gateway is reflected immediately without
        # a separate sync call.  Never blocks: only GETs are attempted.
        try:
            deposits.reconcile_submitted(database, gateway, deposit_request_id)
        except Exception:  # pragma: no cover - reads must still succeed
            pass
        return deposits.serialize_deposit_request(
            conn, deposits.get_deposit_request(conn, deposit_request_id)
        )

    @app.post("/deposit-requests/{deposit_request_id}/sync")
    def sync_deposit_request(deposit_request_id: int):
        # Explicit recovery: re-drive this request's unsettled gateway
        # operations. Safe to call repeatedly; converges once the gateway is
        # reachable again.
        return deposits.sync_one(
            app.state.database, app.state.gateway, deposit_request_id
        )

    @app.post("/sync")
    def sync_all():
        # Re-drive every unsettled operation (charges, refunds) and enqueue any
        # refund obligation whose enclosing transaction died early.
        return deposits.drive(app.state.database, app.state.gateway)

    @app.post("/payment-callbacks", status_code=202)
    def payment_callback(body: GatewayCallback):
        # Notifications are hints; the gateway GET remains the authority.
        return deposits.handle_callback(
            app.state.database, app.state.gateway, body.operation_id
        )

    # -- cross-museum transport --------------------------------------------

    @app.post("/transport/trips", status_code=201)
    def create_trip(body: TripCreate, conn=Depends(write_conn)):
        return transport.register_trip(
            conn,
            origin_museum=body.origin_museum,
            destination_museum=body.destination_museum,
            depart_minute=body.depart_minute,
            arrive_minute=body.arrive_minute,
            capacity=body.capacity,
        )

    @app.get("/transport/trips")
    def read_trips(conn=Depends(get_conn)):
        return transport.list_trips(conn)

    @app.get("/transport/trips/{trip_id}")
    def read_trip(trip_id: int, conn=Depends(get_conn)):
        return transport.serialize_trip(conn, transport.get_trip(conn, trip_id))

    @app.post("/artworks/{artwork_id}/transport/enroll", status_code=201)
    def enroll_artwork(artwork_id: int, body: EnrollCreate, conn=Depends(write_conn)):
        return transport.enroll_artwork(
            conn, artwork_id, body.custody_museum, body.as_of_minute
        )

    @app.get("/artworks/{artwork_id}/transport")
    def read_transport_view(artwork_id: int, conn=Depends(get_conn)):
        service.get_artwork(conn, artwork_id)
        if not transport.is_enrolled(conn, artwork_id):
            return {"artwork_id": artwork_id, "enrolled": False}
        return transport.transport_view(conn, artwork_id)

    @app.get("/artworks/{artwork_id}/transport/handovers")
    def read_handovers(artwork_id: int, conn=Depends(get_conn)):
        service.get_artwork(conn, artwork_id)
        return transport.list_handovers(conn, artwork_id)

    @app.get("/artworks/{artwork_id}/transport/custody")
    def read_custody(artwork_id: int, conn=Depends(get_conn)):
        service.get_artwork(conn, artwork_id)
        return transport.current_custody(conn, artwork_id)

    @app.put("/reservations/{reservation_id}/venue")
    def put_reservation_venue(
        reservation_id: int, body: ReservationVenueRequest, conn=Depends(write_conn)
    ):
        return transport.set_reservation_venue(conn, reservation_id, body.venue)

    @app.post("/transport/plans", status_code=201)
    def publish_transport_plan(body: PlanPublishRequest, conn=Depends(write_conn)):
        # Whole-batch semantics: either a new version is published for every
        # artwork in the batch, or this transaction rolls back and every prior
        # arrangement stays in force.
        return transport.publish_plan(
            conn,
            request_key=body.request_key,
            artwork_ids=body.artwork_ids,
            schedule_minute=body.schedule_minute,
        )

    @app.get("/transport/plans")
    def read_transport_plans(conn=Depends(get_conn)):
        return transport.list_plans(conn)

    @app.get("/artworks/{artwork_id}/transport/plans")
    def read_artwork_transport_plans(artwork_id: int, conn=Depends(get_conn)):
        service.get_artwork(conn, artwork_id)
        return transport.list_plans(conn, artwork_id)

    @app.post("/transport/shipments", status_code=201)
    def create_shipment(body: ShipmentRequest, conn=Depends(write_conn)):
        return transport.confirm_shipment(
            conn,
            request_key=body.request_key,
            artwork_id=body.artwork_id,
            trip_id=body.trip_id,
            shipped_minute=body.shipped_minute,
            confirmed_by=body.confirmed_by,
        )

    @app.post("/transport/receipts", status_code=201)
    def create_receipt(body: ReceiptRequest, conn=Depends(write_conn)):
        return transport.confirm_receipt(
            conn,
            request_key=body.request_key,
            artwork_id=body.artwork_id,
            trip_id=body.trip_id,
            received_minute=body.received_minute,
            confirmed_by=body.confirmed_by,
        )

    # -- water-leak incident isolation --------------------------------------

    @app.post("/water-incidents", status_code=201)
    def create_water_incident(body: WaterIncidentCreate, conn=Depends(write_conn)):
        return incidents.create_incident(
            conn,
            incident_number=body.incident_number,
            museum=body.museum,
            start_minute=body.start_minute,
            end_minute=body.end_minute,
            registered_by=body.registered_by,
        )

    @app.get("/water-incidents")
    def read_water_incidents(conn=Depends(get_conn)):
        return incidents.list_incidents(conn)

    @app.get("/water-incidents/{incident_id}")
    def read_water_incident(incident_id: int, conn=Depends(get_conn)):
        return incidents.incident_query(conn, incident_id)

    @app.put("/water-incidents/{incident_id}/range")
    def update_water_incident_range(
        incident_id: int, body: WaterIncidentRangeUpdate, conn=Depends(write_conn)
    ):
        return incidents.revise_incident(
            conn,
            incident_id,
            start_minute=body.start_minute,
            end_minute=body.end_minute,
            registered_by=body.registered_by,
        )

    @app.post("/water-incidents/{incident_id}/releases", status_code=201)
    def release_water_incident_basis(
        incident_id: int, body: WaterIncidentReleaseRequest, conn=Depends(write_conn)
    ):
        # Resolve the artwork through the basis id in the current query.  A
        # stale/unknown id is rejected before any release row is written.
        incidents.parse_basis_identifier(body.basis_id)
        # Materialise current identifiers in this write transaction, then find
        # the supplied basis.  A stale/unknown id is rejected before a release.
        query = incidents.incident_query(conn, incident_id)
        artwork_id = next(
            (
                basis["artwork_id"]
                for item in query["artworks"]
                for basis in item["bases"]
                if basis["basis_id"] == body.basis_id
            ),
            None,
        )
        if artwork_id is None:
            raise DomainError(409, "待检依据已过期或当前不再命中，不能凭该标识放行")
        return incidents.confirm_release(
            conn,
            incident_id=incident_id,
            artwork_id=artwork_id,
            basis_id=body.basis_id,
            confirmed_by=body.confirmed_by,
        )

    @app.get("/artworks/{artwork_id}/water-incidents")
    def read_artwork_water_incidents(artwork_id: int, conn=Depends(get_conn)):
        return incidents.artwork_incidents(conn, artwork_id)

    return app


app = create_app()
