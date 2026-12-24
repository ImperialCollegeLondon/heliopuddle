"""Shared helpers of the file analysis tests."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from cdflib import cdfepoch
from cdflib.cdfwrite import CDF as CDFWriter

from heliopuddle.analysis.readers import analyse_file
from heliopuddle.config.models import FileAnalysisConfig

CDF_DOUBLE, CDF_TT2000 = 45, 33
FILL = -1e31
T0 = datetime(2026, 1, 1)


def config(*columns: dict[str, Any] | str, **pattern: Any) -> FileAnalysisConfig:
    """Settings with one pattern that checks these columns."""
    top = {k: pattern.pop(k) for k in list(pattern) if k in FileAnalysisConfig.model_fields}
    checks = [{"column_name": c} if isinstance(c, str) else c for c in columns]
    entry = {"pattern": "**", "columns_to_check": checks, **pattern}
    return FileAnalysisConfig(**{"paths_to_match": ["**"], "file_patterns": [entry], **top})


def analyse(path: Path, cfg: FileAnalysisConfig | None = None) -> dict[str, Any]:
    """The found values of a local file, by column of the table."""
    return analyse_file(str(path), path.name, cfg or config()).values()


def seconds(*offsets: float) -> list[datetime]:
    """Times so many seconds after :data:`T0`."""
    return [T0 + timedelta(seconds=s) for s in offsets]


def write_csv(path: Path, times: list[datetime], **columns: list[Any]) -> Path:
    """A CSV file with a ``time`` column; None is an empty field."""
    rows = zip(times, *columns.values(), strict=True)
    lines = [",".join(["time", *columns])]
    lines += [",".join("" if v is None else str(v) for v in row) for row in rows]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


def write_cdf(
    path: Path,
    times: list[datetime] | None,
    variables: dict[str, np.ndarray] | None = None,
    attributes: dict[str, Any] | None = None,
) -> Path:
    """A CDF file with an ``epoch`` variable (unless ``times`` is None) and these variables."""
    writer = CDFWriter(str(path), cdf_spec={"Compressed": 0})
    writer.write_globalattrs(attributes or {})

    def write(name: str, kind: int, data: np.ndarray, attrs: dict[str, Any]) -> None:
        spec = {
            "Variable": name,
            "Data_Type": kind,
            "Num_Elements": 1,
            "Rec_Vary": True,
            "Dim_Sizes": list(data.shape[1:]),
            "Compress": 0,
        }
        writer.write_var(spec, attrs, data)

    if times is not None:
        parts = [
            [t.year, t.month, t.day, t.hour, t.minute, t.second, t.microsecond // 1000, 0, 0]
            for t in times
        ]
        write("epoch", CDF_TT2000, np.asarray(cdfepoch.compute_tt2000(parts)), {})
    for name, data in (variables or {}).items():
        write(name, CDF_DOUBLE, data, {"FILLVAL": np.array([FILL])})
    writer.close()
    return path
