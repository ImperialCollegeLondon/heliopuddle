"""Credential edge cases: raw Secret values, literal env text, redaction, cache (STO-18, STO-19)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from heliopuddle.config import StorageLocationConfig
from heliopuddle.storage import credentials as creds
from heliopuddle.storage.credentials import resolve
from heliopuddle.storage.redact import redact_text
from tests.unit.test_storage_credentials import Clock, FakeResolver


@pytest.fixture
def blocks() -> Iterator[FakeResolver]:
    clock = Clock()
    creds.set_clock(clock)
    resolver = FakeResolver()
    creds.set_block_resolver(resolver)
    yield resolver
    creds.set_block_resolver(None)
    creds.set_clock(None)


def _cfg(**fields: Any) -> StorageLocationConfig:
    return StorageLocationConfig.model_validate({"name": "remote", **fields})


# --- Prefect Secret values are used as stored -----------------------------------


@pytest.mark.req("STO-18")
@pytest.mark.parametrize(
    "stored", ["12345", "1.50", "true", '"quoted"', "null", {"user": "u", "password": "pw-1"}]
)
def test_prefect_resolver_returns_the_secret_as_stored(
    monkeypatch: pytest.MonkeyPatch, stored: Any
) -> None:
    from prefect.blocks.system import Secret

    from heliopuddle.server.services.blocks import PrefectBlockResolver

    block = Secret(value=stored)
    monkeypatch.setattr(Secret, "load", lambda name, **_: block)
    assert PrefectBlockResolver().secret("pw") == stored


@pytest.mark.req("STO-18")
def test_numeric_looking_password_stays_text_in_a_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from prefect.blocks.system import Secret

    from heliopuddle.server.services.blocks import PrefectBlockResolver

    monkeypatch.setattr(Secret, "load", lambda name, **_: Secret(value="1.50"))
    creds.set_block_resolver(PrefectBlockResolver())
    try:
        url, options = resolve(
            _cfg(
                url="sftp://u:{{ prefect.blocks.secret.pw }}@host/data",
                storage_options={"password": "{{ prefect.blocks.secret.pw }}"},
            )
        )
    finally:
        creds.set_block_resolver(None)
    assert url == "sftp://u:1.50@host/data"
    assert options == {"password": "1.50"}


@pytest.mark.req("STO-18")
def test_non_text_secret_values_are_redacted(blocks: FakeResolver) -> None:
    blocks.secrets["pin"] = 98765
    blocks.secrets["ratio"] = 31.415
    url, options = resolve(
        _cfg(
            url="memory://x/{{ prefect.blocks.secret.pin }}",
            storage_options={"ratio": "{{ prefect.blocks.secret.ratio }}"},
        )
    )
    assert url == "memory://x/98765"
    assert options == {"ratio": 31.415}
    assert redact_text("pin 98765, ratio 31.415") == "pin ***, ratio ***"
