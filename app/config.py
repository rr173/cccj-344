"""Configuration: the museum supplies both illuminance unit and per-period budget."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    """Runtime settings.

    The service deliberately knows no conservation standard: the unit string and
    the budget number are whatever the museum registers for an artwork.  Budget
    is expressed as `unit * minute` (an integer), matching the `illuminance x
    minutes` commitment arithmetic.

    The payment gateway is a separate HTTP service.  It never joins the local
    SQLite transactions; only its operation ids and terminal states are stored.
    """

    db_path: str = "exhibition.db"
    gateway_url: str = "http://127.0.0.1:8081"
    gateway_timeout: float = 5.0

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.environ.get("EXHIBITION_DB", "exhibition.db"),
            gateway_url=os.environ.get("PAYMENT_GATEWAY_URL", "http://127.0.0.1:8081"),
            gateway_timeout=float(os.environ.get("PAYMENT_GATEWAY_TIMEOUT", "5")),
        )
