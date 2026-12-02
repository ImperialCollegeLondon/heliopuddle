"""Credential edge cases: raw Secret values, literal env text, redaction, cache (STO-18, STO-19)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from heliopuddle.config import StorageLocationConfig, load_project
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


@pytest.mark.req("STO-18")
def test_numbers_and_booleans_inside_a_json_secret_are_not_redacted(
    blocks: FakeResolver,
) -> None:
    blocks.secrets["opts"] = {"password": "json-pw-1", "timeout": 3600, "anon": False}
    resolve(_cfg(url="memory://x", storage_options="{{ prefect.blocks.secret.opts }}"))
    assert redact_text("json-pw-1 3600 false") == "*** 3600 false"


# --- text from environment variables is literal ---------------------------------


def _load_env(tmp_path: Path, body: str) -> StorageLocationConfig:
    path = tmp_path / "p.yaml"
    path.write_text(f"project: p\nstorage_locations:\n{body}")
    return load_project(path).storage_locations[0]


@pytest.mark.req("STO-18")
@pytest.mark.parametrize(
    "value", ["abc}}def", "x{{y", "{{{", "a}}}b", "}}}}", "{{ prefect.blocks.secret.pw }}"]
)
def test_env_values_with_braces_are_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocks: FakeResolver, value: str
) -> None:
    monkeypatch.setenv("PW", value)
    monkeypatch.setenv("DIR", value)
    cfg = _load_env(
        tmp_path,
        "  - name: a\n    url: memory://root/${DIR}\n"
        "    storage_options:\n      password: ${PW}\n      nested: [ 'k-${PW}' ]\n",
    )
    assert not cfg.uses_blocks
    assert cfg.display_url == f"memory://root/{value}"
    assert resolve(cfg) == (f"memory://root/{value}", {"password": value, "nested": [f"k-{value}"]})
    assert blocks.calls == []


@pytest.mark.req("STO-18")
def test_env_values_mix_with_placeholders_written_in_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocks: FakeResolver
) -> None:
    monkeypatch.setenv("SFTP_USER", "u{{1}}")
    monkeypatch.setenv("BLOCK", "pw")
    blocks.secrets["pw"] = "s3cret"
    cfg = _load_env(
        tmp_path,
        "  - name: a\n"
        "    url: 'sftp://${SFTP_USER}:{{ prefect.blocks.secret.${BLOCK} }}@host/data'\n",
    )
    assert cfg.uses_blocks
    assert cfg.display_url == "sftp://u{{1}}:{{ prefect.blocks.secret.pw }}@host/data"
    assert resolve(cfg) == ("sftp://u{{1}}:s3cret@host/data", {})
    compact = _cfg(url="memory://{{prefect.blocks.secret.pw}}/x")
    assert compact.display_url == "memory://{{prefect.blocks.secret.pw}}/x"


@pytest.mark.req("STO-18")
def test_doubled_braces_in_yaml_are_literal_braces(tmp_path: Path, blocks: FakeResolver) -> None:
    cfg = _load_env(
        tmp_path,
        "  - name: a\n    url: memory://x\n"
        "    storage_options:\n      template: 'a{{{{ prefect.blocks.secret.pw }}}}b'\n",
    )
    assert not cfg.uses_blocks
    assert resolve(cfg) == ("memory://x", {"template": "a{{ prefect.blocks.secret.pw }}b"})


# --- each source is expanded once; every missing block is reported --------------


@pytest.mark.req("STO-18")
def test_secret_content_is_not_expanded_again(blocks: FakeResolver) -> None:
    blocks.secrets["opts"] = '{"password": "{{ prefect.blocks.secret.other }}", "x": "}}}}"}'
    blocks.secrets["pw"] = "a{{ prefect.blocks.secret.other }}"
    blocks.secrets["other"] = "must-not-be-used"
    whole = _cfg(url="memory://x", storage_options="{{ prefect.blocks.secret.opts }}")
    assert resolve(whole) == (
        "memory://x",
        {"password": "{{ prefect.blocks.secret.other }}", "x": "}}}}"},
    )
    part = _cfg(url="memory://x", storage_options={"key": "k-{{ prefect.blocks.secret.pw }}"})
    assert resolve(part) == ("memory://x", {"key": "k-a{{ prefect.blocks.secret.other }}"})
    assert ("secret", "other") not in blocks.calls


@pytest.mark.req("STO-19")
def test_block_values_are_expanded_once(blocks: FakeResolver) -> None:
    blocks.secrets["inner"] = '{"k": "{{ prefect.blocks.secret.other }}"}'
    blocks.filesystems["fs"] = (
        "memory://{{ prefect.blocks.secret.bucket }}",
        {"options": "{{ prefect.blocks.secret.inner }}"},
    )
    blocks.secrets["bucket"] = "b1"
    cfg = _cfg(block="fs", storage_options={"extra": "{{ prefect.blocks.secret.bucket }}"})
    assert resolve(cfg) == (
        "memory://b1",
        {"options": {"k": "{{ prefect.blocks.secret.other }}"}, "extra": "b1"},
    )
    assert ("secret", "other") not in blocks.calls


@pytest.mark.req("STO-18")
def test_every_missing_secret_in_one_value_is_reported(blocks: FakeResolver) -> None:
    cfg = _cfg(
        url="sftp://{{ prefect.blocks.secret.user }}:{{ prefect.blocks.secret.pw }}@h/"
        "{{ prefect.blocks.secret.pw }}"
    )
    with pytest.raises(creds.StorageLocationIncomplete) as error:
        resolve(cfg)
    assert error.value.problems == [
        "storage location 'remote'.url: Prefect Secret block 'user' not found",
        "storage location 'remote'.url: Prefect Secret block 'pw' not found",
    ]


@pytest.mark.req("STO-18", "STO-19")
def test_changing_a_resolved_value_does_not_change_the_cache(blocks: FakeResolver) -> None:
    blocks.secrets["opts"] = {"client": {"timeout": 30}, "hosts": ["a"]}
    blocks.filesystems["fs"] = ("memory://fs", {"client": {"retries": 2}})
    for cfg in (
        _cfg(url="memory://x", storage_options="{{ prefect.blocks.secret.opts }}"),
        _cfg(block="fs"),
    ):
        _, first = resolve(cfg)
        expected = {k: (dict(v) if isinstance(v, dict) else list(v)) for k, v in first.items()}
        first["client"]["timeout"] = 1
        first.get("hosts", []).append("b")
        assert resolve(cfg)[1] == expected


# --- the block cache ------------------------------------------------------------


class SlowResolver(FakeResolver):
    """A resolver whose lookups take ``delay`` seconds of the fake clock."""

    def __init__(self, clock: Clock, delay: float) -> None:
        super().__init__()
        self.clock, self.delay = clock, delay

    def secret(self, name: str) -> Any:
        self.clock.now += self.delay
        return super().secret(name)


@pytest.mark.req("STO-18")
def test_a_slow_failed_lookup_is_cached_from_when_it_ends() -> None:
    clock = Clock()
    resolver = SlowResolver(clock, delay=creds.CACHE_TTL + 30)  # Prefect retrying
    resolver.unreachable = True
    creds.set_clock(clock)
    creds.set_block_resolver(resolver)
    try:
        cfg = _cfg(url="memory://{{ prefect.blocks.secret.pw }}")
        first = creds.location_problems(cfg)
        assert creds.location_problems(cfg) == first
        assert resolver.calls == [("secret", "pw")]
    finally:
        creds.set_block_resolver(None)
        creds.set_clock(None)


class GatedResolver(FakeResolver):
    """A resolver whose lookups wait until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def secret(self, name: str) -> Any:
        self.entered.set()
        assert self.release.wait(10)
        return super().secret(name)


