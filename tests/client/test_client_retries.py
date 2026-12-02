"""CLI-17 busy retries and the CLI-18 digest helper, at the client's dependency floors.

Imports only what the core install provides (see test_client_floor.py).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from heliopuddle.client import BusyError, HelioPuddleClient, file_digest
from heliopuddle.client import _retry as retry_module
from heliopuddle.testing import FakeHelioPuddleClient

NOW = "2026-01-02T03:04:05Z"
RECORD: dict[str, Any] = {
    "id": 7,
    "project": "demo",
    "path": "a/x.txt",
    "name": "x.txt",
    "series_id": 3,
    "size": 3,
    "hash": "1" * 32,
    "hash_algo": "md5",
    "metadata": None,
    "is_latest": True,
    "created_at": NOW,
    "updated_at": NOW,
    "storage_locations": [{"storage_location": "primary", "state": "available", "updated_at": NOW}],
}


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every wait between retries, instead of sleeping."""
    seen: list[float] = []
    monkeypatch.setattr(retry_module, "sleep", seen.append)
    return seen


def _client(answers: list[httpx.Response], busy_retries: int) -> tuple[HelioPuddleClient, list]:
    sent: list[httpx.Request] = []
    queue = iter(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return next(queue)

    http = httpx.Client(base_url="http://hp/api/v1", transport=httpx.MockTransport(handler))
    client = HelioPuddleClient(
        "http://hp/api/v1", "demo", user="alice", http_client=http, busy_retries=busy_retries
    )
    return client, sent


def _busy(retry_after: str) -> httpx.Response:
    return httpx.Response(
        409, json={"detail": "busy", "reason": "busy"}, headers={"Retry-After": retry_after}
    )


@pytest.mark.req("CLI-17")
def test_a_busy_call_is_sent_again_after_the_retry_after(waits: list[float]) -> None:
    client, sent = _client([_busy("4"), _busy("soon"), httpx.Response(201, json=RECORD)], 2)

    record = client.register_file("a/x.txt", "1" * 32, 3)

    assert record.id == 7
    assert len(sent) == 3
    assert sent[0].content == sent[2].content
    assert waits == [4.0, retry_module.DEFAULT_BUSY_WAIT]


@pytest.mark.req("CLI-17")
def test_busy_is_raised_once_the_retries_are_used(waits: list[float]) -> None:
    client, sent = _client([_busy("1"), _busy("2")], 1)

    with pytest.raises(BusyError) as busy:
        client.register_file("a/x.txt", "1" * 32, 3)

    assert busy.value.retry_after == 2
    assert len(sent) == 2
    assert waits == [1.0]


@pytest.mark.req("CLI-17")
def test_by_default_busy_is_raised_at_once(waits: list[float]) -> None:
    client, sent = _client([_busy("1")], 0)
    assert client.busy_retries == 0

    with pytest.raises(BusyError):
        client.register_file("a/x.txt", "1" * 32, 3)

    assert len(sent) == 1
    assert waits == []


@pytest.mark.req("CLI-17")
def test_other_errors_are_not_retried(waits: list[float]) -> None:
    client, sent = _client([httpx.Response(409, json={"detail": "different", "file": RECORD})], 3)

    with pytest.raises(Exception) as error:
        client.register_file("a/x.txt", "2" * 32, 3)

    assert type(error.value).__name__ == "ConflictError"
    assert len(sent) == 1
    assert waits == []


@pytest.mark.req("CLI-17")
def test_negative_retries_are_refused() -> None:
    with pytest.raises(ValueError, match="busy_retries"):
        HelioPuddleClient("http://hp/api/v1", "demo", busy_retries=-1)
    with pytest.raises(ValueError, match="busy_retries"):
        FakeHelioPuddleClient(busy_retries=-1)


@pytest.mark.req("CLI-14", "CLI-17")
def test_the_fake_retries_injected_busy_paths(waits: list[float], tmp_path: Path) -> None:
    fake = FakeHelioPuddleClient(busy_retries=2)
    fake.inject_busy("a/x.txt", times=2, retry_after=3.0)

    record = fake.register_file("a/x.txt", "1" * 32, 3)

    assert record.path == "a/x.txt"
    assert fake.busy_waits == [3.0, 3.0]
    fake.inject_busy("b/y.txt", times=3)
    with pytest.raises(BusyError):
        fake.register_file("b/y.txt", "1" * 32, 3)
    assert waits == []  # the fake records its waits and never sleeps


@pytest.mark.req("CLI-14", "CLI-17")
def test_the_fake_retries_injected_busy_errors_like_the_client(waits: list[float]) -> None:
    fake = FakeHelioPuddleClient(busy_retries=2)
    fake.inject_error("get_file_by_path", BusyError("busy", None), times=2)
    fake.seed("a/x.txt", b"x")

    assert fake.get_file_by_path("a/x.txt").path == "a/x.txt"
    assert fake.busy_waits == [retry_module.DEFAULT_BUSY_WAIT] * 2
    assert waits == []
    assert fake.methods_called() == ["get_file_by_path"]


@pytest.mark.req("CLI-14", "CLI-17")
def test_the_fake_does_not_wait_longer_than_max_busy_wait(waits: list[float]) -> None:
    fake = FakeHelioPuddleClient(busy_retries=3, max_busy_wait=10)
    fake.inject_busy("a/x.txt", retry_after=3600.0)

    with pytest.raises(BusyError):
        fake.register_file("a/x.txt", "1" * 32, 3)
    assert fake.busy_waits == []


@pytest.mark.req("CLI-18")
def test_file_digest_reads_md5_and_size_at_once(tmp_path: Path) -> None:
    path = tmp_path / "f.bin"
    data = b"some bytes\n" * 1000
    path.write_bytes(data)

    assert file_digest(path) == (hashlib.md5(data).hexdigest(), len(data))
    assert file_digest(str(path), chunk_size=7) == (hashlib.md5(data).hexdigest(), len(data))
    with pytest.raises(FileNotFoundError):
        file_digest(tmp_path / "missing")


@pytest.mark.req("CLI-17")
def test_a_wait_longer_than_max_busy_wait_raises_at_once(waits: list[float]) -> None:
    client, sent = _client([_busy("3600"), httpx.Response(201, json=RECORD)], 3)
    assert client.max_busy_wait == retry_module.DEFAULT_MAX_BUSY_WAIT

    with pytest.raises(BusyError) as busy:
        client.register_file("a/x.txt", "1" * 32, 3)

    assert busy.value.retry_after == 3600
    assert len(sent) == 1
    assert waits == []


@pytest.mark.req("CLI-17")
@pytest.mark.parametrize("header", ["1e300", "1e400", "Fri, 31 Dec 9999 23:59:59 GMT"])
def test_a_huge_retry_after_never_overflows(waits: list[float], header: str) -> None:
    client, sent = _client([_busy(header)], 3)

    with pytest.raises(BusyError) as busy:
        client.register_file("a/x.txt", "1" * 32, 3)

    assert busy.value.retry_after == retry_module.MAX_RETRY_AFTER
    assert len(sent) == 1
    assert waits == []


@pytest.mark.req("CLI-17")
def test_max_busy_wait_can_be_raised(waits: list[float]) -> None:
    client, _ = _client([_busy("120"), httpx.Response(201, json=RECORD)], 1)
    client.max_busy_wait = 300.0

    assert client.register_file("a/x.txt", "1" * 32, 3).id == 7
    assert waits == [120.0]


@pytest.mark.req("CLI-17")
@pytest.mark.parametrize("value", [1.5, True, "2", None])
def test_busy_retries_must_be_an_integer(value: Any) -> None:
    with pytest.raises(TypeError, match="busy_retries"):
        HelioPuddleClient("http://hp/api/v1", "demo", busy_retries=value)
    with pytest.raises(TypeError, match="busy_retries"):
        FakeHelioPuddleClient(busy_retries=value)


@pytest.mark.req("CLI-17")
@pytest.mark.parametrize(
    ("value", "error"),
    [(-1.0, ValueError), (float("nan"), ValueError), (float("inf"), ValueError),
     (True, TypeError), ("60", TypeError)],
)  # fmt: skip
def test_max_busy_wait_must_be_a_finite_number(value: Any, error: type[Exception]) -> None:
    with pytest.raises(error, match="max_busy_wait"):
        HelioPuddleClient("http://hp/api/v1", "demo", max_busy_wait=value)
    with pytest.raises(error, match="max_busy_wait"):
        FakeHelioPuddleClient(max_busy_wait=value)
    assert HelioPuddleClient("http://hp/api/v1", "demo", max_busy_wait=0).max_busy_wait == 0.0


def _routed(routes: dict[str, list[httpx.Response]]) -> tuple[HelioPuddleClient, list[str]]:
    """A client whose answers are queued per ``METHOD path``; ``sent`` lists every request."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = f"{request.method} {request.url.path.removeprefix('/api/v1')}"
        sent.append(key)
        return routes[key].pop(0)

    http = httpx.Client(base_url="http://hp/api/v1", transport=httpx.MockTransport(handler))
    client = HelioPuddleClient(
        "http://hp/api/v1", "demo", user="alice", http_client=http, busy_retries=3
    )
    return client, sent


@pytest.mark.req("CLI-17")
@pytest.mark.parametrize("step", ["PUT /uploads/tok/content", "POST /uploads/tok/complete"])
def test_calls_under_a_held_reservation_are_not_retried(
    waits: list[float], tmp_path: Path, step: str
) -> None:
    source = tmp_path / "x.txt"
    source.write_bytes(b"abc")
    forbidden = {"detail": "no", "required_roles": ["hp-client-storage-read-write"]}
    routes = {
        "GET /projects/demo": [
            httpx.Response(200, json={"name": "demo", "storage_locations": ["primary"]})
        ],
        "GET /projects/demo/storage-locations/primary": [httpx.Response(403, json=forbidden)],
        "POST /projects/demo/uploads": [
            httpx.Response(200, json={"mode": "new", "token": "tok", "write_path": "a/x.txt"})
        ],
        "PUT /uploads/tok/content": [httpx.Response(204)],
        "POST /uploads/tok/complete": [],
        "DELETE /uploads/tok": [httpx.Response(204)],
    }
    routes[step] = [_busy("0"), httpx.Response(200, json=RECORD)]
    client, sent = _routed(routes)

    with pytest.raises(BusyError):
        client.add_file(source, "a/x.txt")

    assert sent.count(step) == 1
    assert sent[-1] == "DELETE /uploads/tok"
    assert waits == []


@pytest.mark.req("CLI-17")
def test_a_renew_answered_busy_is_not_retried(waits: list[float]) -> None:
    from heliopuddle.client._renewer import Renewer

    client, sent = _routed({"POST /uploads/tok/renew": [_busy("0"), _busy("0")]})
    renewer = Renewer(client, "tok", None, datetime.now(UTC))

    renewer._renew()  # pyright: ignore[reportPrivateUsage]

    assert sent == ["POST /uploads/tok/renew"]
    assert isinstance(renewer.error, BusyError)
    assert waits == []
