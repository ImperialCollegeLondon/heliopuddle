"""File analysis with a real Prefect: it starts by itself, and one run follows another (ANA-08)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from heliopuddle.server.services.analysis_names import ANALYSIS_DEPLOYMENT

from .conftest import Deployment
from .test_index_server import PROJECT, running_server

FILES = {
    "data/good.csv": b"time,v\n2026-01-01T00:00:00,1\n2026-01-01T00:00:30,2\n",
    "data/gap.csv": b"time,v\n2026-01-01T00:00:00,1\n2026-01-01T06:00:00,\n",
    "data/broken.parquet": b"not a parquet file",
    "data/notes.txt": b"not analysed",
}
CONFIG = """\
file_analysis:
  paths_to_match: ["data/**"]
  file_patterns:
    - {pattern: "**", columns_to_check: [{column_name: v}]}
"""


def _analysis(server: Deployment) -> dict[str, Any]:
    url = f"{server.api_url}/projects/{PROJECT}/analysis"
    return httpx.get(url, params={"all_time": True}, timeout=30).json()


@pytest.mark.req("ANA-07", "ANA-08")
@pytest.mark.slow
def test_files_are_analysed_after_the_first_index(tmp_path: Path) -> None:
    # The time is up after every file, so it takes a run per file.
    limit = {"HELIOPUDDLE_ANALYSIS_MAX_RUN_TIME": "0.001s"}
    with running_server(tmp_path, FILES, CONFIG, **limit) as server:
        deadline = time.monotonic() + 180
        while (found := _analysis(server))["status"]["state"] != "finished":
            state = found["status"]["state"]
            assert state in ("never", "running", "waiting") and time.monotonic() < deadline, (
                f"{found['status']}\n{server.process.log()[-5000:]}"
            )
            time.sleep(0.5)
        last, totals = found["status"]["last"], found["totals"]
        assert last["runs"] >= 3
        assert last["counts"] == {"analysed": 2, "with_issues": 1, "failed": 1, "skipped": 0}
        assert (totals["gaps"], totals["missing_data"], totals["failed"]) == (1, 1, 1)
        assert found["undated"]["failed"] == 1  # not readable, and no date in its name
        with httpx.Client(base_url=server.prefect_url, timeout=30) as prefect:
            deployment = prefect.get(f"/deployments/name/{ANALYSIS_DEPLOYMENT}").json()
        assert deployment["global_concurrency_limit"]["limit"] == 1
        assert deployment["concurrency_options"]["collision_strategy"] == "ENQUEUE"
