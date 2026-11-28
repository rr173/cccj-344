"""FastAPI surface for the travelling-exhibition exposure ledger."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import service
from .config import Settings
from .db import Database
from .errors import DomainError
from .models import (
    ArtworkCreate,
    CloseRequest,
    OpenRequest,
    PeriodCreate,
    ReadingCreate,
    ReadingReplace,
    ReservationCreate,
    ShortenRequest,
)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    database = Database(settings.db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database.init()
        yield

    app = FastAPI(title="Museum Tour Exposure Ledger", version="1.0", lifespan=lifespan)
    app.state.database = database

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
            conn, artwork_id, body.start_minute, body.end_minute, body.max_illuminance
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
        return service.open_segment(conn, segment_id, body.opened_at, body.confirmed_by)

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

    return app


app = create_app()
