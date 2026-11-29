"""Request payloads.  All illuminance/budget numbers are integers supplied by the museum."""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class ArtworkCreate(BaseModel):
    name: str = Field(min_length=1)
    illuminance_unit: str = Field(min_length=1)
    budget_per_period: int = Field(ge=0)


class PeriodCreate(BaseModel):
    start_minute: int
    end_minute: int

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        return self


class ReservationCreate(BaseModel):
    start_minute: int
    end_minute: int
    max_illuminance: int = Field(ge=0)
    # Optional fixed museum for later case opening / transport planning.
    # Ignored by artworks not under transport management.
    venue: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        return self


class OpenRequest(BaseModel):
    opened_at: int
    confirmed_by: str = Field(min_length=1)
    # Required for transport-managed artworks; optional for the historical
    # non-managed flow, whose behaviour is unchanged.
    venue: str | None = Field(default=None, min_length=1)


class ReadingCreate(BaseModel):
    reading_key: str = Field(min_length=1)
    start_minute: int
    end_minute: int
    illuminance: int = Field(ge=0)
    confirmed_by: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        return self


class ReadingReplace(BaseModel):
    start_minute: int
    end_minute: int
    illuminance: int = Field(ge=0)
    confirmed_by: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        return self


class CloseRequest(BaseModel):
    closed_at: int
    confirmed_by: str = Field(min_length=1)


class ShortenRequest(BaseModel):
    new_end_minute: int


class DepositRequestCreate(BaseModel):
    # Client-chosen idempotency key: same key + same body returns the same
    # business request; the same key with a different body is rejected.
    request_key: str = Field(min_length=1)
    start_minute: int
    end_minute: int
    max_illuminance: int = Field(ge=0)
    deposit_amount: int = Field(ge=1)  # positive integer deposit
    # Optional fixed museum (see ReservationCreate.venue).
    venue: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        return self


class GatewayCallback(BaseModel):
    # The gateway may send only the operation id; notifications can repeat,
    # arrive out of order or be lost.
    operation_id: str = Field(min_length=1)


# ---------------------------------------------------------------------------
# cross-museum transport
# ---------------------------------------------------------------------------


class TripCreate(BaseModel):
    origin_museum: str = Field(min_length=1)
    destination_museum: str = Field(min_length=1)
    depart_minute: int
    arrive_minute: int
    capacity: int = Field(ge=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.arrive_minute <= self.depart_minute:
            raise ValueError("arrive_minute must be greater than depart_minute")
        if self.origin_museum == self.destination_museum:
            raise ValueError("origin_museum must differ from destination_museum")
        return self


class EnrollCreate(BaseModel):
    custody_museum: str = Field(min_length=1)
    as_of_minute: int


class PlanPublishRequest(BaseModel):
    # Client idempotency key for the batch publication; optional.
    request_key: str | None = Field(default=None, min_length=1)
    artwork_ids: list[int] = Field(min_length=1)
    schedule_minute: int


class ReservationVenueRequest(BaseModel):
    venue: str = Field(min_length=1)


class ShipmentRequest(BaseModel):
    request_key: str = Field(min_length=1)
    artwork_id: int
    trip_id: int
    shipped_minute: int
    confirmed_by: str = Field(min_length=1)


class ReceiptRequest(BaseModel):
    request_key: str = Field(min_length=1)
    artwork_id: int
    trip_id: int
    received_minute: int
    confirmed_by: str = Field(min_length=1)


# ---------------------------------------------------------------------------
# water-leak incident isolation
# ---------------------------------------------------------------------------


class WaterIncidentCreate(BaseModel):
    incident_number: str = Field(min_length=1)
    museum: str = Field(min_length=1)
    start_minute: int
    end_minute: int
    registered_by: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        return self


class WaterIncidentRangeUpdate(BaseModel):
    start_minute: int
    end_minute: int
    registered_by: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        return self


class WaterIncidentReleaseRequest(BaseModel):
    basis_id: str = Field(min_length=1)
    confirmed_by: str = Field(min_length=1)
