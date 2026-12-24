"""Index run endpoint and index times on storage locations (API-10).

Run submission is mocked: ``run_deployment`` is replaced in
:mod:`heliopuddle.server.services.runs`.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from prefect.exceptions import ObjectNotFound

from heliopuddle.config.models import IndexConfig, RecentIndexConfig
from heliopuddle.server import models
from heliopuddle.server.api import create_api
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import IndexProgress
from heliopuddle.server.services import runs
from heliopuddle.settings import Settings

RUN_ID = uuid.UUID("6f1d2c3b-4a59-4e8d-9c7b-1a2b3c4d5e6f")


@dataclasses.dataclass
class FakeFlowRun:
    id: uuid.UUID


@pytest.fixture
def submitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, Any]]]:
    """Replace ``run_deployment``; record each call."""
    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake(name: Any, **kwargs: Any) -> FakeFlowRun:
        calls.append((name, kwargs))
        return FakeFlowRun(RUN_ID)

    monkeypatch.setattr(runs, "run_deployment", fake)
    return calls


@pytest.fixture(autouse=True)
def _prefect_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PREFECT_API_URL", "http://prefect.local:4200/api")


@pytest.fixture
def api(ctx: AppContext) -> Iterator[TestClient]:
    with TestClient(create_api(ctx)) as c:
        yield c


def _set_active(ctx: AppContext, name: str, active: bool) -> None:
    with ctx.sessionmaker() as session:
        row = models.get_storage_location(session, "demo", name)
        assert row is not None
        row.active = active
        session.commit()


# --- POST /projects/{p}/runs ----------------------------------------------


@pytest.mark.req("API-10")
def test_index_run_defaults_to_the_whole_first_storage_location(
    api: TestClient, submitted: list[tuple[Any, dict[str, Any]]]
) -> None:
    resp = api.post("/projects/demo/runs", json={"kind": "index"})
    assert resp.status_code == 202
    assert resp.json() == {
        "flow_run_id": str(RUN_ID),
        "flow_run_url": f"http://prefect.local:4200/runs/flow-run/{RUN_ID}",
        "deployment": "index_storage_location/index-storage-location",
    }
    name, kwargs = submitted[0]
    assert name == "index_storage_location/index-storage-location"
    assert kwargs["timeout"] == 0  # does not wait


@pytest.mark.req("API-10", "SVC-13")
def test_index_run_of_the_recent_folders(
    api: TestClient, ctx: AppContext, submitted: list[tuple[Any, dict[str, Any]]]
) -> None:
    body = {"kind": "index", "storage_location": "secondary", "scope": "recent"}
    refused = api.post("/projects/demo/runs", json=body)
    assert refused.status_code == 422 and "index.recent" in refused.json()["detail"]
    assert submitted == []
    ctx.projects["demo"].index.recent = RecentIndexConfig(folders=["{date:%Y}"])
    resp = api.post("/projects/demo/runs", json=body)
    assert resp.status_code == 202
    assert resp.json()["deployment"] == "index_storage_location/index-storage-location"
    assert submitted[0][0] == "index_storage_location/index-storage-location"
    # explicit parameters, never the deployment's defaults
    assert submitted[0][1]["parameters"] == {
        "project": "demo",
        "storage_location": "secondary",
        "scope": "recent",
    }


@pytest.mark.req("API-10")
@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("/projects/nope/runs", {"kind": "index"}),
        ("/projects/demo/runs", {"kind": "index", "storage_location": "nope"}),
    ],
)
def test_index_run_unknown_project_or_storage_location_is_404(
    api: TestClient, submitted: list[Any], url: str, body: dict[str, Any]
) -> None:
    resp = api.post(url, json=body)
    assert resp.status_code == 404
    assert "not found" in resp.json()["detail"]
    assert submitted == []


@pytest.mark.req("API-10")
def test_index_run_inactive_storage_location_is_409(
    api: TestClient, ctx: AppContext, submitted: list[Any]
) -> None:
    _set_active(ctx, "secondary", False)
    resp = api.post("/projects/demo/runs", json={"kind": "index", "storage_location": "secondary"})
    assert resp.status_code == 409
    assert "inactive" in resp.json()["detail"]
    assert submitted == []


@pytest.mark.req("API-10")
@pytest.mark.parametrize(
    "body",
    [
        {"kind": "rule"},
        {"kind": "index", "scope": "partial"},
        {"scope": "all"},
        {"kind": "index", "extra": 1},
    ],
)
def test_index_run_bad_body_is_422(
    api: TestClient, submitted: list[Any], body: dict[str, Any]
) -> None:
    assert api.post("/projects/demo/runs", json=body).status_code == 422
    assert submitted == []


@pytest.mark.req("API-10")
def test_index_run_missing_deployment_is_503(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(name: Any, **kwargs: Any) -> Any:
        raise ObjectNotFound(http_exc=Exception("404"))

    monkeypatch.setattr(runs, "run_deployment", missing)
    resp = api.post("/projects/demo/runs", json={"kind": "index"})
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert "index_storage_location/index-storage-location" in detail
    assert "not found" in detail


@pytest.mark.req("API-10")
def test_index_run_prefect_unreachable_is_503(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(name: Any, **kwargs: Any) -> Any:
        raise ConnectionError("connection refused")

    monkeypatch.setattr(runs, "run_deployment", down)
    resp = api.post("/projects/demo/runs", json={"kind": "index"})
    assert resp.status_code == 503
    assert "connection refused" in resp.json()["detail"]


@pytest.mark.req("API-10")
def test_runs_route_is_post_only(api: TestClient) -> None:
    assert api.get("/projects/demo/runs").status_code == 405


# --- flow run URL ----------------------------------------------------------


@pytest.mark.req("API-10")
@pytest.mark.parametrize(
    ("configured", "env", "expected"),
    [
        ("https://prefect.example/ui/", "http://ignored/api", "https://prefect.example/ui"),
        (None, "http://p:4200/api", "http://p:4200"),
        (None, None, None),
    ],
)
def test_flow_run_url(
    monkeypatch: pytest.MonkeyPatch, configured: str | None, env: str | None, expected: str | None
) -> None:
    if env is None:
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
    else:
        monkeypatch.setenv("PREFECT_API_URL", env)
    url = runs.flow_run_url("abc", Settings(prefect_ui_url=configured))
    assert url == (f"{expected}/runs/flow-run/abc" if expected else None)


@pytest.mark.req("API-10")
def test_submit_index_run_uses_process_settings_by_default(
    monkeypatch: pytest.MonkeyPatch, submitted: list[tuple[Any, dict[str, Any]]]
) -> None:
    monkeypatch.setattr(runs, "get_settings", lambda: Settings(prefect_ui_url="http://ui"))
    info = runs.submit_index_run("demo", "primary", "recent")
    assert info.flow_run_url == f"http://ui/runs/flow-run/{RUN_ID}"
    assert info.deployment == "index_storage_location/index-storage-location"
    assert submitted[0][1]["as_subflow"] is False


# --- what indexing is doing, on storage locations --------------------------


@pytest.mark.req("API-10", "SVC-34")
def test_storage_locations_say_what_indexing_is_doing(api: TestClient, ctx: AppContext) -> None:
    ctx.projects["demo"].index = IndexConfig(schedule="0 3 * * *")
    full = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    now = datetime.now(UTC)
    with ctx.sessionmaker() as session:
        row = models.get_storage_location(session, "demo", "primary")
        assert row is not None
        session.add(
            IndexProgress(
                storage_location_id=row.id,
                last_full_at=full,
                expected_files=200,
                pass_scope="all",
                pass_started_at=now,
                phase="files",
                cursor="a/b.dat",
                runs=2,
                counts={"listed": 50, "added": 3, "failed": 1},
                problems=[{"path": "a/x.dat", "error": "PermissionError: //server/share"}],
                status="running",
                run_started_at=now,
                flow_run_id=str(RUN_ID),
                updated_at=now,
            )
        )
        session.commit()

    listed = {s["name"]: s["index"] for s in api.get("/projects/demo/storage-locations").json()}
    status = listed["primary"]
    assert (status["state"], status["phase"], status["position"]) == ("running", "files", "a/b.dat")
    assert (status["runs"], status["percent"]) == (2, 25)
    assert (status["counts"]["listed"], status["counts"]["added"]) == (50, 3)
    assert status["problems"][0]["path"] == "a/x.dat"
    assert status["flow_run_url"].endswith(f"/runs/flow-run/{RUN_ID}")
    assert datetime.fromisoformat(status["last_full_at"]) == full
    assert status["schedule"] == "0 3 * * *"
    assert datetime.fromisoformat(status["next_at"]) > now
    assert (listed["secondary"]["state"], listed["secondary"]["last"]) == ("never", None)

    detail = api.get("/projects/demo/storage-locations/primary").json()
    assert detail["index"]["position"] == "a/b.dat"


@pytest.mark.req("API-10")
def test_get_index_progress_with_no_ids(ctx: AppContext) -> None:
    with ctx.sessionmaker() as session:
        assert models.get_index_progress(session, []) == {}


@pytest.mark.req("API-10")
@pytest.mark.parametrize("mode", ["full", "incremental"])
def test_an_index_asked_for_by_an_older_client(mode: str) -> None:
    """Clients up to 0.3 send ``mode`` with every request."""
    from heliopuddle.server.schemas.runs import RunRequest

    request = RunRequest.model_validate({"kind": "index", "mode": mode})
    assert request.scope == "all"
