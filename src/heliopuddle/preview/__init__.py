"""Bounded previews of file content (API-18). See docs/design/preview.md.

This package knows nothing about the database or storage locations: it gets a
file name, a function that opens the content, the size, and (when the storage
location has one) a local path, and returns a
:class:`~heliopuddle.server.schemas.preview.FilePreview`.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, BinaryIO, cast

from heliopuddle.preview import text
from heliopuddle.preview.cells import Content, clip
from heliopuddle.preview.sandbox import PreviewFailed, Reader, is_transient, run_sandboxed
from heliopuddle.preview.streams import GuardedReader, StorageReadError
from heliopuddle.server.schemas.preview import FilePreview, PreviewKind

__all__ = ["Format", "StorageReadError", "build_preview", "format_of", "is_transient"]

COPY_CHUNK = 1024 * 1024

DEFAULT_MEMORY = 1_000_000_000
"""Bytes a CDF or Parquet preview may allocate (``HELIOPUDDLE_PREVIEW_MEMORY``)."""

DEFAULT_TIMEOUT = 60.0
"""Seconds a CDF or Parquet preview may take (``HELIOPUDDLE_PREVIEW_TIMEOUT``)."""


@dataclass(frozen=True)
class Format:
    """A previewable format.

    Attributes:
        name: the ``format`` reported in the preview.
        reader: which reader handles it.
        media_type: the format's media type.
    """

    name: str
    reader: str
    media_type: str


_FORMATS: dict[str, Format] = {
    ".csv": Format("csv", "csv", "text/csv"),
    ".tsv": Format("tsv", "tsv", "text/tab-separated-values"),
    ".json": Format("json", "json", "application/json"),
    ".jsonl": Format("jsonl", "jsonl", "application/jsonl"),
    ".ndjson": Format("ndjson", "jsonl", "application/x-ndjson"),
    ".txt": Format("txt", "text", "text/plain"),
    ".log": Format("log", "text", "text/plain"),
    ".md": Format("markdown", "markdown", "text/markdown"),
    ".markdown": Format("markdown", "markdown", "text/markdown"),
    ".png": Format("png", "image", "image/png"),
    ".jpg": Format("jpeg", "image", "image/jpeg"),
    ".jpeg": Format("jpeg", "image", "image/jpeg"),
    ".gif": Format("gif", "image", "image/gif"),
    ".webp": Format("webp", "image", "image/webp"),
    ".svg": Format("svg", "image", "image/svg+xml"),
    ".parquet": Format("parquet", "parquet", "application/vnd.apache.parquet"),
    ".cdf": Format("cdf", "cdf", "application/x-cdf"),
}


def format_of(name: str) -> Format | None:
    """The preview format of a file name, by extension (case-insensitive), or None."""
    base = name.rsplit("/", 1)[-1].lower()
    dot = base.rfind(".")
    return _FORMATS.get(base[dot:]) if dot > 0 else None


def _human_bytes(count: int) -> str:
    value = float(count)
    for unit in ("bytes", "kB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "bytes" else f"{value:.3g} {unit}"
        value /= 1000
    raise AssertionError("unreachable")  # pragma: no cover


_ABSOLUTE_PATH = re.compile(r"(?<![\w.:/])(?:/[^\s'\":/]+)+/?")


def error_message(error: BaseException, *paths: str | None) -> str:
    """A short message for a parse failure: exception type and text, no paths.

    Args:
        error: the parse error.
        paths: local paths that must not appear in the message.
    """
    name, text = (
        (error.name, error.text)
        if isinstance(error, PreviewFailed)
        else (type(error).__name__, str(error))
    )
    for path in paths:
        if path:
            text = text.replace(path, "<file>")
    text = _ABSOLUTE_PATH.sub("<file>", text)
    return clip(f"{name}: {text}" if text else name, 300)


def build_preview(
    *,
    file_id: int,
    name: str,
    opener: Callable[[], BinaryIO],
    size: int | None,
    max_bytes: int,
    local_path: str | None = None,
    storage_location: str | None = None,
    memory: int = DEFAULT_MEMORY,
    timeout: float = DEFAULT_TIMEOUT,
    local_root: str | None = None,
) -> FilePreview:
    """Build the preview of one file's content, reading only what its format needs.

    Args:
        file_id: the file id reported in the preview.
        name: the file name or path; its extension picks the format.
        opener: opens the content for binary reading (called at most once).
        size: the content's size in bytes, if known.
        max_bytes: the largest CDF or Parquet file copied to a temporary file
            when there is no local path (``HELIOPUDDLE_PREVIEW_MAX_BYTES``).
        local_path: a local path of the same content, if the storage has one.
        storage_location: the storage location reported in the preview.
        memory: bytes a CDF or Parquet reader may allocate in its child process.
        timeout: seconds a CDF or Parquet reader may take.
        local_root: the local storage root ``local_path`` lies below; the
            reader opens it without following links below the root (STO-15).

    Returns:
        The preview; content that cannot be parsed gives kind ``error``.

    Raises:
        FileNotFoundError: the content is gone.
        StorageReadError: the storage could not be opened or read.
    """
    fmt = format_of(name)
    preview = FilePreview(
        file_id=file_id,
        kind="none",
        format=fmt.name if fmt else None,
        media_type=fmt.media_type if fmt else None,
        storage_location=storage_location,
    )
    if fmt is None:
        preview.message = "There is no preview for this file type."
        return preview
    if fmt.reader == "image":
        preview.kind = "image"
        return preview
    guards: list[GuardedReader] = []

    def open_guarded() -> BinaryIO:
        try:
            source = opener()
        except FileNotFoundError:
            raise
        except Exception as error:
            raise StorageReadError(f"storage open failed ({type(error).__name__})") from None
        guards.append(GuardedReader(source))
        return cast(BinaryIO, guards[-1])

    temp_paths: list[str] = []
    try:
        content = _read(
            fmt,
            open_guarded,
            size,
            local_path,
            temp_paths,
            _Bounds(max_bytes, memory, timeout, local_root),
        )
    except (FileNotFoundError, StorageReadError):
        raise
    except Exception as error:
        failure = next((g.failure for g in guards if g.failure is not None), None)
        if failure is not None:
            raise failure from None
        content = Content(kind="error", message=error_message(error, local_path, *temp_paths))
    finally:
        for guard in guards:
            guard.close()
    return _fill(preview, content)


def _fill(preview: FilePreview, content: Content) -> FilePreview:
    kind: PreviewKind = content.kind
    preview.kind = kind
    preview.tables = content.tables
    preview.text = content.text
    preview.text_truncated = content.text_truncated
    preview.attributes = content.attributes
    preview.message = content.message
    return preview


@dataclass(frozen=True)
class _Bounds:
    max_bytes: int
    memory: int
    timeout: float
    root: str | None = None


def _read(
    fmt: Format,
    open_guarded: Callable[[], BinaryIO],
    size: int | None,
    local_path: str | None,
    temp_paths: list[str],
    bounds: _Bounds,
) -> Content:
    reader = fmt.reader
    if reader in ("csv", "tsv"):
        return text.preview_csv(open_guarded(), size, tab=reader == "tsv")
    if reader == "text":
        return text.preview_lines(open_guarded(), size)
    if reader == "markdown":
        return text.preview_markdown(open_guarded(), size)
    if reader == "json":
        return text.preview_json(open_guarded(), size)
    if reader == "jsonl":
        return text.preview_jsonl(open_guarded(), size)
    binary: Reader = "parquet" if reader == "parquet" else "cdf"
    if local_path is not None:
        return run_sandboxed(
            binary, local_path, memory=bounds.memory, timeout=bounds.timeout, root=bounds.root
        )
    return _read_copy(fmt, binary, open_guarded, size, temp_paths, bounds)


def _copy_whole(source: BinaryIO, target: IO[bytes], limit: int) -> bool:
    """Copy ``source`` into ``target``; False (stopped) once more than ``limit`` bytes."""
    copied = 0
    while chunk := source.read(COPY_CHUNK):
        copied += len(chunk)
        if copied > limit:
            return False
        target.write(chunk)
    target.flush()
    return True


def _read_copy(
    fmt: Format,
    binary: Reader,
    open_guarded: Callable[[], BinaryIO],
    size: int | None,
    temp_paths: list[str],
    bounds: _Bounds,
) -> Content:
    """Preview a CDF or Parquet file on storage without local paths from a local copy.

    A CDF is copied whole; of a Parquet file only the parts the preview reads.
    """
    too_large = Content(
        kind="too_large",
        message=(
            f"This storage location has no local file paths, and {fmt.name.upper()} content "
            f"over {_human_bytes(bounds.max_bytes)} is not copied to preview it."
        ),
    )
    if size is None or (binary == "cdf" and size > bounds.max_bytes):
        return too_large
    with tempfile.NamedTemporaryFile(prefix="hp-preview-", suffix=f".{binary}") as temp:
        temp_paths.append(temp.name)
        if binary == "parquet":
            from heliopuddle.preview.parquet import copy_needed_parts

            copied = copy_needed_parts(open_guarded(), size, temp, bounds.max_bytes)
        else:
            copied = _copy_whole(open_guarded(), temp, bounds.max_bytes)
        if not copied:
            return too_large
        return run_sandboxed(binary, temp.name, memory=bounds.memory, timeout=bounds.timeout)