@pytest.mark.req("STO-18")
def test_concurrent_lookups_of_one_block_share_one_call(blocks: FakeResolver) -> None:
    resolver = GatedResolver()
    resolver.secrets["pw"] = "s3cret"
    creds.set_block_resolver(resolver)
    cfg = _cfg(url="memory://x/{{ prefect.blocks.secret.pw }}")
    results: list[str] = []

    def use() -> None:
        results.append(resolve(cfg)[0])

    threads = [threading.Thread(target=use) for _ in range(4)]
    threads[0].start()
    assert resolver.entered.wait(10)
    for thread in threads[1:]:
        thread.start()
    time.sleep(0.2)  # let the others reach the lookup
    resolver.release.set()
    for thread in threads:
        thread.join(10)
    assert results == ["memory://x/s3cret"] * 4
    assert resolver.calls == [("secret", "pw")]


# --- block values are redacted --------------------------------------------------


@pytest.mark.req("STO-19")
def test_secret_looking_block_settings_and_basepath_password_are_redacted(
    blocks: FakeResolver,
) -> None:
    blocks.filesystems["fs"] = (
        "memory://u:basepw-123@host/data",
        {
            "password": "settings-pw",
            "client_kwargs": {"aws_secret_access_key": "nested-sk", "region": "eu-west-9"},
            "connection_string": "AccountName=x;AccountKey=abc",
            "sas_token": "sv=2020&sig=zzz",
            "timeout": "public-value",
        },
    )
    resolve(_cfg(block="fs"))
    text = "basepw-123 settings-pw nested-sk AccountName=x;AccountKey=abc sv=2020&sig=zzz"
    assert redact_text(text) == "*** *** *** *** ***"
    assert redact_text("public-value eu-west-9") == "public-value eu-west-9"


# --- reserved characters in a URL credential ------------------------------------


@pytest.mark.req("STO-18", "STO-19")
@pytest.mark.parametrize("password", ["p/ss", "p#ss", "p?ss", "a[b"])
def test_a_secret_that_breaks_the_url_makes_the_location_incomplete(
    blocks: FakeResolver, password: str
) -> None:
    blocks.secrets["pw"] = password
    cfg = _cfg(url="sftp://u:{{ prefect.blocks.secret.pw }}@host:22/data")
    with pytest.raises(creds.StorageLocationIncomplete) as error:
        creds.open_location(cfg)
    (problem,) = error.value.problems
    assert problem.startswith("storage location 'remote'.url: the resolved URL cannot be parsed")
    assert "percent-encode" in problem and "storage_options" in problem
    assert password not in problem
    assert creds.location_problems(cfg) == [problem]


@pytest.mark.req("STO-19")
@pytest.mark.parametrize(
    "url", ["sftp://u:p/ss@host/data", "sftp://u:p#ss@host/x", "sftp://[bad/x", "s://h:99999/x"]
)
def test_root_identity_never_raises_or_leaks(url: str) -> None:
    identity = creds.root_identity(url)
    assert "ss" not in identity and "p#" not in identity
    assert creds.root_identity("u://a:p[ss@host/x") == "unparseable:u"
