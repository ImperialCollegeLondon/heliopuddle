"""Services over a storage location that holds one project folder (``project_subfolder``, STO-23).

``primary`` holds the whole project; ``mirror`` has its root at the
equivalent of ``upload_mirror``, and a rule copies ``upload_mirror/**`` there.
Only files below ``upload_mirror/`` line up across the two.
"""

from __future__ import annotations

import hashlib
import io
import os
import time
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from heliopuddle.config.models import RuleSpec
from heliopuddle.server import models
from heliopuddle.server.api import create_api
from heliopuddle.server.context import AppContext
from heliopuddle.server.database.orm import File, FileStorageLocation
from heliopuddle.server.schemas import FileState
from heliopuddle.server.services import rules as rule_service
from heliopuddle.server.services import transfer
from heliopuddle.server.services.index import index
from heliopuddle.server.services.stores import store_for
from heliopuddle.storage.path_settings import PathSettings
from tests.unit._rclone_helpers import (  # noqa: F401 - fixtures
    RemoteFactory,
    data_dir,
    fake_rclone,
    make_remote,
    short_tmp,
)

pytestmark = [pytest.mark.req("STO-23"), pytest.mark.usefixtures("inline_prefect")]

YAML = """\
project: demo
storage_locations:
  - name: primary
    url: file://{store}
    storage_options:
      auto_mkdir: true
  - name: mirror
    url: file://{mirror}
    paths:
      project_subfolder: upload_mirror
rules:
  - name: to-mirror
    action: copy
    source: primary
    destination: mirror
    match:
      paths: ["upload_mirror/**"]
"""


@pytest.fixture
def mirror(tmp_path: Path) -> Path:
    path = tmp_path / "mirror"
    path.mkdir()
    return path


@pytest.fixture
def config_dir(tmp_path: Path, store: Path, mirror: Path) -> Path:
    path = tmp_path / "config"
    path.mkdir()
    (path / "demo.yaml").write_text(YAML.format(store=store, mirror=mirror))
    return path


@pytest.fixture(autouse=True)
def _no_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transfer, "hp_concurrency", lambda *a, **k: nullcontext())
    monkeypatch.setattr(transfer, "ensure_concurrency_limit", lambda *_a: None)


def _add(ctx: AppContext, location: str, path: str, data: bytes) -> int:
    store_for(ctx, "demo", location).write(path, io.BytesIO(data))
    with ctx.write_session() as session:
        result = models.register_file(
            session,
            project="demo",
            storage_location=location,
            path=path,
            hash=hashlib.md5(data).hexdigest(),
            size=len(data),
        )
        models.set_copy_verified(
            session, result.copy_id, size=len(data), mtime=None, hash=hashlib.md5(data).hexdigest()
        )
    return result.file_id


def _copies(ctx: AppContext, location: str) -> dict[str, str]:
    with ctx.sessionmaker() as session:
        rows = session.execute(
            select(File.path, FileStorageLocation.state)
            .join(FileStorageLocation, FileStorageLocation.file_id == File.id)
            .join(FileStorageLocation.storage_location)
            .where(FileStorageLocation.storage_location.has(name=location))
        ).all()
    return {path: str(state) for path, state in rows}


def test_rule_copies_only_the_folder_and_maps_it_to_the_root(
    ctx: AppContext, store: Path, mirror: Path
) -> None:
    _add(ctx, "primary", "upload_mirror/a/x.csv", b"mirrored")
    _add(ctx, "primary", "upload_mirror/y.csv", b"also")
    _add(ctx, "primary", "elsewhere/z.csv", b"not mirrored")

    outcomes = rule_service.run_rule.fn("demo", "to-mirror", mode="full").outcomes
    assert outcomes == {"copied": 2}
    assert (mirror / "a" / "x.csv").read_bytes() == b"mirrored"
    assert (mirror / "y.csv").read_bytes() == b"also"
    assert not (mirror / "upload_mirror").exists()
    assert _copies(ctx, "mirror") == {
        "upload_mirror/a/x.csv": FileState.AVAILABLE,
        "upload_mirror/y.csv": FileState.AVAILABLE,
    }
    # A rerun finds the two copies in place and never touches the uncovered file.
    assert rule_service.run_rule.fn("demo", "to-mirror", mode="full").outcomes == {"unchanged": 2}


