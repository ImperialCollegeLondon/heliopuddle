"""Project-summary helpers used by the home, Overview, Files and Storage pages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from heliopuddle.server.schemas import FileState
from heliopuddle.server.ui.shared.states import IN_PROGRESS


def view_counts(summary: Any) -> dict[str, int]:
    """Counts for the view tabs from a project summary (API-17)."""
    return {
        "all": summary.files,
        "latest": summary.latest_files,
        "attention": summary.views.needs_attention,
        "progress": summary.views.in_progress,
        "ignored": summary.views.ignored,
        "deleted": summary.deleted_files,
        "issues": summary.views.data_issues,
    }


@dataclass(frozen=True)
class Cell:
    """One heatmap cell or bar segment."""

    state: str
    label: str
    count: int
    share: float = 0.0
    url: str | None = None


@dataclass(frozen=True)
class AttentionItem:
    """One "needs attention" entry: copies in one state, an index, or files with data issues."""

    project: str
    storage_location: str
    state: str
    title: str
    note: str
    url: str
    tone: str


_NOTES = {
    FileState.UNKNOWN: "changed outside heliopuddle, or could not be read",
    FileState.MISSING: "not found by the last index",
}
_INDEX_TROUBLE = {
    "failed": "also when tried again; the next index continues",
    "stalled": "without finishing; the next index continues",
}


def attention_items(
    summary: Any, link: Any, storage_link: Any, analysis_url: str, *, include_progress: bool = False
) -> list[AttentionItem]:
    """What needs someone, per storage location: its index first, then missing, unknown copies.

    Args:
        summary: a project summary (API-17).
        link: ``link(view, storage_location, state)`` gives the Files URL.
        storage_link: ``storage_link(storage_location)`` gives its page.
        analysis_url: the project's Analysis page.
        include_progress: also list copies in progress (pending, overwriting, deleting).

    Returns:
        Entries with a non-zero count.
    """
    items = [
        item
        for sl in summary.storage_locations
        for item in _index_items(summary.project, sl, storage_link(sl.name))
    ]
    items += _analysis_items(summary, link, analysis_url)
    groups: list[tuple[str, tuple[FileState, ...]]] = [
        ("attention", (FileState.MISSING, FileState.UNKNOWN))
    ]
    if include_progress:
        groups.append(("progress", IN_PROGRESS))
    for view, states in groups:
        for state in states:
            for sl in summary.storage_locations:
                count = sl.states.get(state, 0)
                if count:
                    items.append(
                        AttentionItem(
                            summary.project,
                            sl.name,
                            state.value,
                            f"{count:,} {state.value} {_noun(count)} on {sl.name}",
                            _NOTES.get(state, "work in progress"),
                            link(view, sl.name, state.value),
                            state.value,
                        )
                    )
    return items


def _analysis_items(summary: Any, link: Any, analysis_url: str) -> list[AttentionItem]:
    """The files in which file analysis found something."""
    totals = summary.analysis
    if totals is None:
        return []
    items = []
    if summary.analysis_state in _INDEX_TROUBLE:
        what = "failed" if summary.analysis_state == "failed" else "stopped"
        text = f"The last file analysis {what}"
        note = "the next change of a file continues it"
        items.append(
            AttentionItem(summary.project, "", "failed", text, note, analysis_url, "missing")
        )
    if not totals.issues:
        return items
    kinds = (
        (totals.gaps, "with gaps"),
        (totals.bad_data, "with bad data"),
        (totals.missing_data, "with missing data"),
        (totals.failed, "not readable"),
    )
    title = f"{totals.issues:,} {'file' if totals.issues == 1 else 'files'} with data issues"
    note = ", ".join(f"{count:,} {what}" for count, what in kinds if count)
    found = AttentionItem(summary.project, "", "unknown", title, note, link("issues"), "unknown")
    return [*items, found]


def _noun(count: int) -> str:
    return "copy" if count == 1 else "copies"


def _index_items(project: str, sl: Any, url: str) -> list[AttentionItem]:
    """What is wrong with the index of a storage location."""
    items: list[AttentionItem] = []
    if note := _INDEX_TROUBLE.get(sl.index_state):
        title = f"The index of {sl.name} {'stopped' if sl.index_state == 'stalled' else 'failed'}"
        tone = "unknown" if sl.index_state == "stalled" else "missing"
        items.append(AttentionItem(project, sl.name, tone, title, note, url, tone))
    if sl.index_problems:
        what = "problem" if sl.index_problems == 1 else "problems"
        title = f"{sl.index_problems:,} index {what} on {sl.name}"
        note = "files or folders that could not be read; tried again by every index"
        items.append(AttentionItem(project, sl.name, "unknown", title, note, url, "unknown"))
    return items
