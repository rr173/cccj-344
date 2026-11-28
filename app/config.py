"""Configuration: the museum supplies both illuminance unit and per-period budget."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    """Runtime settings.

    The service deliberately knows no conservation standard: the unit string and
    the budget number are whatever the museum registers for an artwork.  Budget
    is expressed as `unit * minute` (an integer), matching the `illuminance x
    minutes` commitment arithmetic.
    """

    db_path: str = "exhibition.db"

    @classmethod
    def from_env(cls) -> "Settings":
        import os

        return cls(db_path=os.environ.get("EXHIBITION_DB", "exhibition.db"))