def test_a_one_off_rule_to_everything_only_moves_covered_files(ctx: AppContext) -> None:
    _add(ctx, "primary", "upload_mirror/x.csv", b"in")
    _add(ctx, "primary", "outside.csv", b"out")
    spec = RuleSpec.model_validate(
        {"action": "copy", "source": "primary", "destination": "mirror", "match": {"paths": ["**"]}}
    )
    assert rule_service.run_rule_once.fn("demo", spec).outcomes == {"copied": 1}
    assert set(_copies(ctx, "mirror")) == {"upload_mirror/x.csv"}


def test_a_rule_ignores_a_folder_that_differs_only_in_case(ctx: AppContext) -> None:
    # SQLite's LIKE ignores case: UPLOAD_MIRROR/ must still not be selected.
    _add(ctx, "primary", "UPLOAD_MIRROR/x.csv", b"other folder")
    _add(ctx, "primary", "upload_mirror/y.csv", b"in")
    spec = RuleSpec.model_validate(
        {"action": "copy", "source": "primary", "destination": "mirror", "match": {"paths": ["**"]}}
    )
    assert rule_service.run_rule_once.fn("demo", spec).outcomes == {"copied": 1}
    assert _copies(ctx, "mirror") == {"upload_mirror/y.csv": FileState.AVAILABLE}
    assert rule_service.run_rule_once.fn("demo", spec).outcomes == {"unchanged": 1}


def test_index_adopts_files_under_the_project_folder(ctx: AppContext, mirror: Path) -> None:
    (mirror / "sub").mkdir()
    found = mirror / "sub" / "found.csv"
    found.write_bytes(b"found")
    settled = time.time() - 2 * 3600  # the index adopts settled files only
    os.utime(found, (settled, settled))
    index.fn("demo", "mirror")
    assert _copies(ctx, "mirror") == {"upload_mirror/sub/found.csv": FileState.AVAILABLE}


def test_changing_the_prefix_moves_the_copies(ctx: AppContext, config_dir: Path) -> None:
    _add(ctx, "mirror", "upload_mirror/x.csv", b"data")
    yaml = (
        (config_dir / "demo.yaml")
        .read_text()
        .replace("project_subfolder: upload_mirror", "project_subfolder: other_mirror")
    )
    (config_dir / "demo.yaml").write_text(yaml)
    moved = AppContext.from_settings(ctx.settings)
    try:
        moved.sync_config()
        assert _copies(moved, "mirror") == {"upload_mirror/x.csv": FileState.PENDING}
        with moved.sessionmaker() as session:
            row = models.get_storage_location(session, "demo", "mirror")
            assert row is not None and row.project_subfolder == "other_mirror"
    finally:
        moved.dispose()


@pytest.fixture
def api(ctx: AppContext) -> Iterator[TestClient]:
    with TestClient(create_api(ctx)) as client:
        yield client


def test_upload_or_register_outside_the_prefix_is_422(api: TestClient) -> None:
    body = {"path": "elsewhere/x.csv", "hash": "0" * 32, "size": 1, "storage_location": "mirror"}
    for url in ("/projects/demo/uploads", "/projects/demo/files"):
        r = api.post(url, json=body)
        assert r.status_code == 422, r.text
        assert "upload_mirror" in r.text


def test_api_reports_the_prefix(api: TestClient) -> None:
    rows = {r["name"]: r for r in api.get("/projects/demo/storage-locations").json()}
    assert rows["mirror"]["paths"]["project_subfolder"] == "upload_mirror"
    assert rows["primary"]["paths"]["project_subfolder"] == ""


