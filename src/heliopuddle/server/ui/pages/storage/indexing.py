"""The words for what indexing a storage location is doing (UI-17)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from heliopuddle.server.schemas import IndexCounts, IndexResult, IndexStatus
from heliopuddle.server.schemas.indexing import open_problems
from heliopuddle.server.ui.shared.format import number, relative_time

ACTIVE_REFRESH_S = 5
IDLE_REFRESH_S = 10
"""How often the page asks again (``hp.js``)."""

_PHASES = {
    "prune": "Dropping files that the patterns no longer select",
    "files": "Checking files",
    "expired": "Repairing interrupted operations",
    "removals": "Looking for files that are gone",
    "pending": "Verifying files that were left pending",
    "deleting": "Finishing deletes that were left halfway",
}
_COUNTS = {
    "listed": "files checked",
    "added": "added",
    "changed": "changed",
    "removed": "removed",
    "missing": "missing",
    "unknown": "unknown",
    "failed": "problems",
    "skipped": "left for the next index",
    "excluded": "excluded by the patterns",
    "pruned": "no longer selected",
    "swept": "temporary files settled",
    "reverified": "verified again",
    "repaired": "operations repaired",
}


def index_view(status: IndexStatus) -> dict[str, Any]:
    """What the index card shows: a pill, a sentence, counts and problems.

    Args:
        status: the storage location's ``index`` from the API.
    """
    current = status if status.started_at is not None else status.last
    failed, problems = 0, []
    if current is not None:
        failed, problems = open_problems(
            current.scope, current.counts, current.problems, status.last_all
        )
    tone, label = _pill(status, failed)
    return {
        "status": status,
        "tone": tone,
        "label": label,
        "sentence": _sentence(status),
        "counts": _count_rows(current.counts) if current else [],
        "failed": failed,
        "problems": problems,
        "active": status.state in ("running", "waiting"),
        "refresh": ACTIVE_REFRESH_S if status.state in ("running", "waiting") else IDLE_REFRESH_S,
    }


def _pill(status: IndexStatus, problems: int) -> tuple[str, str]:
    if status.state in ("running", "waiting"):
        percent = "" if status.percent is None else f" {status.percent}%"
        return "pending", f"indexing{percent}"
    if status.state == "failed":
        return "missing", "index failed"
    if status.state == "retrying":
        return "unknown", "index retrying"
    if status.state == "stalled":
        return "unknown", "index stopped"
    if status.state == "never":
        return "none", "never indexed"
    if problems:
        return "unknown", "indexed with problems"
    return "available", "indexed"


def _sentence(status: IndexStatus) -> str:
    if status.state == "never":
        return "This storage location has not been indexed yet."
    if status.state == "finished":
        return _finished(status.last) if status.last else "The last index finished."
    what = "the recent folders" if status.scope == "recent" else "everything"
    if status.state == "running":
        return f"{_PHASES[status.phase or 'files']} (indexing {what})."
    if status.state == "waiting":
        return "The last run used up its time; the next one starts now and continues there."
    if status.state == "stalled":
        return (
            f"The last run stopped {relative_time(status.updated_at)} without finishing. "
            + _continued(status)
        )
    if status.state == "retrying":
        return (
            f"The last run failed {relative_time(status.updated_at)}. "
            "It is tried again within 5 minutes, from where it stopped."
        )
    return f"The last run failed {relative_time(status.updated_at)}. {_continued(status)}"


def _continued(status: IndexStatus) -> str:
    """What continues an index that stopped: a schedule for what it looks at, or a person."""
    recent = status.scope == "recent" and status.recent_schedule
    if status.schedule or recent:
        return "The next scheduled index continues where it stopped."
    return "No schedule continues it: press an index button to go on where it stopped."


def _finished(last: IndexResult) -> str:
    what = "the recent folders" if last.scope == "recent" else "everything"
    runs = "1 run" if last.runs == 1 else f"{last.runs} runs"
    took = _took(last.finished_at - last.started_at)
    return f"Indexed {what} {relative_time(last.finished_at)}, in {took} and {runs}."


def _took(value: timedelta) -> str:
    seconds = int(value.total_seconds())
    if seconds < 120:
        return f"{seconds} s"
    minutes = seconds // 60
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h {minutes % 60} min"


def _count_rows(counts: IndexCounts) -> list[tuple[str, str]]:
    """The counts worth showing: files checked always, the others when not zero."""
    return [
        (number(value), "problem" if name == "failed" and value == 1 else label)
        for name, label in _COUNTS.items()
        if (value := getattr(counts, name)) or name == "listed"
    ]
