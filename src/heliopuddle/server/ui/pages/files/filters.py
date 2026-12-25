"""The Files page's filters, parsed from the query string, and the chips that show them."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from enum import StrEnum
from typing import Any, TypeVar

from heliopuddle.server.schemas import AnalysisFilter, FileState
from heliopuddle.server.ui.pages.files.tabs import VIEWS
from heliopuddle.server.ui.shared.errors import BadRequestError
from heliopuddle.server.ui.shared.forms import TRUE_VALUES


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in TRUE_VALUES


_Choice = TypeVar("_Choice", bound=StrEnum)


def _choices(kind: type[_Choice], raw: Sequence[str], name: str) -> tuple[_Choice, ...]:
    """The values of a parameter that may repeat or hold several separated by commas."""
    found: dict[_Choice, None] = {}
    for part in (part.strip() for value in raw for part in value.split(",")):
        if not part:
            continue
        try:
            found[kind(part)] = None
        except ValueError:
            raise BadRequestError(f"Unknown {name} {part!r}.") from None
    return tuple(found)


def _parse_day(value: str, name: str) -> date | None:
    value = value.strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        raise BadRequestError(f"Invalid date for {name}: {value!r} (use YYYY-MM-DD).") from None


def _first_moment(day: date | None) -> datetime | None:
    return datetime.combine(day, time.min, UTC) if day else None


def _last_moment(day: date | None) -> datetime | None:
    return datetime.combine(day, time.max, UTC) if day else None


@dataclass(frozen=True)
class FileFilters:
    """Files page filters (UI-06, UI-12), parsed from GET query parameters.

    Attributes:
        view: the view key (see :data:`VIEWS`).
        paths: path globs (any of); empty for any path.
        states: copy states (any of); empty means the view's states, if any.
        storage_location: only files with a copy here (in ``states`` if set).
        content_from: first content date, inclusive.
        content_to: last content date, inclusive.
        latest_only: only files that are the latest of their series.
        include_deleted: also list deleted files.
        analysis: what file analysis found (any of); empty means the view's, if any.
        data_from: first day of data, inclusive.
        data_to: last day of data, inclusive.
    """

    view: str = "all"
    paths: tuple[str, ...] = ()
    states: tuple[FileState, ...] = ()
    storage_location: str = ""
    content_from: date | None = None
    content_to: date | None = None
    latest_only: bool = False
    include_deleted: bool = False
    analysis: tuple[AnalysisFilter, ...] = ()
    data_from: date | None = None
    data_to: date | None = None

    @classmethod
    def parse(cls, params: Mapping[str, Sequence[str]]) -> FileFilters:
        """Build filters from query parameters (every value of each name).

        Checkboxes are on for ``1``, ``on``, ``true`` or ``yes`` (any case). ``state``
        may repeat or hold comma-separated values; empty values are ignored.

        Args:
            params: query parameter names mapped to their values.

        Returns:
            The parsed filters.

        Raises:
            BadRequestError: an unknown view or state, or a malformed date.
        """

        def first(name: str) -> str:
            values = params.get(name) or [""]
            return values[0]

        view = first("view").strip() or "all"
        if view not in VIEWS:
            raise BadRequestError(f"Unknown view {view!r}.")
        analysis = _choices(AnalysisFilter, params.get("analysis", []), "analysis")
        if analysis and VIEWS[view].analysis:
            view = "all"  # what was chosen, not what the view looks for
        return cls(
            view=view,
            paths=tuple(dict.fromkeys(p for raw in params.get("path", []) if (p := raw.strip()))),
            states=_choices(FileState, params.get("state", []), "state"),
            storage_location=first("storage_location").strip(),
            content_from=_parse_day(first("content_from"), "content_from"),
            content_to=_parse_day(first("content_to"), "content_to"),
            latest_only=_flag(first("latest_only")),
            include_deleted=_flag(first("include_deleted")),
            analysis=analysis,
            data_from=_parse_day(first("data_from"), "data_from"),
            data_to=_parse_day(first("data_to"), "data_to"),
        )

    @property
    def active(self) -> bool:
        """Whether any filter other than the view is set."""
        return replace(self, view="all") != FileFilters()

    @property
    def effective_states(self) -> tuple[FileState, ...]:
        """The states sent to the API: the chosen ones, else the view's."""
        return self.states or VIEWS[self.view].states

    def find_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for :meth:`HelioPuddleClient.find`."""
        states = self.effective_states
        analysis = self.analysis or VIEWS[self.view].analysis
        return {
            "path": self.paths[0] if len(self.paths) == 1 else list(self.paths) or None,
            "latest_only": self.latest_only or self.view == "latest",
            "state": list(states) if states else None,
            "storage_location": self.storage_location or None,
            "content_date_from": _first_moment(self.content_from),
            "content_date_to": _last_moment(self.content_to),
            "include_deleted": self.include_deleted,
            "deleted_only": self.view == "deleted",
            "ignored_from_all_rules": True if self.view == "ignored" else None,
            **({"analysis": list(analysis)} if analysis else {}),
            **({"data_from": _first_moment(self.data_from)} if self.data_from else {}),
            **({"data_to": _last_moment(self.data_to)} if self.data_to else {}),
        }

    def query(self, *, view: bool = True) -> list[tuple[str, str]]:
        """The filters as query parameters, leaving out those not set."""
        params: list[tuple[str, str]] = []
        if view and self.view != "all":
            params.append(("view", self.view))
        params.extend(("path", path) for path in self.paths)
        params.extend(("state", s.value) for s in self.states)
        if self.storage_location:
            params.append(("storage_location", self.storage_location))
        if self.content_from:
            params.append(("content_from", self.content_from.isoformat()))
        if self.content_to:
            params.append(("content_to", self.content_to.isoformat()))
        if self.latest_only:
            params.append(("latest_only", "1"))
        if self.include_deleted:
            params.append(("include_deleted", "1"))
        params.extend(("analysis", found.value) for found in self.analysis)
        if self.data_from:
            params.append(("data_from", self.data_from.isoformat()))
        if self.data_to:
            params.append(("data_to", self.data_to.isoformat()))
        return params


@dataclass(frozen=True)
class Chip:
    """An active filter shown as a removable chip."""

    label: str
    value: str
    remove_url: str


def _days_text(first: date | None, last: date | None) -> str:
    return f"{first or '…'} \u2013 {last or '…'}"


def filter_chips(filters: FileFilters, url: Any) -> list[Chip]:
    """The active filters as chips whose links remove them.

    Args:
        filters: the current filters.
        url: ``url(filters)`` returns the Files URL for other filters (paging reset).

    Returns:
        One chip per set filter (one per state).
    """
    chips: list[Chip] = []
    for path in filters.paths:
        kept = tuple(p for p in filters.paths if p != path)
        chips.append(Chip("Path", path, url(replace(filters, paths=kept))))
    for state in filters.states:
        rest = tuple(s for s in filters.states if s != state)
        chips.append(Chip("State", state.value, url(replace(filters, states=rest))))
    if filters.storage_location:
        chips.append(
            Chip(
                "Storage location",
                filters.storage_location,
                url(replace(filters, storage_location="")),
            )
        )
    if filters.content_from or filters.content_to:
        text = _days_text(filters.content_from, filters.content_to)
        without = replace(filters, content_from=None, content_to=None)
        chips.append(Chip("Content date", text, url(without)))
    if filters.data_from or filters.data_to:
        text = _days_text(filters.data_from, filters.data_to)
        chips.append(Chip("Data from", text, url(replace(filters, data_from=None, data_to=None))))
    for found in filters.analysis:
        others = tuple(a for a in filters.analysis if a != found)
        label = found.value.replace("_", " ")
        chips.append(Chip("Analysis", label, url(replace(filters, analysis=others))))
    if filters.latest_only:
        chips.append(Chip("Latest only", "", url(replace(filters, latest_only=False))))
    if filters.include_deleted:
        chips.append(Chip("Include deleted", "", url(replace(filters, include_deleted=False))))
    return chips