def test_an_inactive_location_reports_its_stored_prefix(
    ctx: AppContext, config_dir: Path, mirror: Path
) -> None:
    yaml = (config_dir / "demo.yaml").read_text()
    yaml = yaml.split("  - name: mirror")[0] + "rules: []\n"  # mirror removed from config
    (config_dir / "demo.yaml").write_text(yaml)
    moved = AppContext.from_settings(ctx.settings)
    try:
        moved.sync_config()
        with TestClient(create_api(moved)) as client:
            rows = {r["name"]: r for r in client.get("/projects/demo/storage-locations").json()}
            detail = client.get("/projects/demo/storage-locations/mirror").json()
    finally:
        moved.dispose()
    for row in (rows["mirror"], detail):
        assert row["active"] is False
        assert row["paths"]["project_subfolder"] == "upload_mirror"
        assert row["direct_access"] is False


def test_the_client_adds_and_reads_through_the_server(
    api: TestClient, mirror: Path, tmp_path: Path
) -> None:
    from heliopuddle.client import HelioPuddleClient

    local = tmp_path / "c.csv"
    local.write_bytes(b"client")
    with HelioPuddleClient("http://testserver", "demo", user="alice", http_client=api) as hp:
        hp.add_file(local, "upload_mirror/c.csv", storage_location="mirror")
        assert (mirror / "c.csv").read_bytes() == b"client"
        with hp.open("upload_mirror/c.csv") as stream:
            assert stream.read() == b"client"


class TestRcloneMirror:
    """The scenario end to end with an ``rclone://`` mirror (the stand-in rclone)."""

    @pytest.fixture
    def config_dir(
        self,
        tmp_path: Path,
        store: Path,
        make_remote: RemoteFactory,  # noqa: F811 - the fixture imported above
    ) -> Path:
        config = make_remote()
        path = tmp_path / "config"
        path.mkdir()
        (path / "demo.yaml").write_text(
            YAML.replace("url: file://{mirror}", "url: rclone://remote/root")
            .replace(
                "    paths:\n      project_subfolder: upload_mirror\n",
                f"    paths:\n      project_subfolder: upload_mirror\n    storage_options:\n"
                f"      config_file: {config}\n",
            )
            .format(store=store)
        )
        self.remote_root = data_dir(config) / "root"
        return path

    def test_rule_copies_the_folder_into_the_rclone_root(self, ctx: AppContext) -> None:
        _add(ctx, "primary", "upload_mirror/a/x.csv", b"to rclone")
        _add(ctx, "primary", "elsewhere/z.csv", b"stays")
        outcomes = rule_service.run_rule.fn("demo", "to-mirror", mode="full").outcomes
        assert outcomes == {"copied": 1}
        assert (self.remote_root / "a" / "x.csv").read_bytes() == b"to rclone"
        assert _copies(ctx, "mirror") == {"upload_mirror/a/x.csv": FileState.AVAILABLE}
        store = store_for(ctx, "demo", "mirror")
        assert [e.path for e in store.list_files()] == ["upload_mirror/a/x.csv"]
        assert store.md5("upload_mirror/a/x.csv") == hashlib.md5(b"to rclone").hexdigest()


def test_prefixed_locations_are_reached_through_the_server(api: TestClient) -> None:
    rows = {r["name"]: r for r in api.get("/projects/demo/storage-locations").json()}
    assert rows["mirror"]["direct_access"] is False  # older clients ignore project_subfolder
    assert rows["primary"]["direct_access"] is True


def _reconfigure(ctx: AppContext, config_dir: Path, new_prefix: str) -> AppContext:
    yaml = (config_dir / "demo.yaml").read_text()
    (config_dir / "demo.yaml").write_text(
        yaml.replace("project_subfolder: upload_mirror", f"project_subfolder: {new_prefix}")
    )
    moved = AppContext.from_settings(ctx.settings)
    moved.sync_config()
    return moved


def test_a_prefix_change_restarts_rules_into_the_location(
    ctx: AppContext, config_dir: Path
) -> None:
    from datetime import UTC, datetime

    from heliopuddle.server.database.orm import RuleState

    with ctx.write_session() as session:
        project = models.get_project(session, "demo")
        assert project is not None
        session.add(
            RuleState(
                project_id=project.id,
                rule_name="to-mirror",
                watermark_at=datetime(2026, 1, 1, tzinfo=UTC),
                watermark_id=7,
            )
        )
    moved = _reconfigure(ctx, config_dir, "upload")
    try:
        with moved.sessionmaker() as session:
            state = session.get(RuleState, (project.id, "to-mirror"))
            assert state is not None and state.watermark_at is None and state.watermark_id is None
    finally:
        moved.dispose()


