"""The page where people set the rows of the Analysis page (UI-20).

It works without JavaScript: every button posts the whole form, and all but
Save show it again with the change made.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from heliopuddle.client import HelioPuddleClient
from heliopuddle.server.auth.roles import ROLE_OPERATOR
from heliopuddle.server.schemas import (
    AnalysisFilter,
    AnalysisGroup,
    AnalysisRow,
    AnalysisRows,
    AnalysisRowsUpdate,
)
from heliopuddle.server.ui.shared.context import Ui
from heliopuddle.server.ui.shared.errors import BadRequestError
from heliopuddle.server.ui.shared.forms import FormLists, SameOrigin

router = APIRouter()


@dataclass
class RowForm:
    """One row as typed in."""

    name: str = ""
    paths: str = ""
    latest_only: bool = False
    error: str = ""
    matches: int | None = None
    row: AnalysisRow | None = field(default=None, repr=False)

    @property
    def blank(self) -> bool:
        return not self.name.strip() and not self.paths.strip()

    def check(self) -> None:
        """Set ``row``, or ``error`` if it is not valid."""
        globs = [line.strip() for line in self.paths.splitlines() if line.strip()]
        if not globs:
            self.error = "Give at least one path."
            return
        try:
            self.row = AnalysisRow(name=self.name, paths=globs, latest_only=self.latest_only)
        except ValidationError as error:
            self.error = _message(error)


def _message(error: ValidationError) -> str:
    return error.errors()[0]["msg"].removeprefix("Value error, ")


def _typed(form: dict[str, list[str]]) -> list[RowForm]:
    names, paths = form.get("name", []), form.get("paths", [])
    if len(names) != len(paths):
        raise BadRequestError("The form is incomplete. Reload the page.")
    # A browser only sends the boxes that are ticked: each has the number of its row.
    latest = set(form.get("latest_only", []))
    return [
        RowForm(name, globs, latest_only=str(index) in latest)
        for index, (name, globs) in enumerate(zip(names, paths, strict=True))
    ]


def _filled(row: AnalysisRow | AnalysisGroup) -> RowForm:
    """A row to change. One called by its first path has no name, so it follows that path."""
    name = "" if row.name == row.paths[0] else row.name
    return RowForm(name, "\n".join(row.paths), row.latest_only)


def _current(client: HelioPuddleClient, saved: AnalysisRows) -> list[RowForm]:
    """The rows that the page has now."""
    return [_filled(row) for row in saved.rows or client.project_analysis().groups]


def _change(rows: list[RowForm], action: str) -> list[RowForm]:
    """Add, remove or move a row."""
    what, _, number = action.partition("-")
    if what == "add":
        return [*rows, RowForm()]
    index = int(number) if number.isdecimal() else len(rows)
    if index >= len(rows) or what not in ("remove", "up", "down"):
        raise BadRequestError(f"Unknown action {action!r}.")
    row = rows.pop(index)
    if what != "remove":
        rows.insert(max(index - 1, 0) if what == "up" else index + 1, row)
    return rows


def _checked(rows: Sequence[RowForm]) -> tuple[list[AnalysisRow], str]:
    """The valid rows, and what is wrong with them together."""
    for row in rows:
        row.check()
    if any(row.error for row in rows):
        return [], "Correct the rows marked below. Nothing was saved."
    valid = [row.row for row in rows if row.row is not None]
    try:
        AnalysisRowsUpdate(rows=valid)
    except ValidationError as error:
        return [], f"{_message(error)}. Nothing was saved."
    return valid, ""


def _refusal(request: Request, ui: Ui, client: HelioPuddleClient, project: str) -> Response | None:
    """The answer to someone who cannot set rows here, before they type anything."""
    if not ui.can_for(request, project)(ROLE_OPERATOR):
        text = f"Setting the rows needs the role {ROLE_OPERATOR}."
        return ui.error_page(request, 403, "Error 403", text)
    if not client.project_analysis(status_only=True).enabled:
        return RedirectResponse(ui.url(request, "ui_analysis", project=project), status_code=303)
    return None


def _show(
    request: Request,
    ui: Ui,
    client: HelioPuddleClient,
    project: str,
    rows: list[RowForm],
    saved: AnalysisRows,
    problem: str = "",
) -> Response:
    summary = client.project_summary()
    return ui.render(
        request,
        "analysis/rows.html",
        status_code=422 if problem else 200,
        project=project,
        tab="analysis",
        **ui.project_shell(request, client, project, summary),
        rows=rows or [RowForm()],
        saved=saved,
        seen=_version(saved),
        problem=problem,
    )


def _version(saved: AnalysisRows) -> str:
    return saved.updated_at.isoformat() if saved.updated_at else ""


@router.get(
    "/projects/{project}/analysis/rows", response_class=HTMLResponse, name="ui_analysis_rows"
)
def rows_page(request: Request, ui: Ui, project: str) -> Response:
    """Show the rows to change; first those that the page has now."""
    with ui.client_for(request, project) as client:
        refused = _refusal(request, ui, client, project)
        if refused is not None:
            return refused
        saved = client.analysis_rows()
        return _show(request, ui, client, project, _current(client, saved), saved)


@router.post(
    "/projects/{project}/analysis/rows", name="ui_analysis_rows_set", dependencies=[SameOrigin]
)
def change_rows(
    request: Request, ui: Ui, project: str, form: dict[str, list[str]] = FormLists
) -> Response:
    """Save the rows, or show them again after adding, removing, moving or checking."""
    action = form.get("do", [""])[0]
    with ui.client_for(request, project) as client:
        refused = _refusal(request, ui, client, project)
        if refused is not None:
            return refused
        if action == "reset":
            client.set_analysis_rows([])
            return RedirectResponse(
                ui.url(request, "ui_analysis", project=project), status_code=303
            )
        rows, problem = _typed(form), ""
        saved = client.analysis_rows()
        if action == "check":
            _count(client, rows)
        elif action == "save":
            rows = [row for row in rows if not row.blank]
            problem = _save(client, rows, saved, form.get("seen", [""])[0])
            if not problem:
                return RedirectResponse(
                    ui.url(request, "ui_analysis", project=project), status_code=303
                )
        else:
            rows = _change(rows, action)
        return _show(request, ui, client, project, rows, saved, problem)


def _count(client: HelioPuddleClient, rows: list[RowForm]) -> None:
    """Say at each row how many analysed files it has, or what is wrong with it."""
    for row in rows:
        if not row.blank:
            row.check()
        if row.row is not None:
            found = client.find(
                path=row.row.paths,
                latest_only=row.row.latest_only,
                analysis=AnalysisFilter.ANALYSED,
                limit=1,
            )
            row.matches = found.total


def _save(client: HelioPuddleClient, rows: list[RowForm], saved: AnalysisRows, seen: str) -> str:
    """Save valid rows; else say why not."""
    if not rows:
        return "There is no row to save. Give one a path, or go back to one row per pattern."
    valid, problem = _checked(rows)
    if problem:
        return problem
    if seen != _version(saved):
        who = saved.updated_by or "Someone"
        return f"{who} changed the rows since you opened this page. Save again to replace them."
    client.set_analysis_rows(valid)
    return ""
