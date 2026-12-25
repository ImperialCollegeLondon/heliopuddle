"""Run a binary-format preview (CDF, Parquet) in a child process with limits.

CDF and Parquet readers decompress inside native code: cdflib inflates a
compressed CDF's whole body in memory, and Arrow a whole Parquet page, before
anything is cut to the preview's 100 rows. So these readers run in a child
process with limits (:mod:`heliopuddle.sandbox`), of which at most
:data:`MAX_CONCURRENT` run at once. A preview over either limit is reported as
``too_large``; the server process itself never holds the decompressed data.
"""

from __future__ import annotations

import threading
from typing import Literal

from heliopuddle.preview.cells import Content
from heliopuddle.sandbox import ChildFailed as PreviewFailed
from heliopuddle.sandbox import LimitExceeded, Limits, run_limited

MAX_CONCURRENT = 2
"""Binary previews running at once; others wait their turn."""

Reader = Literal["cdf", "parquet"]

_READERS: dict[Reader, str] = {
    "cdf": "heliopuddle.preview.cdf:preview_cdf",
    "parquet": "heliopuddle.preview.parquet:preview_parquet_path",
}
_PRELOAD = ("heliopuddle.preview.cdf", "heliopuddle.preview.parquet")
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)

__all__ = ["BUSY", "PreviewFailed", "Reader", "is_transient", "run_sandboxed", "too_large"]


def too_large(reason: str) -> Content:
    """The ``too_large`` content for a preview stopped by a limit."""
    return Content(kind="too_large", message=f"This file is too large to preview: {reason}.")


BUSY = "Too many previews are being made; try again shortly."
"""The message of a preview refused because every slot stayed busy (never cached)."""


def is_transient(content_kind: str, message: str | None) -> bool:
    """Whether a preview result says only that it could not be made now (do not cache it)."""
    return content_kind == "too_large" and (
        message == BUSY or "took longer than" in (message or "")
    )


def run_sandboxed(
    reader: Reader, path: str, *, memory: int, timeout: float, root: str | None = None
) -> Content:
    """Read a CDF or Parquet preview of a local file in a limited child process.

    Args:
        reader: which reader to run.
        path: a local path of the file.
        memory: bytes the child may allocate beyond its own baseline.
        timeout: seconds before the child is killed; also the longest wait for
            a free slot (then :data:`BUSY`), so waiting requests cannot hold
            every server thread.
        root: the storage root ``path`` lies below; the child opens it without
            following links (STO-15).

    Returns:
        The preview content, or ``too_large`` content when a limit stopped it.

    Raises:
        PreviewFailed: the reader raised (the file is not of that format).
    """
    if not _slots.acquire(timeout=timeout):
        return Content(kind="too_large", message=BUSY)
    try:
        return run_limited(
            _READERS[reader], path, limits=Limits(memory, timeout), root=root, preload=_PRELOAD
        )
    except LimitExceeded as error:
        if error.limit == "time":
            return too_large(f"reading it took longer than {timeout:g} s")
        return too_large("reading it needed more memory than previews may use")
    finally:
        _slots.release()