def test_a_url_and_prefix_change_together_also_restarts_rules(
    ctx: AppContext, config_dir: Path, mirror: Path, tmp_path: Path
) -> None:
    from datetime import UTC, datetime

    from heliopuddle.server.database.orm import RuleState

    _add(ctx, "mirror", "upload_mirror/x.csv", b"data")
    with ctx.write_session() as session:
        project = models.get_project(session, "demo")
        assert project is not None
        session.add(
            RuleState(
                project_id=project.id,
                rule_name="to-mirror",
                watermark_at=datetime(2026, 1, 1, tzinfo=UTC),
                watermark_id=7,
            )
        )
    moved_root = tmp_path / "mirror2"
    moved_root.mkdir()
    yaml = (
        (config_dir / "demo.yaml")
        .read_text()
        .replace(f"file://{mirror}\n", f"file://{moved_root}\n")
    )
    (config_dir / "demo.yaml").write_text(yaml)
    moved = _reconfigure(ctx, config_dir, "upload")
    try:
        assert _copies(moved, "mirror") == {"upload_mirror/x.csv": FileState.PENDING}
        with moved.sessionmaker() as session:
            row = models.get_storage_location(session, "demo", "mirror")
            assert row is not None and row.url == f"file://{moved_root}"
            assert row.project_subfolder == "upload"
            state = session.get(RuleState, (project.id, "to-mirror"))
            assert state is not None and state.watermark_at is None and state.watermark_id is None
    finally:
        moved.dispose()


def test_copies_left_outside_a_new_prefix_are_removed_by_the_index(
    ctx: AppContext, config_dir: Path, mirror: Path
) -> None:
    _add(ctx, "mirror", "upload_mirror/keep.csv", b"keep")
    moved = _reconfigure(ctx, config_dir, "elsewhere")
    try:
        from heliopuddle.server.context import set_context

        set_context(moved)
        index.fn("demo", "mirror")  # must not fail on the uncovered copy
        state = _copies(moved, "mirror")["upload_mirror/keep.csv"]
        assert state not in (FileState.AVAILABLE, FileState.PENDING)
    finally:
        set_context(ctx)
        moved.dispose()


def test_a_running_index_stops_when_the_prefix_changed(ctx: AppContext) -> None:
    from heliopuddle.server.database.orm import utcnow
    from heliopuddle.server.models.index import IndexPass, RunMark, save_index_pass

    cfg = ctx.storage_location_config("demo", "mirror")
    assert cfg is not None
    with ctx.write_session() as session:
        row = models.get_storage_location(session, "demo", "mirror")
        assert row is not None
        mark = RunMark(utcnow(), None, cfg.identity, row.resolved_root)
        index_pass = IndexPass(scope="all", started_at=utcnow())
        save_index_pass(session, row.id, index_pass, mark)  # unchanged: fine
        row.project_subfolder = "other"
        session.flush()
        with pytest.raises(RuntimeError, match="changed while indexing"):
            save_index_pass(session, row.id, index_pass, mark)
        session.rollback()


def test_a_rule_without_a_prefix_keeps_its_spec_hash() -> None:
    from hashlib import sha256

    from heliopuddle.server.services.rule_checkpoint import rule_spec_hash
    from heliopuddle.server.services.rule_types import _Rule

    spec = RuleSpec.model_validate(
        {"action": "copy", "source": "primary", "destination": "mirror", "match": {"paths": ["**"]}}
    )
    plain = _Rule("demo", 1, 1, spec, "r")
    # The hash saved before project_subfolder existed: an upgrade keeps continuations.
    assert rule_spec_hash(plain) == sha256(spec.model_dump_json().encode()).hexdigest()
    prefixed = _Rule(
        "demo", 1, 1, spec, "r", destination_paths=PathSettings(project_subfolder="upload_mirror")
    )
    assert rule_spec_hash(prefixed) != rule_spec_hash(plain)
