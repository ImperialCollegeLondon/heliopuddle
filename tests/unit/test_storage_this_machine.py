"""SSH and SFTP storage never reach this machine's own files (STO-25)."""

from __future__ import annotations

import contextlib
import ipaddress
import socket
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from heliopuddle.server.services import protected_roots, rclone_hooks
from heliopuddle.server.start import StartupError, prepare_database
from heliopuddle.settings import Settings
from heliopuddle.storage.credentials import unregister_problem_check
from heliopuddle.storage.hosts import is_this_machine
from heliopuddle.storage.rclone import RcloneConfigError
from heliopuddle.storage.rclone import fs as rclone_fs
from heliopuddle.storage.rclone.config import parse_sections, refused_remotes

pytestmark = pytest.mark.req("STO-25")

THIS_MACHINE = [
    "localhost",
    "LOCALHOST.",
    "files.localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "127.0.0.1",
    "127.8.9.10",
    "127.1",  # inet_aton forms that ssh accepts too
    "2130706433",
    "0x7f000001",
    "0.0.0.0",
    "0",
    "::1",
    "[::1]",
    "::",
    "::ffff:127.0.0.1",
    "0:0:0:0:0:0:0:1",
]
ELSEWHERE = ["10.1.2.3", "192.0.2.7", "2001:db8::1", "files.invalid", ""]


@pytest.mark.parametrize("host", THIS_MACHINE)
def test_loopback_names_and_addresses_are_this_machine(host: str) -> None:
    assert is_this_machine(host)


@pytest.mark.parametrize("host", ELSEWHERE)
def test_other_hosts_are_not(host: str) -> None:
    assert not is_this_machine(host)


def test_this_machines_own_name_is_this_machine() -> None:
    assert is_this_machine(socket.gethostname())


@pytest.mark.skipif(not Path("/proc/net/fib_trie").exists(), reason="Linux /proc only")
def test_every_interface_address_is_this_machine() -> None:
    from heliopuddle.storage import hosts

    addresses = hosts._interface_addresses()
    assert ipaddress.ip_address("127.0.0.1") in addresses
    assert all(is_this_machine(str(a)) for a in addresses)


@pytest.fixture(autouse=True)
def forget_check() -> Iterator[None]:
    yield
    if protected_roots._check is not None:
        unregister_problem_check(protected_roots._check)
        protected_roots._check = None


@pytest.mark.parametrize(
    ("url", "options"),
    [
        ("sftp://localhost/srv/data", {}),
        ("ssh://user@127.0.0.1:2222/srv/data", {}),
        ("sftp://[::1]/srv/data", {}),
        ("sftp://files.invalid/srv/data", {"host": "localhost"}),  # options win, as in fsspec
    ],
)
def test_an_sftp_storage_location_on_this_machine_is_refused(
    url: str, options: dict[str, Any]
) -> None:
    problems = protected_roots.this_machine_problems(url, options)
    assert problems and "this machine" in problems[0]


def test_sftp_elsewhere_and_other_backends_are_not_refused() -> None:
    check = protected_roots.this_machine_problems
    assert check("sftp://files.invalid/srv/data", {}) == []
    assert check("sftp://192.0.2.7/srv/data", {}) == []
    assert check("s3://localhost/bucket", {}) == []  # not SSH
    assert check("file:///data", {}) == []


def test_a_literal_sftp_root_on_this_machine_stops_startup(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "demo.yaml").write_text(
        "project: demo\nstorage_locations:\n"
        f"  - name: primary\n    url: file://{tmp_path / 'store'}\n"
        "  - name: loop\n    url: sftp://127.0.0.1/srv/data\n    create_root: false\n"
    )
    settings = Settings(config_dir=config_dir, data_dir=tmp_path / "state")
    with pytest.raises(StartupError, match="this machine"):
        prepare_database(settings)


