"""CLI-18: ``sync_file`` with a ``missing`` copy, on the fake and the in-process API.

The contract scenarios (tests/fake_contract_sync.py) cover what public calls can
set up; a ``missing`` copy comes only from an index run, so here it is set
directly: in the fake with ``seed``, in the API's database.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from heliopuddle.client import HelioPuddleError, SyncAction, SyncError
from heliopuddle.server import models
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import FileStorageLocation
from heliopuddle.server.schemas import FileRead, FileState
from heliopuddle.testing import FakeHelioPuddleClient
from tests.fake_contract import Harness, md5
from tests.lifecycle import copies


def _missing(h: Harness, request: pytest.FixtureRequest, path: str, data: bytes) -> FileRead:
    """A live file at ``path`` whose ``primary`` copy is ``missing`` (its object is gone)."""
    if isinstance(h.client, FakeHelioPuddleClient):
        return h.client.seed(path, hash=md5(data), size=len(data), state=FileState.MISSING)
    h.put(path, data)
    record = h.client.register_file(path, md5(data), len(data))
    (h.store / path).unlink()
    ctx: AppContext = request.getfixturevalue("ctx")
    [copy_id] = [c.copy_id for c in copies(ctx) if c.file_id == record.id]
    with ctx.write_session() as session:
        models.set_copy_state(session, copy_id, FileState.MISSING)
    return h.client.get_file(record.id)


@pytest.mark.req("CLI-18")
def test_a_missing_copy_with_the_same_hash_is_uploaded_again(
    h: Harness, request: pytest.FixtureRequest
) -> None:
    path = h.p("m/same.txt")
    seen = _missing(h, request, path, b"content")
    assert seen.state == FileState.MISSING

    result = h.client.sync_file(h.local("same.txt", b"content"), path)

    assert result.action == SyncAction.UPDATED
    assert result.file is not None and result.file.id == seen.id
    assert result.file.state == FileState.AVAILABLE
    assert (h.store / path).read_bytes() == b"content"


@pytest.mark.req("CLI-18")
def test_new_content_for_a_missing_copy_removes_and_adds_the_file(
    h: Harness, request: pytest.FixtureRequest
) -> None:
    path = h.p("m/new.txt")
    seen = _missing(h, request, path, b"old")

    result = h.client.sync_file(h.local("new.txt", b"new content"), path)

    assert result.action == SyncAction.UPDATED
    assert result.file is not None
    assert result.file.hash == md5(b"new content")
    assert result.file.state == FileState.AVAILABLE
    assert h.client.get_file(seen.id).deleted_at is not None
    assert (h.store / path).read_bytes() == b"new content"


@pytest.mark.req("CLI-18")
def test_new_content_for_a_missing_copy_keeps_copies_elsewhere(
    h: Harness, request: pytest.FixtureRequest
) -> None:
    path = h.p("m/two.txt")
    seen = _missing(h, request, path, b"old")
    h.put(path, b"old", root=h.secondary)
    h.client.register_file(path, md5(b"old"), 3, storage_location="secondary")
    local = h.local("two.txt", b"new content")

    for dry_run in (True, False):
        with pytest.raises(SyncError, match="secondary") as info:
            h.client.sync_file(local, path, dry_run=dry_run)
        assert info.value.file.id == seen.id

    live = h.client.get_file_by_path(path)
    assert live.hash == md5(b"old")
    assert {c.storage_location: c.state for c in live.storage_locations} == {
        "primary": FileState.MISSING,
        "secondary": FileState.AVAILABLE,
    }


def _scanned_unknown(
    h: Harness, request: pytest.FixtureRequest, path: str, data: bytes
) -> FileRead:
    """A file whose object matches its hash but whose copy an index scan left ``unknown``.

    The scan did not accept external changes, so it recorded the object's size and
    mtime without comparing the content; a repeat registration then keeps that state.
    """
    h.put(path, data)
    record = h.client.register_file(path, md5(data), len(data))
    if isinstance(h.client, FakeHelioPuddleClient):
        return record
    ctx: AppContext = request.getfixturevalue("ctx")
    mtime = (h.store / path).stat().st_mtime
    with ctx.write_session() as session:
        for copy in session.scalars(select(FileStorageLocation)):
            if copy.file_id == record.id:
                copy.state = FileState.UNKNOWN
                copy.hash = None
                copy.size = len(data)
                copy.mtime = datetime.fromtimestamp(mtime, UTC)
    return h.client.get_file(record.id)


@pytest.mark.req("CLI-18")
def test_an_unknown_copy_with_the_local_hash_is_accepted(
    h: Harness, request: pytest.FixtureRequest
) -> None:
    path = h.p("u/same.txt")
    seen = _scanned_unknown(h, request, path, b"content")

    result = h.client.sync_file(h.store / path, path, in_place=True, metadata={"k": 1})

    assert result.file is not None and result.file.id == seen.id
    assert result.file.state == FileState.AVAILABLE
    assert result.file.hash == md5(b"content")
    assert result.file.metadata == {"k": 1}


@pytest.mark.req("CLI-18")
def test_accept_with_an_expected_hash_refuses_other_content(h: Harness) -> None:
    path = h.p("u/other.txt")
    h.put(path, b"right")
    record = h.client.register_file(path, md5(b"wrong"), 5)
    assert record.state == FileState.UNKNOWN

    with pytest.raises(HelioPuddleError) as info:
        h.client.accept_file(path, expected_hash=md5(b"wrong"))
    assert info.value.status_code == 409
    assert h.client.get_file(record.id).state == FileState.UNKNOWN

    accepted = h.client.accept_file(path, expected_hash=md5(b"right").upper())
    assert accepted.state == FileState.AVAILABLE
    assert accepted.hash == md5(b"right")
