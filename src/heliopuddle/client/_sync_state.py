"""Pure helpers of :mod:`heliopuddle.client._sync`: what is put, and checks on records."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from heliopuddle.client.errors import SyncError
from heliopuddle.server.schemas import FileRead, FileState

GONE_STATES = frozenset({FileState.MISSING, FileState.DELETED, None})
"""Copy states (None: no copy) that neither an overwrite nor an accept can replace."""


@dataclass(frozen=True)
class Put:
    """What :meth:`SyncMixin.sync_file` puts at a path.

    Attributes:
        source: the local file.
        path: the path in the store.
        digest: the local file's md5.
        size: the local file's size.
        storage_location: the storage location's name (the default resolved).
        metadata: the wanted metadata, or None to leave it.
        content_date: the wanted content date, or None to leave it.
        in_place: the content is already at ``path`` in the storage location.
    """

    source: Path
    path: str
    digest: str
    size: int
    storage_location: str
    metadata: dict[str, Any] | None
    content_date: datetime | None
    in_place: bool


def copy_state(record: FileRead, storage_location: str) -> FileState | None:
    """The state of the record's copy in ``storage_location``; None if it has none there."""
    for copy in record.storage_locations:
        if copy.storage_location == storage_location:
            return copy.state
    return None


def check_replaceable(record: FileRead, put: Put) -> None:
    """Refuse new content for a file whose copy is gone while it has other copies.

    A copy that is ``missing``, ``deleted`` or absent can be neither overwritten
    nor accepted, so new content needs the file removed and added again. That
    would delete the file's copies in other storage locations too, so it is
    done only when there are none.

    Raises:
        SyncError: the copy in ``put.storage_location`` is gone and the file
            has live copies elsewhere.
    """
    state = copy_state(record, put.storage_location)
    if record.hash != put.digest and state in GONE_STATES:
        refuse_other_copies(record, put)


def refuse_other_copies(record: FileRead, put: Put) -> None:
    """Raise :class:`SyncError` if the file has a live copy outside ``put.storage_location``.

    Called before the file is removed to be added again, which would delete
    those copies too.
    """
    others = [
        c.storage_location
        for c in record.storage_locations
        if c.storage_location != put.storage_location and c.state != FileState.DELETED
    ]
    if others:
        state = copy_state(record, put.storage_location)
        what = state.value if state is not None else "absent"
        raise SyncError(
            f"cannot put new content at {put.path!r}: its copy in "
            f"{put.storage_location!r} is {what} and it has copies in {', '.join(others)} "
            "(accept or remove the file first)",
            record,
        )


def check_synced(record: FileRead, put: Put) -> None:
    """Raise :class:`SyncError` unless the record has the local hash and an available copy."""
    if record.hash != put.digest:
        raise SyncError(
            f"heliopuddle has hash {record.hash} for {put.path!r}, expected {put.digest}", record
        )
    state = copy_state(record, put.storage_location)
    if state != FileState.AVAILABLE:
        what = state.value if state is not None else "absent"
        raise SyncError(
            f"the copy of {put.path!r} in {put.storage_location!r} is {what}, expected available",
            record,
        )


def needs_record_changes(
    record: FileRead, metadata: dict[str, Any] | None, content_date: datetime | None
) -> bool:
    """Whether the record's metadata or content date differ from the wanted ones."""
    if metadata is not None and not same_metadata(record.metadata, metadata):
        return True
    return content_date is not None and utc(record.content_date) != utc(content_date)


def same_metadata(stored: dict[str, Any] | None, wanted: dict[str, Any]) -> bool:
    """Whether ``stored`` is what replacing the metadata with ``wanted`` leaves.

    The server drops top-level ``None`` values on a replace and returns JSON
    (a tuple comes back as a list), so ``wanted`` is compared in that form;
    no metadata and an empty object are the same.
    """
    return as_json(stored or {}) == normalised_metadata(wanted)


def normalised_metadata(metadata: dict[str, Any]) -> Any:
    """``metadata`` without top-level ``None`` values, as JSON gives it back."""
    return as_json({k: v for k, v in metadata.items() if v is not None})


def as_json(value: dict[str, Any]) -> Any:
    """``value`` after a JSON round trip; as it is if it is not JSON."""
    try:
        return json.loads(json.dumps(value))
    except (TypeError, ValueError):  # not JSON: the server would refuse it anyway
        return value


def utc(value: datetime | None) -> datetime | None:
    """``value`` in UTC; a naive time is taken as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
