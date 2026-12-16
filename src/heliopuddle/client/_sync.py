"""Keeping a path in heliopuddle in step with a local file (CLI-18).

Built only on the client's public file methods, so the real client and
:class:`heliopuddle.testing.FakeHelioPuddleClient` share the same code.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any

from heliopuddle.client._sync_state import (
    GONE_STATES,
    Put,
    check_replaceable,
    check_synced,
    copy_state,
    needs_record_changes,
    normalised_metadata,
    refuse_other_copies,
    same_metadata,
    utc,
)
from heliopuddle.client.errors import ConflictError, HelioPuddleError, NotFoundError, SyncError
from heliopuddle.server.schemas import FileCreate, FileRead, FileState
from heliopuddle.storage.hashing import file_digest


class SyncAction(StrEnum):
    """What a sync did, or in a dry run would do."""

    ADDED = "added"
    """A new file was registered or uploaded."""
    UPDATED = "updated"
    """The live file got the new content."""
    METADATA = "metadata"
    """Same content; the metadata or content date was changed."""
    REMOVED = "removed"
    """The live file was removed."""
    UNCHANGED = "unchanged"
    """Nothing needed to change."""


@dataclass(frozen=True)
class SyncResult:
    """The outcome of :meth:`SyncMixin.sync_file` or :meth:`SyncMixin.sync_removed`.

    Attributes:
        action: what was done (or, in a dry run, would be done).
        file: the record afterwards; in a dry run, or when nothing was live,
            the record as it was (None if there was none).
    """

    action: SyncAction
    file: FileRead | None


class _Unset(Enum):
    UNSET = "unset"


UNSET = _Unset.UNSET
"""Default of ``current``: look the live file up."""


class SyncMixin:
    """``sync_file`` and ``sync_removed`` of the client and the fake (CLI-18)."""

    get_file_by_path: Callable[..., FileRead]
    accept_file: Callable[..., FileRead]
    update_metadata: Callable[..., FileRead]
    set_content_date: Callable[..., FileRead]
    remove_file: Callable[..., FileRead]
    # Internal hooks of the client and the fake: ``add_file`` with a known
    # digest and ``register_file``, each also telling whether it wrote or
    # created anything, and the name of the default storage location.
    _upload: Callable[..., tuple[FileRead, bool]]
    _register: Callable[[FileCreate], tuple[FileRead, bool]]
    _default_storage_location: Callable[[], str]

    def sync_file(
        self,
        local_path: str | Path,
        path: str,
        storage_location: str | None = None,
        metadata: dict[str, Any] | None = None,
        *,
        in_place: bool = False,
        content_date: datetime | None = None,
        current: FileRead | _Unset | None = UNSET,
        dry_run: bool = False,
    ) -> SyncResult:
        """Make the live file at ``path`` hold ``local_path``'s content.

        The local file is hashed once (md5 and size, one read) and compared
        with the live record and its copy in ``storage_location``:

        - no live file: the file is added, with :meth:`register_file` when
          ``in_place`` (the content is already at ``path`` in the storage
          location, e.g. a store shared with the caller) or :meth:`add_file`
          otherwise. If another writer added different content meanwhile, it
          is replaced as below;
        - the same hash and an ``available`` copy: only the metadata and
          content date are brought in line;
        - the same hash but the copy is not ``available`` (or absent): the
          content is put there again, registered when ``in_place``, else
          uploaded;
        - a different hash: the content is replaced. An ``available`` copy is
          overwritten (``add_file(..., overwrite=True)``). An ``unknown`` copy
          is first accepted as the store holds it (kept if that is the local
          content, which is how ``in_place`` changes are taken), then
          overwritten. A copy that is ``missing``, ``deleted``, absent, or
          ``unknown`` with its object gone cannot be overwritten or accepted:
          the file is removed and added again, unless it has copies in other
          storage locations (then :class:`SyncError`).

        Afterwards the record must have the local hash and an ``available``
        copy in the storage location, and ``metadata`` (if given) replaces
        the record's metadata and ``content_date`` (if given) is set. A busy
        path is retried as the client's ``busy_retries`` says.

        Args:
            local_path: the local file with the wanted content.
            path: relative, ``/``-separated path in the store.
            storage_location: storage location name; None means the project's first.
            metadata: the file's whole metadata; None leaves it as it is. It is
                sent and compared as the server stores it on a replace:
                top-level ``None`` values dropped, as JSON (a tuple is a list).
            in_place: the content is already at ``path`` in the storage location.
            content_date: the file's content date; None leaves it as it is.
            current: the live record at ``path`` when the caller already has it
                (e.g. from :meth:`find_all`), or None if there is none; looked up
                when omitted.
            dry_run: work out the action without changing anything.

        Returns:
            What was (or would be) done, and the record.

        Raises:
            FileNotFoundError: ``local_path`` is not a file.
            PathNotSelectedError: a ``ValueError``; the storage location does not
                select ``path`` (nothing is written; not raised in a dry run).
            SyncError: the record does not have the local hash, or its copy is
                not ``available`` (e.g. the store object did not match), or
                the content cannot be replaced (see above); also in a dry run
                when that is already known.
            BusyError: the path was still busy after the retries.
            HelioPuddleError: any other API error.
        """
        source = Path(local_path)
        if not source.is_file():
            raise FileNotFoundError(f"not a file: {source}")
        digest, size = file_digest(source)
        if current is UNSET:
            current = self._live_or_none(path)
        elif current is not None and current.deleted_at is not None:
            current = None  # stale: nothing of it is live any more
        location = storage_location or self._default_storage_location()
        if metadata is not None:
            metadata = normalised_metadata(metadata)
        put = Put(source, path, digest, size, location, metadata, content_date, in_place)

        if current is not None and _in_step(current, put):
            if not needs_record_changes(current, metadata, content_date):
                return SyncResult(SyncAction.UNCHANGED, current)
            if dry_run:
                return SyncResult(SyncAction.METADATA, current)
            changed = self._apply_record_changes(current, metadata, content_date)
            return SyncResult(SyncAction.METADATA, changed)
        if current is not None:
            check_replaceable(current, put)
        if dry_run:
            action = SyncAction.ADDED if current is None else SyncAction.UPDATED
            return SyncResult(action, current)

        if current is None:
            action, record = self._sync_new_or_race(put)
        else:
            action, record = SyncAction.UPDATED, self._converge(put, current)
        check_synced(record, put)
        if action == SyncAction.UNCHANGED and needs_record_changes(record, metadata, content_date):
            action = SyncAction.METADATA
        return SyncResult(action, self._apply_record_changes(record, metadata, content_date))

    def sync_removed(
        self,
        path: str,
        *,
        current: FileRead | _Unset | None = UNSET,
        dry_run: bool = False,
    ) -> SyncResult:
        """Make sure no live file is at ``path``, removing it if there is one.

        A ``current`` that is already deleted, or that another writer removed
        meanwhile (``404`` on the delete), is stale: the path is looked up
        again, and a file another writer has since added there is removed.

        Args:
            path: relative, ``/``-separated path in the store.
            current: the live record at ``path`` when the caller already has it,
                or None if there is none; looked up when omitted.
            dry_run: work out the action without changing anything.

        Returns:
            ``removed`` with the deleted record, or ``unchanged`` when nothing
            was live at ``path``.

        Raises:
            SyncError: the file is still live after the delete (a store delete
                failed, or a changed object was kept as ``unknown``).
            BusyError: the path was still busy after the retries.
            HelioPuddleError: any other API error.
        """
        if current is UNSET or (current is not None and current.deleted_at is not None):
            current = self._live_or_none(path)
        if current is None:
            return SyncResult(SyncAction.UNCHANGED, None)
        if dry_run:
            return SyncResult(SyncAction.REMOVED, current)
        try:
            record = self.remove_file(current.id)
        except NotFoundError:  # removed by another writer meanwhile; the path may be live again
            current = self._live_or_none(path)
            if current is None:
                return SyncResult(SyncAction.UNCHANGED, None)
            record = self.remove_file(current.id)
        if record.deleted_at is None:
            states = ", ".join(f"{c.storage_location}={c.state}" for c in record.storage_locations)
            raise SyncError(f"{path!r} is still live after the delete: {states}", record)
        return SyncResult(SyncAction.REMOVED, record)

    # -- helpers -------------------------------------------------------------

    def _live_or_none(self, path: str) -> FileRead | None:
        try:
            return self.get_file_by_path(path)
        except NotFoundError:
            return None

    def _sync_new_or_race(self, put: Put) -> tuple[SyncAction, FileRead]:
        """Add the file; ``unchanged`` if another writer added the same content meanwhile."""
        try:
            record, wrote = self._sync_new(put)
        except ConflictError as conflict:  # another writer added other content meanwhile
            return SyncAction.UPDATED, self._converge(put, conflict.file)
        return (SyncAction.ADDED if wrote else SyncAction.UNCHANGED), record

    def _sync_new(self, put: Put) -> tuple[FileRead, bool]:
        """Register (``in_place``) or upload the content; also on a copy with the same hash.

        Returns:
            The record, and whether a file was created or content written
            (False: an identical file was already there).
        """
        if put.in_place:
            body = FileCreate(
                path=put.path,
                hash=put.digest,
                size=put.size,
                storage_location=put.storage_location,
                metadata=put.metadata,
                content_date=put.content_date,
            )
            return self._register(body)
        return self._add(put, overwrite=False)

    def _add(self, put: Put, *, overwrite: bool) -> tuple[FileRead, bool]:
        """``add_file`` of the local file, without hashing it again."""
        return self._upload(
            put.source,
            put.path,
            put.storage_location,
            put.metadata,
            overwrite=overwrite,
            content_date=put.content_date,
            digest=(put.digest, put.size),
        )

    def _converge(self, put: Put, current: FileRead, *, accept: bool = True) -> FileRead:
        """Bring the live ``current``, not yet in step, to the local content."""
        state = copy_state(current, put.storage_location)
        if current.hash == put.digest:
            if state == FileState.AVAILABLE:
                return current
            # The server reserves a copy with the same hash again unless it is available.
            record = self._sync_new(put)[0]
            if copy_state(record, put.storage_location) == FileState.UNKNOWN:
                # The writer has this content locally, so it can vouch for the object: a
                # repeat registration keeps an earlier unknown (an index scan that did not
                # accept external changes), and accepting with the hash settles it.
                return self._accept_same(put, record) or record
            return record
        if state == FileState.UNKNOWN and accept:
            accepted = self._accept(put, current)
            if accepted is not None:
                return self._converge(put, accepted, accept=False)
            state = None  # its object is gone: like a missing copy
        if state == FileState.UNKNOWN or state in GONE_STATES:
            return self._remove_and_add(put, current)
        return self._overwrite(put, current)  # available, or owned by an operation

    def _accept_same(self, put: Put, record: FileRead) -> FileRead | None:
        """Accept the ``unknown`` copy only if its object has the local hash; else None."""
        try:
            return self.accept_file(
                record.id, storage_location=put.storage_location, expected_hash=put.digest
            )
        except HelioPuddleError as error:
            if type(error) is HelioPuddleError and error.status_code == 409:
                return None  # another content, or the object is gone: stays unknown
            raise

    def _accept(self, put: Put, current: FileRead) -> FileRead | None:
        """Accept the ``unknown`` copy as the store holds it; None if it cannot be (``409``)."""
        try:
            return self.accept_file(current.id, storage_location=put.storage_location)
        except HelioPuddleError as error:
            if type(error) is HelioPuddleError and error.status_code == 409:
                return None  # the object is missing, or the copy changed meanwhile
            raise

    def _overwrite(self, put: Put, current: FileRead) -> FileRead:
        try:
            return self._add(put, overwrite=True)[0]
        except ConflictError as conflict:  # the copy is not overwritable (any more)
            raise SyncError(
                f"cannot overwrite {put.path!r}: {conflict.detail}", conflict.file
            ) from None

    def _remove_and_add(self, put: Put, current: FileRead) -> FileRead:
        """Replace a file whose copy can be neither overwritten nor accepted."""
        refuse_other_copies(current, put)
        removed = self.remove_file(current.id)
        if removed.deleted_at is None:
            raise SyncError(f"could not remove {put.path!r} to add it again", removed)
        try:
            return self._sync_new(put)[0]
        except ConflictError as conflict:
            raise SyncError(
                f"another writer added {put.path!r} again meanwhile", conflict.file
            ) from None

    def _apply_record_changes(
        self, record: FileRead, metadata: dict[str, Any] | None, content_date: datetime | None
    ) -> FileRead:
        if metadata is not None and not same_metadata(record.metadata, metadata):
            record = self.update_metadata(record.id, metadata, replace=True)
        if content_date is not None and utc(record.content_date) != utc(content_date):
            record = self.set_content_date(record.id, content_date)
        return record


def _in_step(record: FileRead, put: Put) -> bool:
    """The record has the local hash and an ``available`` copy in the storage location."""
    return record.hash == put.digest and (
        copy_state(record, put.storage_location) == FileState.AVAILABLE
    )
