"""Child processes do not inherit heliopuddle's secrets (SVC-01, STO-22)."""

from __future__ import annotations

from pathlib import Path

import pytest

from heliopuddle.server.services.runtime import EmbeddedPrefectServer
from heliopuddle.storage.rclone.process import rcd_environment

SECRETS = {
    "HELIOPUDDLE_AUTH_SECRET_KEY": "k" * 40,
    "HELIOPUDDLE_ADMIN_PASSWORD": "p" * 20,
    "HELIOPUDDLE_DATABASE_URL": "postgresql://u:pw@db/hp",
    "HELIOPUDDLE_OIDC_CLIENT_SECRET": "s",
    "heliopuddle_lower_case": "x",
}


@pytest.fixture
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("KEEP_ME", "1")


@pytest.mark.req("SVC-01")
@pytest.mark.usefixtures("secrets")
def test_the_embedded_prefect_server_gets_no_heliopuddle_settings(tmp_path: Path) -> None:
    env = EmbeddedPrefectServer(home=tmp_path, host="127.0.0.1", port=4321).child_env()
    assert not [k for k in env if k.upper().startswith("HELIOPUDDLE_")]
    assert env["KEEP_ME"] == "1"


@pytest.mark.req("STO-22")
@pytest.mark.usefixtures("secrets")
def test_rcd_gets_no_heliopuddle_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RCLONE_RC_NO_AUTH", "true")
    env = rcd_environment("user", "pass")
    assert not [k for k in env if k.upper().startswith("HELIOPUDDLE_")]
    assert "RCLONE_RC_NO_AUTH" not in env
    assert (env["RCLONE_RC_USER"], env["RCLONE_RC_PASS"], env["KEEP_ME"]) == ("user", "pass", "1")
