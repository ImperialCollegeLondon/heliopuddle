"""Storage locations whose roots are the same place in one store (STO-23).

``file:///data`` and ``file:///data/upload_mirror`` with ``paths.project_subfolder:
upload_mirror`` both map ``upload_mirror/x.csv`` to one physical object. A
transfer between them must be refused even when the two fsspec instances
differ (other options), and such a config is refused when it loads.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from heliopuddle.config import ProjectConfig
from heliopuddle.server.models import transfers
from heliopuddle.server.services.transfer_io import _refuse_same_object
from heliopuddle.storage import StorageLocation
from heliopuddle.storage.identity import root_key, same_object

pytestmark = pytest.mark.req("STO-23")


def _plan(path: str) -> transfers.TransferSnapshot:
    return cast(transfers.TransferSnapshot, SimpleNamespace(source=SimpleNamespace(path=path)))


def test_nested_roots_are_one_object_even_with_other_options(tmp_path: Path) -> None:
    primary = StorageLocation(f"file://{tmp_path}", {"auto_mkdir": True})
    mirror = StorageLocation(f"file://{tmp_path}/upload_mirror", project_subfolder="upload_mirror")
    assert primary.fs != mirror.fs  # fsspec instance equality alone misses it
    with pytest.raises(ValueError, match="same storage object"):
        _refuse_same_object(_plan("upload_mirror/x.csv"), primary, mirror)
    with pytest.raises(ValueError, match="same storage object"):
        _refuse_same_object(_plan("upload_mirror/x.csv"), mirror, primary)


def test_distinct_objects_are_not_refused(tmp_path: Path) -> None:
    primary = StorageLocation(f"file://{tmp_path}/a")
    other = StorageLocation(f"file://{tmp_path}/b", {"auto_mkdir": True})
    _refuse_same_object(_plan("x.csv"), primary, other)
    memory = StorageLocation(f"memory://{tmp_path}/a")
    _refuse_same_object(_plan("x.csv"), primary, memory)  # another store, same path


def test_same_object_compares_class_endpoint_and_path(tmp_path: Path) -> None:
    a = StorageLocation(f"file://{tmp_path}")
    b = StorageLocation(f"file://{tmp_path}/sub/..", {"auto_mkdir": True})
    assert same_object(a.fs, a.full_path("x"), b.fs, b.full_path("x"))
    assert not same_object(a.fs, a.full_path("x"), b.fs, b.full_path("y"))


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        (("file:///data", {}), ("/data", {"auto_mkdir": True}), True),
        (("s3://bucket/a", {"key": "k1"}), ("s3://bucket/a", {"key": "k2"}), True),
        (("s3://bucket/a", {}), ("s3://bucket/a", {"endpoint_url": "http://other"}), False),
        (
            ("s3://bucket/a", {"client_kwargs": {"endpoint_url": "http://x"}}),
            ("s3://bucket/a", {"endpoint_url": "http://x"}),
            True,
        ),
        (("sftp://host1/data", {}), ("sftp://host2/data", {}), False),
        (("sftp://user1@host1/data", {}), ("sftp://host1/data", {}), True),
        (("rclone://remote/a", {"config_file": "/c1"}), ("rclone://remote/a", {}), False),
        (("memory://data", {}), ("file:///data", {}), False),
    ],
)
def test_root_key_names_the_store_and_the_path(
    first: tuple[str, dict[str, Any]], second: tuple[str, dict[str, Any]], same: bool
) -> None:
    key_a, key_b = root_key(*first), root_key(*second)
    assert key_a is not None and key_b is not None
    assert (key_a == key_b) is same


def test_root_key_of_an_unknown_protocol_is_none() -> None:
    assert root_key("nosuchprotocol://x/y", {}) is None


def _project(*locations: dict[str, Any]) -> ProjectConfig:
    return ProjectConfig.model_validate({"project": "demo", "storage_locations": list(locations)})


@pytest.mark.parametrize(
    "second",
    [
        {"url": "file:///data/upload_mirror", "paths": {"project_subfolder": "upload_mirror"}},
        {"url": "file:///data/upload_mirror"},
        {"url": "file:///data", "paths": {"project_subfolder": "other"}},
        {"url": "/data/./sub/", "storage_options": {"auto_mkdir": True}},
        {"url": "file:///", "paths": {"project_subfolder": "data"}},
    ],
)
def test_overlapping_roots_are_refused_at_load(second: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match=r"'primary' and 'mirror'.*overlap"):
        _project({"name": "primary", "url": "file:///data"}, {"name": "mirror", **second})


@pytest.mark.parametrize(
    "second",
    [
        {"url": "file:///data2", "paths": {"project_subfolder": "upload_mirror"}},
        {"url": "file:///other/data"},
        {"url": "memory:///data"},
        {"url": "sftp://host/data", "paths": {"project_subfolder": "upload_mirror"}},
        {"block": "remote-fs"},  # resolved later: left to the transfer check
        {"url": "{{ prefect.blocks.secret.root }}/data"},
    ],
)
def test_separate_roots_load(second: dict[str, Any]) -> None:
    _project({"name": "primary", "url": "file:///data"}, {"name": "mirror", **second})


def test_object_store_prefixes_in_one_bucket_overlap_only_when_nested() -> None:
    _project({"name": "a", "url": "s3://bucket/a"}, {"name": "b", "url": "s3://bucket/ab"})
    with pytest.raises(ValidationError, match="overlap"):
        _project({"name": "a", "url": "s3://bucket"}, {"name": "b", "url": "s3://bucket/a"})
