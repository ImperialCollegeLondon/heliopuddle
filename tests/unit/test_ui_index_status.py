"""What the storage pages say about indexing, and keeping it up to date (UI-17)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from heliopuddle.server.schemas import IndexCounts, IndexProblem, IndexResult, IndexStatus
from tests.unit import _ui_helpers as _fixtures
from tests.unit._ui_helpers import Factory, m3_storage_locations, sl_read, ui_client

_no_prefect_env = _fixtures._no_prefect_env

pytestmark = pytest.mark.req("UI-17")

URL = "/projects/demo/storage/primary/index-status"


def _now() -> datetime:
    return datetime.now(UTC)


def _status(**values: Any) -> IndexStatus:
    started = _now() - timedelta(minutes=20)
    base: dict[str, Any] = {
        "state": "running",
        "phase": "files",
        "position": "science/2026/a<b.cdf",
        "started_at": started,
        "run_started_at": started,
        "updated_at": _now(),
        "runs": 2,
        "counts": IndexCounts(listed=12345, added=67),
        "percent": 42,
    }
    return IndexStatus(**(base | values))


def _fragment(status: IndexStatus, query: str = "") -> str:
    factory = Factory(storage_locations=[sl_read("primary", index=status)])
    return ui_client(factory).get(URL + query).text


def test_a_running_index_shows_its_progress() -> None:
    html = _fragment(_status(flow_run_url="http://prefect/runs/flow-run/1"))
    assert "indexing 42%" in html
    assert "Checking files (indexing everything)." in html
    assert 'role="progressbar"' in html and 'aria-valuenow="42"' in html
    assert "12,345</b> files checked" in html and "67</b> added" in html
    assert "science/2026/a&lt;b.cdf" in html  # escaped
    assert "run 2" in html
    assert 'href="http://prefect/runs/flow-run/1"' in html
    assert f'data-live="{URL}"' in html and 'data-refresh="5"' in html


def test_without_an_earlier_index_there_is_no_percentage() -> None:
    html = _fragment(_status(percent=None))
    assert ">indexing</span>" in html and "progressbar" not in html


@pytest.mark.parametrize(
    ("status", "label", "sentence"),
    [
        (IndexStatus(), "never indexed", "has not been indexed yet"),
        (_status(state="waiting"), "indexing 42%", "the next one starts now and continues there"),
        (
            _status(state="stalled", updated_at=_now() - timedelta(hours=3)),
            "index stopped",
            "stopped 3 h ago without finishing",
        ),
        (_status(state="failed", error="OSError: gone"), "index failed", "OSError: gone"),
        (
            _status(state="retrying", error="OSError: gone"),
            "index retrying",
            "It is tried again within 5 minutes, from where it stopped.",
        ),
        (_status(scope="recent"), "indexing 42%", "indexing the recent folders"),
        (_status(phase="removals", percent=99), "indexing 99%", "Looking for files that are gone"),
    ],
)
def test_every_state_is_explained(status: IndexStatus, label: str, sentence: str) -> None:
    html = _fragment(status)
    assert f">{label}</span>" in html
    assert sentence in html


def test_a_finished_index_shows_its_result_and_what_comes_next() -> None:
    html = ui_client(Factory(storage_locations=m3_storage_locations())).get(URL).text
    assert ">indexed</span>" in html
    assert "in 14 min and 2 runs." in html
    assert "1,234</b> files checked" in html and "12</b> added" in html
    assert "0 3 * * *" in html and "2026-04-06 03:00" in html
    assert "unless paused in Prefect" in html
    assert "science/{date:%Y}" in html
    assert 'data-refresh="30"' in html


def test_problem_files_are_listed_with_their_reason() -> None:
    result = IndexResult(
        started_at=_now(),
        finished_at=_now(),
        counts=IndexCounts(listed=500, failed=120),
        problems=[
            IndexProblem(path="a/locked.cdf", error="PermissionError: access denied"),
            IndexProblem(path="a/other.cdf"),  # the reason is withheld from this user
        ],
    )
    html = _fragment(IndexStatus(state="finished", last=result))
    assert "indexed with problems" in html
    assert "120 problems: tried again by the next index" in html
    assert "a/locked.cdf" in html and "PermissionError: access denied" in html
    assert "a/other.cdf" in html
    assert "The first 2 are shown" in html


def test_the_page_and_the_list_include_the_fragment() -> None:
    factory = Factory(storage_locations=[sl_read("primary", index=_status())])
    client = ui_client(factory)
    page = client.get("/projects/demo/storage/primary").text
    assert f'data-live="{URL}"' in page and "Checking files" in page
    listing = client.get("/projects/demo/storage").text
    assert f'data-live="{URL}?compact=1"' in listing
    assert "indexing 42%" in listing and "12,345 files checked" in listing
    compact = _fragment(_status(), "?compact=1")
    assert "indexing 42%" in compact and "Now at" not in compact


def test_unknown_and_inactive_storage_locations() -> None:
    client = ui_client(Factory(storage_locations=[sl_read("old", active=False)]))
    assert client.get("/projects/demo/storage/nope/index-status").status_code == 404
    assert "data-live" not in client.get("/projects/demo/storage/old").text


def test_the_script_refreshes_live_fragments() -> None:
    script = ui_client(Factory()).get("/static/hp.js").text
    assert "[data-live]" in script and "data-refresh" in script
