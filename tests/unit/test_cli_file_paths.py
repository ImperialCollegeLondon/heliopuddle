"""``hp file add`` refuses a path the storage location does not select (CLI-19)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from heliopuddle.cli import app
from heliopuddle.cli_file import session as cli_file_session
from heliopuddle.client import HelioPuddleClient
from heliopuddle.server.api import create_api
from heliopuddle.server.context import AppContext

pytestmark = pytest.mark.req("CLI-19")

runner = CliRunner()


@pytest.fixture
def config_dir(config_dir: Path) -> Path:
    yaml = config_dir / "demo.yaml"
    yaml.write_text(
        yaml.read_text().replace(
            "    storage_options:\n      auto_mkdir: true\n",
            "    storage_options:\n      auto_mkdir: true\n"
            "    paths:\n      include: ['**/*.cdf']\n",
        )
    )
    return config_dir


@pytest.fixture
def api(ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with TestClient(create_api(ctx)) as http:

        def factory(api_url: str, project: str, **kwargs: str | None) -> HelioPuddleClient:
            return HelioPuddleClient(api_url, project, http_client=http, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(cli_file_session, "_client_factory", factory)
        yield


def test_add_to_an_unselected_path_is_a_clear_error(api: None, tmp_path: Path, store: Path) -> None:
    source = tmp_path / "a.csv"
    source.write_bytes(b"x")
    result = runner.invoke(
        app, ["file", "add", str(source), "a.csv", "--project", "demo", "--user", "alice"]
    )
    assert result.exit_code == 1, result.output
    assert "storage location 'primary' does not hold 'a.csv'" in result.output
    assert "matches no include glob" in result.output
    assert "Traceback" not in result.output
    assert list(store.rglob("*")) == []
