"""The Storage pages: the list, one storage location, and the "Index now" action."""

from __future__ import annotations

from threading import BoundedSemaphore
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from heliopuddle.server.schemas import ProjectSummary, RuleRead
from heliopuddle.server.ui.pages.storage.bar import bar_segments
from heliopuddle.server.ui.pages.storage.indexing import index_view
from heliopuddle.server.ui.shared.context import Ui, UiContext
from heliopuddle.server.ui.shared.errors import BadRequestError
from heliopuddle.server.ui.shared.format import scheme
from heliopuddle.server.ui.shared.forms import FormData, SameOrigin

router = APIRouter()
INDEX_SCOPES = ("all", "recent")
MAX_REFRESHES = 4
_refreshes = BoundedSemaphore(MAX_REFRESHES)


def storage_context(
    ui: UiContext, request: Request, project: str
) -> tuple[dict[str, Any], list[Any], list[RuleRead], ProjectSummary]:
    """What both storage pages need: the shell, an item per storage location, rules, summary."""
    with ui.client_for(request, project) as client:
        summary = client.project_summary()
        details = client.list_storage_locations()
        rules = client.list_rules()
        shell = ui.project_shell(request, client, project, summary, rules)
    by_name = {s.name: s for s in summary.storage_locations}
    link = ui.files_link(request, project)
    items = [
        {
            "read": sl,
            "summary": by_name.get(sl.name),
            "kind": scheme(sl.url),
            "index": index_view(sl.index),
            "bar": bar_segments(by_name[sl.name], lambda n, s: link(None, n, s))
            if sl.name in by_name
            else [],
        }
        for sl in details
    ]
    return shell, items, rules, summary


@router.get("/projects/{project}/storage", response_class=HTMLResponse, name="ui_storage")
def storage_page(request: Request, ui: Ui, project: str) -> Response:
    """The project's storage locations with their copy-state bars."""
    shell, items, rules, _ = storage_context(ui, request, project)
    return ui.render(
        request, "storage/storage.html", project=project, tab="storage", **shell, items=items,
        rules=rules,
    )  # fmt: skip


@router.get(
    "/projects/{project}/storage/{name}",
    response_class=HTMLResponse,
    name="ui_storage_location",
)
def storage_location_page(
    request: Request,
    ui: Ui,
    project: str,
    name: str,
    index_run: str | None = None,
    index_scope: str | None = None,
) -> Response:
    """One storage location: config, what indexing is doing, bar, rules touching it."""
    shell, items, rules, _ = storage_context(ui, request, project)
    item = next((i for i in items if i["read"].name == name), None)
    if item is None:
        return ui.error_page(
            request, 404, "Error 404", f"Storage location {name!r} not found in {project!r}."
        )
    touching = [
        {"rule": r, "direction": "in" if r.destination == name else "out"}
        for r in rules
        if r.source == name or r.destination == name
    ]
    return ui.render(
        request,
        "storage/storage_location.html",
        project=project,
        tab="storage",
        **shell,
        items=items,
        item=item,
        touching=touching,
        files_url=ui.files_link(request, project)(None, name),
        notice=ui.run_notice(
            index_run, "index", scope=index_scope if index_scope in INDEX_SCOPES else None
        ),
    )


@router.get("/projects/{project}/index-status", response_class=HTMLResponse, name="ui_index_status")
def index_status_fragments(
    request: Request, ui: Ui, project: str, storage_location: str | None = None
) -> Response:
    """What indexing is doing, as HTML fragments that the page keeps up to date.

    One full fragment for ``storage_location``, or a short one for each active
    storage location. The page asks again by itself, and every request waits for
    an API request that this process may serve too. So only a few run at once;
    the others are told to come back (``503``).
    """
    if not _refreshes.acquire(blocking=False):
        return HTMLResponse("Busy", status_code=503, headers={"Retry-After": "10"})
    try:
        with ui.client_for(request, project) as client:
            found = client.list_storage_locations()
    finally:
        _refreshes.release()
    if storage_location is None:
        found = [sl for sl in found if sl.active]
    else:
        found = [sl for sl in found if sl.name == storage_location]
        if not found:
            return HTMLResponse('<p class="empty">No such storage location.</p>', status_code=404)
    return ui.render(
        request,
        "storage/_index_fragment.html",
        project=project,
        items=[{"sl": sl, "index": index_view(sl.index)} for sl in found],
        compact=storage_location is None,
    )


@router.post(
    "/projects/{project}/storage/{storage_location}/index",
    name="ui_index_now",
    dependencies=[SameOrigin],
)
def index_now(
    request: Request, ui: Ui, project: str, storage_location: str, form: dict[str, str] = FormData
) -> Response:
    """Start an index run for a storage location and redirect to its page."""
    scope = form.get("scope", "all")
    if scope not in INDEX_SCOPES:
        raise BadRequestError(f"Unknown index scope {scope!r}.")
    with ui.client_for(request, project) as client:
        run = client.trigger_index(storage_location, scope="recent" if scope == "recent" else "all")
    target = ui.url(request, "ui_storage_location", project=project, name=storage_location)
    params = {"index_run": run.flow_run_id, "index_scope": scope}
    return RedirectResponse(f"{target}?{urlencode(params)}", status_code=303)
