"""Previews that expand in memory are stopped, not the server (API-18)."""

from __future__ import annotations

import io
import json
import resource
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from cdflib.cdfwrite import CDF as CDFWriter

from heliopuddle.preview import build_preview
from heliopuddle.preview.text import JSON_TEXT_CHARS, preview_json
from heliopuddle.server.schemas import FilePreview

MB = 1_000_000


def _preview(path: Path, *, memory: int = 60 * MB, timeout: float = 30) -> FilePreview:
    return build_preview(
        file_id=1,
        name=path.name,
        opener=lambda: path.open("rb"),
        size=path.stat().st_size,
        max_bytes=10**9,
        local_path=str(path),
        memory=memory,
        timeout=timeout,
    )


def _cdf(path: Path, values: np.ndarray, *, compressed: bool) -> Path:
    writer = CDFWriter(str(path), cdf_spec={"Compressed": 9} if compressed else {})
    writer.write_var(
        {
            "Variable": "x",
            "Data_Type": 21,
            "Num_Elements": 1,
            "Rec_Vary": True,
            "Dim_Sizes": [],
            "Compress": 0,
        },
        var_attrs={},
        var_data=values,
    )
    writer.close()
    return path


def _rss_mb() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


@pytest.mark.req("API-18")
def test_a_compressed_cdf_that_expands_past_the_limit_is_too_large(tmp_path: Path) -> None:
    bomb = _cdf(tmp_path / "bomb.cdf", np.zeros(50_000_000, dtype=np.float32), compressed=True)
    assert bomb.stat().st_size < 1 * MB  # 200 MB of zeros, compressed
    before = _rss_mb()
    preview = _preview(bomb)
    assert preview.kind == "too_large"
    assert "memory" in (preview.message or "")
    assert _rss_mb() - before < 50  # the expansion happened in the child, not here


@pytest.mark.req("API-18")
def test_a_parquet_page_that_expands_past_the_limit_is_too_large(tmp_path: Path) -> None:
    bomb = tmp_path / "bomb.parquet"
    table = pa.table({"s": pa.array([b"\0" * (150 * MB)], type=pa.large_binary())})
    pq.write_table(table, bomb, compression="zstd", data_page_size=2**31 - 1, use_dictionary=False)
    del table
    assert bomb.stat().st_size < 1 * MB
    preview = _preview(bomb)
    assert preview.kind == "too_large"


@pytest.mark.req("API-18")
def test_ordinary_cdf_and_parquet_previews_still_work_in_the_child(tmp_path: Path) -> None:
    cdf = _cdf(tmp_path / "ok.cdf", np.arange(5, dtype=np.float32), compressed=True)
    preview = _preview(cdf)
    assert preview.kind == "table"
    assert [row[0] for row in preview.tables[0].rows] == [0.0, 1.0, 2.0, 3.0, 4.0]
    parquet = tmp_path / "ok.parquet"
    pq.write_table(pa.table({"a": [1, 2], "b": ["x", "y"]}), parquet)
    preview = _preview(parquet)
    assert preview.kind == "table"
    assert preview.tables[0].rows == [[1, "x"], [2, "y"]]


@pytest.mark.req("API-18")
def test_a_reader_error_in_the_child_is_an_error_preview_without_paths(tmp_path: Path) -> None:
    bad = tmp_path / "bad.parquet"
    bad.write_bytes(b"not parquet at all")
    preview = _preview(bad)
    assert preview.kind == "error"
    assert (preview.message or "").startswith("ArrowInvalid")
    assert str(tmp_path) not in (preview.message or "")


@pytest.mark.req("API-18")
def test_a_preview_that_takes_too_long_is_stopped(tmp_path: Path) -> None:
    cdf = _cdf(tmp_path / "ok.cdf", np.arange(5, dtype=np.float32), compressed=False)
    preview = _preview(cdf, timeout=0.000_001)
    assert preview.kind == "too_large"
    assert "longer than" in (preview.message or "")


@pytest.mark.req("API-18")
def test_deeply_nested_json_is_clipped_not_expanded() -> None:
    depth = 900  # each leaf gets ~1,800 characters of indentation when pretty-printed
    data = b'{"a":' + b"[" * depth + b"1," * 50_000 + b"1" + b"]" * depth + b"}"
    content = preview_json(io.BytesIO(data), len(data))
    assert content.kind == "json"
    assert content.text is not None and len(content.text) <= JSON_TEXT_CHARS
    assert content.text_truncated
    assert content.text.endswith("…")


@pytest.mark.req("API-18")
def test_small_json_is_pretty_printed_in_full() -> None:
    data = json.dumps({"a": [1, {"b": "c"}]}).encode()
    content = preview_json(io.BytesIO(data), len(data))
    assert content.text == json.dumps({"a": [1, {"b": "c"}]}, indent=2)
    assert not content.text_truncated


@pytest.mark.req("API-18")
def test_a_remote_parquet_bomb_is_copied_in_part_and_stopped(tmp_path: Path) -> None:
    bomb = tmp_path / "bomb.parquet"
    table = pa.table({"s": pa.array([b"\0" * (150 * MB)], type=pa.large_binary())})
    pq.write_table(table, bomb, compression="zstd", data_page_size=2**31 - 1, use_dictionary=False)
    del table
    preview = build_preview(
        file_id=1,
        name="bomb.parquet",
        opener=lambda: bomb.open("rb"),
        size=bomb.stat().st_size,
        max_bytes=10**9,
        local_path=None,  # a storage location without local paths: a partial local copy
        memory=60 * MB,
        timeout=30,
    )
    assert preview.kind == "too_large"


@pytest.mark.req("API-18")
def test_a_preview_waits_a_bounded_time_for_a_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from heliopuddle.preview import is_transient, sandbox

    monkeypatch.setattr(sandbox, "_slots", threading.BoundedSemaphore(1))
    sandbox._slots.acquire()  # every slot busy
    try:
        content = sandbox.run_sandboxed("parquet", str(tmp_path / "x"), memory=MB, timeout=0.05)
    finally:
        sandbox._slots.release()
    assert content.message == sandbox.BUSY
    assert is_transient(content.kind, content.message)
    assert is_transient(
        "too_large", "This file is too large to preview: reading it took longer than 1 s."
    )
    assert not is_transient("too_large", "This file is too large to preview: memory.")


@pytest.mark.req("API-18")
def test_a_remote_parquet_footer_is_bounded_before_it_is_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from heliopuddle.preview import parquet

    wide = tmp_path / "wide.parquet"
    pq.write_table(pa.table({f"c{i}": [i] for i in range(200)}), wide)
    monkeypatch.setattr(parquet, "MAX_FOOTER", 1000)
    parsed: list[int] = []
    monkeypatch.setattr(parquet, "_needed_ranges", lambda *a: parsed.append(1) or [])
    preview = build_preview(
        file_id=1,
        name="wide.parquet",
        opener=lambda: wide.open("rb"),
        size=wide.stat().st_size,
        max_bytes=10**9,
        local_path=None,
    )
    assert preview.kind == "too_large"
    assert parsed == []
