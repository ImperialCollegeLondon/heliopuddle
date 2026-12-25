"""The file analysis deployment and its schedules (ANA-08)."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, cast

from heliopuddle.server.services.analysis_names import (
    ANALYSIS_DEPLOYMENT,
    ANALYSIS_DEPLOYMENT_NAME,
    ANALYSIS_FLOW,
    ANALYSIS_TAG,
    analysis_schedule_slug,
)

if TYPE_CHECKING:
    from prefect.client.orchestration import SyncPrefectClient
    from prefect.deployments.runner import RunnerDeployment

    from heliopuddle.config import ProjectConfig

logger = logging.getLogger("heliopuddle.server.services.deploy")


def analysis_deployments(
    projects: Mapping[str, ProjectConfig], ids: Mapping[tuple[str, str], tuple[int, int]]
) -> list[RunnerDeployment]:
    """The one deployment that analyses files; empty if no project sets ``file_analysis``.

    Args:
        projects: loaded project configs.
        ids: ``(project, storage location)`` → ``(project id, storage location id)``.
    """
    from prefect.client.schemas.actions import DeploymentScheduleCreate
    from prefect.client.schemas.objects import ConcurrencyLimitConfig, ConcurrencyLimitStrategy
    from prefect.client.schemas.schedules import CronSchedule
    from prefect.types.entrypoint import EntrypointType

    configs = {name: cfg.file_analysis for name, cfg in projects.items() if cfg.file_analysis}
    if not configs:
        return []
    from heliopuddle.server.services.analysis import analyse_files

    project_ids = {project: project_id for (project, _), (project_id, _) in ids.items()}
    deployment = analyse_files.to_deployment(
        name=ANALYSIS_DEPLOYMENT_NAME,
        description="Find out what is in new and changed files: times, gaps and bad data. "
        "Runs by itself after files change; progress is on heliopuddle's analysis pages.",
        schedules=[
            DeploymentScheduleCreate(
                schedule=CronSchedule(cron=config.schedule),
                parameters={"project": project},
                slug=analysis_schedule_slug(project_ids[project], project),
            )
            for project, config in sorted(configs.items())
            if config.schedule
        ],
        # One at a time for all projects: the least urgent work takes one place at most.
        concurrency_limit=ConcurrencyLimitConfig(
            limit=1, collision_strategy=ConcurrencyLimitStrategy.ENQUEUE
        ),
        tags=[ANALYSIS_TAG],
        entrypoint_type=EntrypointType.MODULE_PATH,
    )
    return [cast("RunnerDeployment", deployment)]  # sync call: no coroutine


def prepare_analysis_services(
    deployments: Iterable[RunnerDeployment], client: SyncPrefectClient | None = None
) -> None:
    """Remove what is not in config any more, before the deployments are served.

    Deletes the deployment if no project is analysed, else its schedules that
    are not in config. A deployment paused in Prefect stays paused.
    """
    from prefect.exceptions import ObjectNotFound

    if client is None:
        from prefect.client.orchestration import get_client

        with get_client(sync_client=True) as new_client:
            return prepare_analysis_services(deployments, new_client)
    try:
        existing = client.read_deployment_by_name(ANALYSIS_DEPLOYMENT)
    except ObjectNotFound:
        return None
    served = next((d for d in deployments if d.flow_name == ANALYSIS_FLOW), None)
    with contextlib.suppress(ObjectNotFound):  # another start did it
        if served is None:
            logger.info("Deleting the file analysis deployment: no project sets file_analysis")
            client.delete_deployment(existing.id)
            return None
        served.paused = existing.paused  # serving would switch it on again
        wanted = {schedule.slug for schedule in served.schedules or []}
        for schedule in existing.schedules:
            if schedule.slug not in wanted:
                logger.info("Removing the file analysis schedule %s", schedule.slug)
                client.delete_deployment_schedule(existing.id, schedule.id)
    return None
