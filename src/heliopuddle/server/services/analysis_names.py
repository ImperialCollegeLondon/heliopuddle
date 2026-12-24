"""Names shared by the file analysis deployment, its triggers and the runs API (ANA-08)."""

from __future__ import annotations

ANALYSIS_FLOW = "analyse_files"
ANALYSIS_DEPLOYMENT_NAME = "analyse-files"
ANALYSIS_DEPLOYMENT = f"{ANALYSIS_FLOW}/{ANALYSIS_DEPLOYMENT_NAME}"
"""The one analysis deployment, as used to submit runs."""

ANALYSIS_TAG = "heliopuddle-analysis"


def project_tag(project_id: int) -> str:
    """The tag of the runs heliopuddle submits for a project (not of scheduled ones)."""
    return f"{ANALYSIS_TAG}-p{project_id}"


def analysis_schedule_slug(project_id: int, project: str) -> str:
    """The slug of a project's schedule, e.g. ``p1-demo``."""
    return f"p{project_id}-{project}"
