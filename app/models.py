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

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        return self


class OpenRequest(BaseModel):
    opened_at: int
    confirmed_by: str = Field(min_length=1)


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
