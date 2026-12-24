"""Submit index and rule runs to Prefect without waiting (API-04/API-10).

The runs endpoint resolves and validates the storage location, then calls
:func:`submit_index_run`, which creates a flow run of the index deployment
(:mod:`heliopuddle.server.services.index_names`) and returns at once.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal, cast

from prefect.deployments import run_deployment
from prefect.exceptions import ObjectNotFound

from heliopuddle.config.models import RuleSpec
from heliopuddle.server.schemas import RunInfo
from heliopuddle.server.schemas.indexing import IndexScope
from heliopuddle.server.services.analysis_names import ANALYSIS_DEPLOYMENT
from heliopuddle.server.services.index_names import INDEX_DEPLOYMENT, index_parameters
from heliopuddle.settings import Settings, get_settings, prefect_ui_url

if TYPE_CHECKING:
    from prefect.client.schemas.objects import FlowRun


class RunSubmitError(Exception):
    """A run could not be submitted: the deployment is missing or Prefect failed.

    Attributes:
        deployment: the ``<flow>/<deployment>`` name that was submitted.
    """

    def __init__(self, deployment: str, message: str) -> None:
        super().__init__(message)
        self.deployment = deployment


def flow_run_url(flow_run_id: str, settings: Settings | None = None) -> str | None:
    """Return the Prefect UI link to a flow run, or None if the UI URL is unknown.

    Args:
        flow_run_id: the flow run id.
        settings: process settings; defaults to :func:`get_settings`.

    Returns:
        ``<prefect ui>/runs/flow-run/<id>``.
    """
    base = prefect_ui_url(settings or get_settings())
    return f"{base}/runs/flow-run/{flow_run_id}" if base else None


def submit_index_run(
    project: str,
    storage_location: str,
    scope: IndexScope = "all",
    *,
    settings: Settings | None = None,
) -> RunInfo:
    """Submit an index run of a storage location and return at once.

    Args:
        project: project name.
        storage_location: storage location name (already validated by the caller).
        scope: ``all`` or ``recent``.
        settings: process settings, for the Prefect UI link.

    Returns:
        The flow run id, its Prefect UI URL (None if unknown) and the
        deployment name.

    Raises:
        RunSubmitError: the deployment does not exist (it is registered when
            the services start), or Prefect could not be reached.
    """
    return _submit(INDEX_DEPLOYMENT, index_parameters(project, storage_location, scope), settings)


def submit_analysis_run(
    project: str, project_id: int, *, settings: Settings | None = None
) -> RunInfo:
    """Submit a file analysis run, or return the project's run that waits to start.

    Raises:
        RunSubmitError: the deployment does not exist, or Prefect could not be reached.
    """
    from heliopuddle.server.services.analysis_submit import submit

    with _submitting(ANALYSIS_DEPLOYMENT):
        flow_run = submit(project, project_id)
    return _info(flow_run, ANALYSIS_DEPLOYMENT, settings)


def submit_rule_run(
    project: str,
    rule: str,
    mode: Literal["full", "incremental"] = "incremental",
    dry_run: bool = False,
    *,
    project_id: int,
    settings: Settings | None = None,
) -> RunInfo:
    """Submit an already-enabled configured rule without configuration overrides."""
    from heliopuddle.server.services.rule_names import rule_deployment_full_name

    return _submit(
        rule_deployment_full_name(project_id, project, rule),
        {"project": project, "rule": rule, "mode": mode, "dry_run": dry_run},
        settings,
    )


def submit_reconcile_run(
    project: str,
    verify: bool = False,
    rules: list[str] | None = None,
    *,
    project_id: int,
    settings: Settings | None = None,
) -> RunInfo:
    """Submit a run of a project's reconcile deployment with explicit parameters."""
    from heliopuddle.server.services.rule_names import reconcile_deployment_full_name

    return _submit(
        reconcile_deployment_full_name(project_id, project),
        {"project": project, "verify": verify, "rules": rules},
        settings,
    )


def submit_rule_once(project: str, spec: RuleSpec, *, settings: Settings | None = None) -> RunInfo:
    """Submit a validated, complete unsaved spec to the single-batch deployment."""
    from heliopuddle.server.services.rule_names import RULE_ONCE_DEPLOYMENT

    return _submit(
        RULE_ONCE_DEPLOYMENT,
        {"project": project, "spec": spec.model_dump(mode="json")},
        settings,
    )


def _submit(deployment: str, parameters: dict[str, Any], settings: Settings | None) -> RunInfo:
    with _submitting(deployment):
        # ``_sync=True``: always the blocking variant, even if called from a thread
        # that has an event loop.
        flow_run = cast(
            "FlowRun",
            run_deployment(
                deployment,
                parameters=parameters,
                timeout=0,
                as_subflow=False,
                _sync=True,  # type: ignore[call-arg]
            ),
        )
    return _info(flow_run, deployment, settings)


@contextmanager
def _submitting(deployment: str) -> Iterator[None]:
    """Turn what Prefect raises into a :class:`RunSubmitError`."""
    try:
        yield
    except ObjectNotFound:
        raise RunSubmitError(
            deployment,
            f"deployment {deployment!r} not found; deployments are registered "
            "when the heliopuddle services start",
        ) from None
    except Exception as e:  # Prefect unreachable or misconfigured
        raise RunSubmitError(
            deployment, f"could not submit {deployment!r} to Prefect: {type(e).__name__}: {e}"
        ) from e


def _info(flow_run: FlowRun, deployment: str, settings: Settings | None) -> RunInfo:
    run_id = str(flow_run.id)
    return RunInfo(
        flow_run_id=run_id, flow_run_url=flow_run_url(run_id, settings), deployment=deployment
    )