CONF = """\
[far]
type = sftp
host = files.invalid
skip_links = true

[loop]
type = sftp
host = 127.0.0.1
skip_links = true

[viassh]
type = sftp
ssh = ssh -p 2222 user@files.invalid

[alias-loop]
type = alias
remote = loop:srv

[crypt-inline]
type = crypt
remote = :sftp,host=localhost:/srv

[union-loop]
type = union
upstreams = far:a loop:b:ro

[combine-loop]
type = combine
upstreams = one=far:a two=alias-loop:b

[ok-alias]
type = alias
remote = far:srv

[bucket]
type = s3
endpoint = http://localhost:9000
"""


def test_rclone_remotes_reaching_this_machine_are_refused() -> None:
    refused = refused_remotes(parse_sections(CONF))
    assert set(refused) == {
        "loop",
        "viassh",
        "alias-loop",
        "crypt-inline",
        "union-loop",
        "combine-loop",
    }
    assert "this machine" in refused["loop"]
    assert "ssh" in refused["viassh"]
    assert "'loop'" in refused["alias-loop"]


@pytest.fixture
def conf_file(tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "rclone.conf"
    path.write_text(CONF)
    rclone_hooks._cache.clear()  # pyright: ignore[reportPrivateUsage]
    yield path
    rclone_hooks._cache.clear()  # pyright: ignore[reportPrivateUsage]


def test_the_rclone_problem_check_names_a_refused_remote(
    conf_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rclone_hooks.rclone, "find_rclone", lambda: "rclone")
    options = {"config_file": str(conf_file)}
    assert rclone_hooks.rclone_problems("rclone://far/p", options) == []
    problems = rclone_hooks.rclone_problems("rclone://alias-loop/p", options)
    assert problems and "this machine" in problems[0]


def test_an_rclone_session_refuses_a_remote_reaching_this_machine(
    conf_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The session re-reads the config when it starts: a block changed after
    # the problem check is still refused.
    sections = parse_sections(conf_file.read_text())
    session = SimpleNamespace(remotes=frozenset(sections), refused=refused_remotes(sections))

    @contextlib.contextmanager
    def use(source: object) -> Iterator[object]:
        yield session

    monkeypatch.setattr(rclone_fs.manager, "use", use)
    fs = rclone_fs.RcloneFileSystem(config_file=str(conf_file))
    with fs._session("far:"):  # pyright: ignore[reportPrivateUsage]
        pass
    with (
        pytest.raises(RcloneConfigError, match="this machine"),
        fs._session("loop:"),  # pyright: ignore[reportPrivateUsage]
    ):
        pass


@pytest.mark.parametrize(
    "section",
    [
        "type = sftp\nskip_links = true\n",  # no host: rclone dials this machine
        "type = sftp\nHost = 192.0.2.7\nskip_links = true\n",  # rclone keys are lower case
        "type = sftp\nhost = \nskip_links = true\n",
        "type = ftp\nhost = 127.0.0.1\n",
        "type = ftp\n",
        "type = smb\nhost = localhost\n",
        "type = webdav\nurl = http://127.0.0.1:8080/dav\n",
        "type = http\nurl = http://[::1]:4200/\n",
        "type = hdfs\nnamenode = localhost:8020\n",
    ],
)
def test_rclone_file_services_on_this_machine_or_without_host_are_refused(section: str) -> None:
    assert "x" in refused_remotes(parse_sections("[x]\n" + section))


@pytest.mark.parametrize(
    "section",
    [
        "type = ftp\nhost = files.invalid\n",
        "type = webdav\nurl = https://dav.invalid/x\n",
        "type = s3\nendpoint = http://localhost:9000\n",  # object stores are not file services
    ],
)
def test_rclone_services_elsewhere_are_fine(section: str) -> None:
    assert refused_remotes(parse_sections("[x]\n" + section)) == {}


@pytest.mark.parametrize(
    ("url", "options"),
    [
        ("ftp://127.0.0.1/srv", {}),
        ("smb://localhost/share", {}),
        ("sftp:///srv/data", {}),  # no host
        ("ftp://files.invalid/srv", {"host": "::1"}),
    ],
)
def test_fsspec_file_services_on_this_machine_are_refused(
    url: str, options: dict[str, Any]
) -> None:
    assert protected_roots.this_machine_problems(url, options) != []
