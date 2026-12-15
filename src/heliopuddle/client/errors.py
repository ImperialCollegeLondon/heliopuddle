"""Exceptions raised by :class:`heliopuddle.client.HelioPuddleClient`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from heliopuddle.server.schemas import FileRead


class HelioPuddleError(Exception):
    """An API error.

    Attributes:
        status_code: the HTTP status code.
        detail: the server's ``detail`` (a string or a list of validation errors).
    """

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(f"{status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


class NotFoundError(HelioPuddleError):
    """The API answered ``404``: unknown project, storage location or file."""


class AuthenticationError(HelioPuddleError):
    """The caller is not authenticated (AUTH-15).

    Raised for a ``401`` from the API that a fresh token did not fix, and for a
    failed token request (bad password, ``invalid_grant``, unreachable or
    unsupported token endpoint). The message never contains the password or
    the token.
    """


class PermissionDeniedError(HelioPuddleError):
    """The caller is authenticated but lacks a role (``403``, AUTH-15).

    Attributes:
        required_roles: roles of which the caller needs at least one (empty if
            the server did not say).
    """

    def __init__(self, detail: Any, required_roles: list[str] | None = None) -> None:
        super().__init__(403, detail)
        self.required_roles = list(required_roles or [])


class ConflictError(HelioPuddleError):
    """A live file with a different hash, or a different version, exists at the path (``409``).

    Raised by :meth:`HelioPuddleClient.add_file` when the reservation is
    refused for that reason (nothing has been written to the store), and by
    :meth:`HelioPuddleClient.register_file`.

    Attributes:
        file: the existing record at that path.
    """

    def __init__(self, detail: Any, file: FileRead) -> None:
        super().__init__(409, detail)
        self.file = file


class BusyError(HelioPuddleError):
    """The path is owned by another operation (``409`` with ``Retry-After``).

    Raised by a call that starts an operation on a path (for example
    :meth:`HelioPuddleClient.add_file`, :meth:`HelioPuddleClient.register_file`,
    ``remove_file`` or ``accept_file``) when an upload, overwrite or delete of
    the path is in progress; nothing has been changed. Such calls are retried
    first as ``busy_retries`` and ``max_busy_wait`` say (CLI-17). Try again
    later. Raised without retries during an upload whose reservation was taken
    over (the content, complete or abort request): the upload is aborted.

    Attributes:
        retry_after: seconds the server asked to wait, or None if it gave no
            usable value.
    """

    def __init__(self, detail: Any, retry_after: float | None) -> None:
        super().__init__(409, detail)
        self.retry_after = retry_after


class PathNotSelectedError(ValueError):
    """The storage location does not hold this path (CLI-19).

    Raised by :meth:`HelioPuddleClient.add_file` and :meth:`HelioPuddleClient.sync_file`
    before any byte is written, when the target storage location's ``paths``
    (``project_subfolder``, ``include``, ``exclude``) do not select the path.

    Attributes:
        storage_location: the storage location's name.
        path: the refused project path.
        reason: why the path is not selected.
    """

    def __init__(self, storage_location: str, path: str, reason: str) -> None:
        super().__init__(f"storage location {storage_location!r} does not hold {path!r}: {reason}")
        self.storage_location = storage_location
        self.path = path
        self.reason = reason


class IntegrityError(Exception):
    """Downloaded content does not match the hash in the record.

    Not an API error (the API answered fine; the store content is wrong), so
    it does not derive from :class:`HelioPuddleError`.

    Attributes:
        file: the record that was downloaded.
        expected: the hash in the record.
        actual: the md5 of the content read from the store.
    """

    def __init__(self, file: FileRead, actual: str) -> None:
        super().__init__(
            f"content of {file.path!r} (file {file.id}) does not match its record: "
            f"expected md5 {file.hash}, got {actual}"
        )
        self.file = file
        self.expected = file.hash
        self.actual = actual


class SyncError(Exception):
    """A synced file did not end up as asked (CLI-18).

    Raised by :meth:`HelioPuddleClient.sync_file` when the record's hash is
    not the local file's or its copy is not ``available`` (for example, the
    store object did not match), or when the content cannot be replaced (the
    server refused the overwrite, or the copy is gone while the file has
    copies in other storage locations), and by :meth:`HelioPuddleClient.sync_removed`
    when the file is still live (a store delete failed, or changed content was
    kept). Not an API error: the API answered fine.

    Attributes:
        file: the record as heliopuddle has it now.
    """

    def __init__(self, message: str, file: FileRead) -> None:
        super().__init__(message)
        self.file = file
