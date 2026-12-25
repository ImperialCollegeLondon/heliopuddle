"""The period of the Analysis page: quick choices, or any first and last day (UI-19)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from heliopuddle.server.schemas import ProjectAnalysis
from heliopuddle.server.schemas.analysis import FIRST_DAY, LAST_DAY
from heliopuddle.server.ui.shared.errors import BadRequestError
from heliopuddle.server.ui.shared.links import files_url

LATEST = {"30d": 30, "90d": 90, "1y": 365}
CHOICES = (
    ("30d", "Last 30 days"),
    ("90d", "Last 90 days"),
    ("1y", "Last year"),
    ("all", "All time"),
)
_DEFAULT = "90d"


def _today() -> date:
    return datetime.now(UTC).date()


def _day(params: Mapping[str, str], name: str) -> date | None:
    text = params.get(name, "").strip()
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        raise BadRequestError(f"Invalid date for {name}: {text!r} (use YYYY-MM-DD).") from None


@dataclass(frozen=True)
class Period:
    """What was chosen: one of :data:`CHOICES`, own days, or nothing."""

    choice: str = ""
    first: date | None = None
    last: date | None = None

    @classmethod
    def parse(cls, params: Mapping[str, str]) -> Period:
        """Read ``range``, or ``from`` and ``to``, which win over it.

        Raises:
            BadRequestError: an unknown range, no date, or an end before the start.
        """
        first, last = _day(params, "from"), _day(params, "to")
        if any(day and not FIRST_DAY <= day <= LAST_DAY for day in (first, last)):
            raise BadRequestError(f"Choose days between {FIRST_DAY} and {LAST_DAY}.")
        if first and last and first > last:
            raise BadRequestError(f"The first day, {first}, is after the last, {last}.")
        if first or last:
            return cls(first=first, last=last)
        choice = params.get("range", "").strip()
        if choice and choice not in dict(CHOICES):
            raise BadRequestError(f"Unknown range {choice!r}.")
        return cls(choice)

    def request(self) -> dict[str, Any]:
        """The arguments for ``project_analysis``."""
        if self.choice == "all":
            return {"all_time": True}
        if self.choice:
            today = _today()
            return {
                "data_from": today - timedelta(days=LATEST[self.choice] - 1),
                "data_to": today,
            }
        ends = {"data_from": self.first, "data_to": self.last}
        return {name: day for name, day in ends.items() if day}

    def query(self) -> list[tuple[str, str]]:
        """The query parameters that choose it again."""
        pairs = (("range", self.choice), ("from", self.first), ("to", self.last))
        return [(name, str(value)) for name, value in pairs if value]


def files_period(overview: ProjectAnalysis) -> list[tuple[str, str]]:
    """The filter of the Files page for the days that the figures cover."""
    if overview.all_time or overview.first_day is None or overview.last_day is None:
        return []
    return [
        ("data_from", overview.first_day.isoformat()),
        ("data_to", overview.last_day.isoformat()),
    ]


def period_view(period: Period, overview: ProjectAnalysis, base: str) -> dict[str, Any]:
    """What the bar above the figures shows: the choices, the days and a hint."""
    first, last, latest = overview.first_day, overview.last_day, overview.latest_day
    moved = not period.query() and last is not None and last < _today()
    active = period.choice or ("" if period.query() or moved else _DEFAULT)
    hint = ""
    jump = None
    if moved:
        hint = "The last 90 days have no data. These are the 90 days up to the latest data."
    elif not overview.totals.analysed and latest is not None and period.query():
        hint = f"No data in this period. The latest is from {latest}."
        start = latest - timedelta(days=LATEST[_DEFAULT] - 1)
        jump = files_url(base, [("from", start), ("to", latest)])
    return {
        "choices": [
            {
                "label": label,
                "url": files_url(base, Period(key).query()),
                "active": key == active,
            }
            for key, label in CHOICES
        ],
        "own": not active,
        "text": f"{first} to {last}" if first and last else "",
        "first": first,
        "last": last,
        "hint": hint,
        "jump": jump,
        "undated": None if overview.all_time else overview.undated,
        "all_url": files_url(base, Period("all").query()),
    }
