"""The Analysis page, its live status, and the actions that analyse files again (UI-18)."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from heliopuddle.server.schemas import AnalysisFilter
from heliopuddle.server.ui.pages.analysis.view import groups_view, status_view
from heliopuddle.server.ui.shared.context import Ui
from heliopuddle.server.ui.shared.forms import SameOrigin
from heliopuddle.server.ui.shared.refresh import refreshing

router = APIRouter()

SHOWN_ISSUES = 12


@router.get("/projects/{project}/analysis", response_class=HTMLResponse, name="ui_analysis")
def analysis_page(
    request: Request, ui: Ui, project: str, analysis_run: str | None = None
) -> Response:
    """What file analysis found in the project, by kind of issue, file pattern and day."""
    with ui.client_for(request, project) as client:
        summary = client.project_summary()
        overview = client.project_analysis()
        issues = (
            client.find(analysis=AnalysisFilter.ISSUES, limit=SHOWN_ISSUES)
            if overview.enabled
            else None
        )
        shell = ui.project_shell(request, client, project, summary)
    return ui.render(
        request,
        "analysis/analysis.html",
        project=project,
        tab="analysis",
        **shell,
        overview=overview,
        status=status_view(overview.status),
        groups=groups_view(overview),
        issues=issues,
        notice=ui.run_notice(analysis_run, "analysis"),
    )


@router.get(
    "/projects/{project}/analysis-status", response_class=HTMLResponse, name="ui_analysis_status"
)
def analysis_status_fragment(request: Request, ui: Ui, project: str) -> Response:
    """What file analysis is doing, as an HTML fragment that the page keeps up to date."""
    with refreshing() as free:
        if not free:
            return HTMLResponse("Busy", status_code=503, headers={"Retry-After": "10"})
        with ui.client_for(request, project) as client:
            overview = client.project_analysis(status_only=True)
    return ui.render(
        request, "analysis/_status.html", project=project, status=status_view(overview.status)
    )


@router.post("/projects/{project}/analysis/run", name="ui_analyse_now", dependencies=[SameOrigin])
def analyse_now(request: Request, ui: Ui, project: str) -> Response:
    """Analyse the new and changed files now, and go back to the page."""
    with ui.client_for(request, project) as client:
        run = client.analyse_files()
    target = ui.url(request, "ui_analysis", project=project)
    return RedirectResponse(
        f"{target}?{urlencode({'analysis_run': run.flow_run_id})}", status_code=303
    )


@router.post(
    "/projects/{project}/files/{file_id}/analyse",
    name="ui_analyse_file",
    dependencies=[SameOrigin],
)
def analyse_file_again(request: Request, ui: Ui, project: str, file_id: int) -> Response:
    """Have one file analysed again, before all others, and go back to its page."""
    with ui.client_for(request, project) as client:
        run = client.analyse_files([file_id])
    target = ui.url(request, "ui_file_detail", project=project, file_id=file_id)
    return RedirectResponse(
        f"{target}?{urlencode({'analysis_run': run.flow_run_id})}#analysis", status_code=303
    )
