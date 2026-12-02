"""A one-off run that can remove or replace copies also needs hp-deleter (AUTH-07)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from heliopuddle.server.auth.roles import ROLE_DELETER, ROLE_OPERATOR
from heliopuddle.server.services import runs
from tests.unit import _auth_enforcement_helpers as _fixtures
from tests.unit._auth_enforcement_helpers import Act

act_as = _fixtures.act_as
app = _fixtures.app
client = _fixtures.client
config_dir = _fixtures.config_dir

COPY = {
    "action": "copy",
    "source": "primary",
    "destination": "secondary",
    "match": {"paths": ["**"]},
}
DELETE = {"action": "delete", "source": "primary", "match": {"paths": ["**"]}}
MOVE = {**COPY, "action": "move"}
OVERWRITE = {**COPY, "options": {"overwrite": True}}


@pytest.fixture
def submitted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names: list[str] = []

    def submit(name: str, **_: Any) -> Any:
        names.append(name)
        return SimpleNamespace(id=uuid4())

    monkeypatch.setattr(runs, "run_deployment", submit)
    return names


@pytest.mark.req("AUTH-07")
@pytest.mark.parametrize("spec", [DELETE, MOVE, OVERWRITE], ids=["delete", "move", "overwrite"])
def test_an_operator_without_deleter_cannot_run_a_destructive_one_off(
    client: TestClient, act_as: Act, submitted: list[str], spec: dict[str, Any]
) -> None:
    act_as(f"{ROLE_OPERATOR}:demo")
    response = client.post("/projects/demo/runs", json={"kind": "rule_once", "spec": spec})
    assert response.status_code == 403, response.text
    assert f"{ROLE_DELETER}:demo" in response.json()["required_roles"]
    assert submitted == []


@pytest.mark.req("AUTH-07")
@pytest.mark.parametrize("spec", [DELETE, MOVE, OVERWRITE], ids=["delete", "move", "overwrite"])
def test_an_operator_who_is_also_a_deleter_can(
    client: TestClient, act_as: Act, submitted: list[str], spec: dict[str, Any]
) -> None:
    act_as(f"{ROLE_OPERATOR}:demo", f"{ROLE_DELETER}:demo")
    response = client.post("/projects/demo/runs", json={"kind": "rule_once", "spec": spec})
    assert response.status_code == 202, response.text
    assert submitted == ["run_rule_once/rule-once"]


@pytest.mark.req("AUTH-07")
def test_a_plain_copy_needs_only_operator(
    client: TestClient, act_as: Act, submitted: list[str]
) -> None:
    act_as(f"{ROLE_OPERATOR}:demo")
    response = client.post("/projects/demo/runs", json={"kind": "rule_once", "spec": COPY})
    assert response.status_code == 202, response.text


@pytest.mark.req("AUTH-07")
def test_a_deleter_role_on_another_project_does_not_count(
    client: TestClient, act_as: Act, submitted: list[str]
) -> None:
    act_as(f"{ROLE_OPERATOR}:demo", f"{ROLE_DELETER}:other")
    response = client.post("/projects/demo/runs", json={"kind": "rule_once", "spec": DELETE})
    assert response.status_code == 403
    assert submitted == []
