"""Shared helpers and fixtures for the split index_deploy tests."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from heliopuddle.config import ProjectConfig
from heliopuddle.server.services import deploy


@pytest.fixture(autouse=True)
def _no_reconcile_deployments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Index deployment tests leave the reconcile flow out (see test_reconcile_deploy.py)."""
    monkeypatch.setattr(deploy, "RECONCILE_MODULE", "heliopuddle.server.services.no_reconcile")


def _project(name: str, locations: list[str], **index: Any) -> ProjectConfig:
    return ProjectConfig.model_validate(
        {
            "project": name,
            "storage_locations": [{"name": n, "url": f"memory://{name}/{n}"} for n in locations],
            "index": index,
        }
    )


def _ids(projects: Mapping[str, ProjectConfig]) -> dict[tuple[str, str], tuple[int, int]]:
    """Ids as config sync would give them: projects and storage locations in order."""
    ids: dict[tuple[str, str], tuple[int, int]] = {}
    sl_id = 0
    for pid, name in enumerate(projects, start=1):
        for loc in projects[name].storage_locations:
            sl_id += 1
            ids[(name, loc.name)] = (pid, sl_id)
    return ids
