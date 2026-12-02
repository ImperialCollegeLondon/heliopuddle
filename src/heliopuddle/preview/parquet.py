"""Parquet previews: the footer, then only the row groups that hold the first 100 rows."""

from __future__ import annotations

from typing import IO, Any, BinaryIO

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from heliopuddle.preview.cells import (
    MAX_COLUMNS,
    MAX_ROWS,
    Content,
    attribute_text,
    make_table,
    short_float,
)
from heliopuddle.server.schemas.preview import PreviewColumn

_ARROW_SCHEMA_KEY = b"ARROW:schema"  # Arrow's serialised schema: binary noise for a reader


def preview_parquet(stream: BinaryIO) -> Content:
    """Schema types, key-value metadata, total rows and the first 100 rows.

    Only the footer and the first 100 columns of the leading row groups that
    hold the first 100 rows are read.

    Args:
        stream: the seekable file content.

    Raises:
        Exception: pyarrow's error when the content is not Parquet.
    """
    parquet = pq.ParquetFile(stream, pre_buffer=False)
    metadata = parquet.metadata
    schema = parquet.schema_arrow
    columns = [PreviewColumn(name=field.name, type=str(field.type)) for field in schema]
    shown = list(range(min(len(columns), MAX_COLUMNS)))
    row_groups = _leading_row_groups(metadata)
    rows: list[list[Any]] = []
    if shown and row_groups:
        names = [schema.names[i] for i in shown]
        batches = parquet.iter_batches(
            batch_size=MAX_ROWS, row_groups=row_groups, columns=names, use_threads=False
        )
        batch = next(iter(batches), None)
        if batch is not None:
            values = [_column_values(batch.column(i)) for i in range(batch.num_columns)]
            rows = [list(row) for row in zip(*values, strict=True)]
    attributes = {
        key.decode("utf-8", "replace"): attribute_text(value.decode("utf-8", "replace"))
        for key, value in (metadata.metadata or {}).items()
        if key != _ARROW_SCHEMA_KEY
    }
    total = metadata.num_rows
    table = make_table(columns, rows, more_rows=total > len(rows), total_rows=total)
    return Content(kind="table", tables=[table], attributes=attributes)


def _leading_row_groups(metadata: Any) -> list[int]:
    """The row groups that hold the first :data:`MAX_ROWS` rows."""
    row_groups: list[int] = []
    covered = 0
    for index in range(metadata.num_row_groups):
        if covered >= MAX_ROWS:
            break
        row_groups.append(index)
        covered += metadata.row_group(index).num_rows
    return row_groups


_TAIL = 8
"""A Parquet file ends with its 4-byte footer length and ``PAR1``."""


MAX_FOOTER = 16 * 1024 * 1024
"""The largest Parquet footer parsed in the server process (API-18).

Its metadata expands several times in memory, so a remote file with a larger
footer (many columns times many row groups) is not previewed.
"""


def _footer_length(stream: BinaryIO, size: int) -> int:
    """The footer length from the file's last 8 bytes, before anything is parsed."""
    if size < 12:
        raise ValueError("the file is too small to be Parquet")
    stream.seek(size - _TAIL)
    tail = stream.read(_TAIL)
    if tail[4:] != b"PAR1":
        raise ValueError("the file does not end with the Parquet magic bytes")
    length = int.from_bytes(tail[:4], "little")
    if length > size - 12:
        raise ValueError("the Parquet footer length is larger than the file")
    return length


def _needed_ranges(stream: BinaryIO, size: int) -> list[tuple[int, int]]:
    """``(offset, length)`` of every byte :func:`preview_parquet` reads.

    The leading magic, the footer, and the chunks of the first
    :data:`MAX_COLUMNS` columns in the row groups that hold the first rows.
    """
    parquet = pq.ParquetFile(stream, pre_buffer=False)
    metadata = parquet.metadata
    names = set(parquet.schema_arrow.names[:MAX_COLUMNS])
    stream.seek(size - _TAIL)
    footer = int.from_bytes(stream.read(_TAIL)[:4], "little")
    ranges = [(0, 4), (size - _TAIL - footer, footer + _TAIL)]
    for index in _leading_row_groups(metadata):
        group = metadata.row_group(index)
        for position in range(group.num_columns):
            column = group.column(position)
            if column.path_in_schema.split(".")[0] not in names:
                continue
            start = column.data_page_offset
            if column.has_dictionary_page and column.dictionary_page_offset is not None:
                start = min(start, column.dictionary_page_offset)
            ranges.append((start, column.total_compressed_size))
    return ranges


def copy_needed_parts(stream: BinaryIO, size: int, target: IO[bytes], budget: int) -> bool:
    """Copy only what a preview reads into ``target``, at the same offsets.

    The rest of ``target`` is left as holes (zeros), so a Parquet file on a
    remote storage location is previewed from a local copy without
    downloading all of it: the footer and the leading row groups' first
    columns are enough (API-18).

    Args:
        stream: the seekable remote content.
        size: its size in bytes.
        target: a writable, seekable local file.
        budget: the most bytes copied.

    Returns:
        False when those parts are more than ``budget`` bytes, or the footer
        is over :data:`MAX_FOOTER` (checked before it is parsed; nothing useful
        was copied); True when ``target`` is ready to preview.

    Raises:
        ValueError: the metadata points outside the file.
        Exception: pyarrow's error when the content is not Parquet.
    """
    if _footer_length(stream, size) > min(budget, MAX_FOOTER):
        return False  # parsing it would take the server's memory
    ranges = _needed_ranges(stream, size)
    if sum(length for _, length in ranges) > budget:
        return False
    for start, length in ranges:
        if start < 0 or length < 0 or start + length > size:
            raise ValueError("the Parquet metadata points outside the file")
        stream.seek(start)
        target.seek(start)
        left = length
        while left > 0 and (chunk := stream.read(min(left, 1024 * 1024))):
            target.write(chunk)
            left -= len(chunk)
    target.truncate(size)
    target.flush()
    return True


def preview_parquet_path(path: str) -> Content:
    """:func:`preview_parquet` of a local file (used by the preview sandbox)."""
    with open(path, "rb") as stream:
        return preview_parquet(stream)


def _column_values(column: Any) -> list[Any]:
    """A column's values as Python objects, keeping float32/float16 at their own precision."""
    if pa.types.is_float32(column.type) or pa.types.is_float16(column.type):
        width = np.float32 if pa.types.is_float32(column.type) else np.float16
        return [None if v is None else short_float(width(v)) for v in column.to_pylist()]
    return column.to_pylist()
