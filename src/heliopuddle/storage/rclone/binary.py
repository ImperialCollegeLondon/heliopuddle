"""Find the rclone binary, or download the pinned release (DEP-21).

Order: the configured ``binary`` (``HELIOPUDDLE_RCLONE_BINARY``), then
``rclone`` on ``PATH``, then a previously downloaded copy, then (unless
``auto_download`` is off) a download of :data:`RCLONE_VERSION` from
``downloads.rclone.org`` into ``<download dir>/rclone-v<version>/``. The
archive's SHA256 is checked against values pinned here (from the release's
PGP-signed ``SHA256SUMS``), so no gpg is needed.

A configured or ``PATH`` binary must report (``rclone version``) at least
:data:`MIN_RCLONE_VERSION`: a configured one that is older is unavailable, an
older one on ``PATH`` is skipped. A failed download is not retried for
:data:`DOWNLOAD_RETRY_AFTER` seconds, so a host without network does not wait
for it on every call.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import platform
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

from heliopuddle.storage.rclone.errors import RcloneUnavailable

__all__ = [
    "DEFAULT_BASE_URL",
    "DOWNLOAD_RETRY_AFTER",
    "MIN_RCLONE_VERSION",
    "RCLONE_SHA256",
    "RCLONE_VERSION",
    "BinarySettings",
    "configure_binary",
    "download_rclone",
    "find_rclone",
    "platform_key",
    "rclone_version",
]

logger = logging.getLogger(__name__)

RCLONE_VERSION = "1.76.0"
DEFAULT_BASE_URL = "https://downloads.rclone.org"

#: The oldest rclone hp uses: rcd on a Unix socket (``--rc-addr unix://``)
#: needs 1.61, and ``operations/stat`` rejects the ``crc32c`` hash type that
#: verification asks for (verify.HASH_PREFERENCE) before 1.76.
MIN_RCLONE_VERSION = (1, 76, 0)

DOWNLOAD_RETRY_AFTER = 600.0
"""Seconds a failed download is remembered (and not retried)."""

_VERSION_RE = re.compile(r"\bv(\d+)\.(\d+)\.(\d+)")

#: SHA256 of ``rclone-v<version>-<os>-<arch>.zip`` from the release's SHA256SUMS.
RCLONE_SHA256: Mapping[str, str] = {
    "linux-amd64": "b00f00b3266c3764413afe599d3ec316f6f43b3e0ea8a0bc1d186d2133e46df7",
    "linux-arm64": "ee169016675e23a69d77240565133ff7dbc9b33d16fa8f7053d4af39f1eaeb78",
    "osx-amd64": "4f5835733d52b818340f97b1fc0348a70461534d123363a183ca2b660219595a",
    "osx-arm64": "e72dc90b70f4947a7b72b61bde4a4fbba5777b2874fb448951ffdde67ebd0ab7",
    "windows-amd64": "8b4fd2737ade4e70c057ef4a49deb7cffe94b0fb9d7587c189d149823f21a1dc",
    "windows-arm64": "c406c8a69a5a408e50624aa990fbb0a6266b3a4e83782a94de3cb96f50f86f10",
}

_SYSTEMS = {"linux": "linux", "darwin": "osx", "windows": "windows"}
_MACHINES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def _default_download_dir() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "heliopuddle" / "bin"


@dataclass(frozen=True)
class BinarySettings:
    """Where rclone comes from.

    Attributes:
        binary: an explicit rclone executable, used before anything else.
        download_dir: where the pinned release is downloaded (``<data dir>/bin``
            on a server); defaults to ``~/.cache/heliopuddle/bin``.
        auto_download: download the pinned release when no rclone is found.
        base_url: the download site (tests point it at a local server).
    """

    binary: str | None = None
    download_dir: Path | None = None
    auto_download: bool = True
    base_url: str = DEFAULT_BASE_URL


_lock = threading.Lock()
_settings = BinarySettings()
_found: str | None = None
_download_failure: tuple[float, str] | None = None
_versions: dict[tuple[str, int, int], tuple[int, int, int] | None] = {}


def configure_binary(**changes: object) -> BinarySettings:
    """Change :class:`BinarySettings` fields (``binary``, ``download_dir``, ...); returns them."""
    global _settings, _found, _download_failure
    with _lock:
        _settings = replace(_settings, **changes)  # type: ignore[arg-type]
        _found = None
        _download_failure = None
        return _settings


def rclone_version(executable: str) -> tuple[int, int, int] | None:
    """The version ``executable version`` reports, or None if it reports none.

    Cached per path, modification time and size, so a replaced binary is asked again.
    """
    try:
        st = os.stat(executable)
    except OSError:
        return None
    key = (os.path.realpath(executable), st.st_mtime_ns, st.st_size)
    if key not in _versions:
        try:
            out = subprocess.run(
                [executable, "version"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=30,
                check=False,
            ).stdout.decode(errors="replace")
        except (OSError, subprocess.SubprocessError):
            out = ""
        match = _VERSION_RE.search(out)
        _versions[key] = (
            (int(match[1]), int(match[2]), int(match[3])) if match is not None else None
        )
    return _versions[key]


def _too_old(executable: str) -> str | None:
    """Why ``executable`` cannot be used (too old or no version), or None if it can."""
    version = rclone_version(executable)
    need = ".".join(map(str, MIN_RCLONE_VERSION))
    if version is None:
        return f"rclone {executable!r} reports no version (hp needs rclone {need} or newer)"
    if version < MIN_RCLONE_VERSION:
        have = ".".join(map(str, version))
        return f"rclone {executable!r} is version {have}; hp needs rclone {need} or newer"
    return None


def platform_key(system: str | None = None, machine: str | None = None) -> str:
    """The release's ``<os>-<arch>`` name for this machine, e.g. ``linux-amd64``.

    Raises:
        RcloneUnavailable: no pinned release exists for this OS and architecture.
    """
    sys_name = (system or platform.system()).lower()
    arch = (machine or platform.machine()).lower()
    key = f"{_SYSTEMS.get(sys_name, sys_name)}-{_MACHINES.get(arch, arch)}"
    if key not in RCLONE_SHA256:
        raise RcloneUnavailable(f"no pinned rclone release for {key}: install rclone on PATH")
    return key


def _executable_name(key: str) -> str:
    return "rclone.exe" if key.startswith("windows") else "rclone"


def find_rclone() -> str:
    """Return the path of the rclone executable to use, downloading it if allowed.

    Raises:
        RcloneUnavailable: the configured binary does not exist, or no rclone
            was found and downloading is off or failed.
    """
    global _found
    with _lock:
        if _found is None:
            _found = _locate(_settings)
        return _found


def _locate(settings: BinarySettings) -> str:
    if settings.binary:
        if not (os.path.isfile(settings.binary) and os.access(settings.binary, os.X_OK)):
            raise RcloneUnavailable(f"rclone binary {settings.binary!r} is not an executable")
        if (problem := _too_old(settings.binary)) is not None:
            raise RcloneUnavailable(problem)
        return settings.binary
    skipped = ""
    on_path = shutil.which("rclone")
    if on_path:
        problem = _too_old(on_path)
        if problem is None:
            return on_path
        logger.warning("Not using the rclone on PATH: %s", problem)
        skipped = f" ({problem})"
    directory = settings.download_dir or _default_download_dir()
    key = platform_key()
    installed = directory / f"rclone-v{RCLONE_VERSION}" / _executable_name(key)
    if installed.is_file():
        return str(installed)
    if not settings.auto_download:
        raise RcloneUnavailable(
            "rclone was not found: set HELIOPUDDLE_RCLONE_BINARY, put rclone "
            f"{'.'.join(map(str, MIN_RCLONE_VERSION))} or newer on PATH, or allow "
            f"HELIOPUDDLE_RCLONE_AUTO_DOWNLOAD{skipped}"
        )
    return str(_download_once(directory, settings.base_url, key))


def _download_once(directory: Path, base_url: str, key: str) -> Path:
    """:func:`download_rclone`, unless one failed within :data:`DOWNLOAD_RETRY_AFTER`."""
    global _download_failure
    if _download_failure is not None:
        failed_at, message = _download_failure
        if time.monotonic() - failed_at < DOWNLOAD_RETRY_AFTER:
            raise RcloneUnavailable(message)
    try:
        return download_rclone(directory, base_url=base_url, key=key)
    except RcloneUnavailable as e:
        retry = f"{DOWNLOAD_RETRY_AFTER / 60:g} minutes"
        _download_failure = (time.monotonic(), f"{e} (not retried for {retry})")
        raise


def _fetch(url: str, target: Path) -> str:
    """Download ``url`` into ``target``; return its SHA256."""
    digest = hashlib.sha256()
    context = ssl.create_default_context()  # the system CA store (and SSL_CERT_FILE)
    with (
        httpx.Client(verify=context, follow_redirects=True, timeout=60.0) as client,
        client.stream("GET", url) as response,
        target.open("wb") as out,
    ):
        response.raise_for_status()
        for chunk in response.iter_bytes(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()


def download_rclone(
    directory: Path,
    *,
    base_url: str = DEFAULT_BASE_URL,
    key: str | None = None,
    sha256: Mapping[str, str] = RCLONE_SHA256,
) -> Path:
    """Download and install the pinned rclone into ``directory/rclone-v<version>/``.

    The archive is checked against ``sha256`` before anything is extracted; the
    executable is installed by an atomic rename, so a concurrent or interrupted
    download never leaves a partial binary.

    Args:
        directory: the download directory (created if missing).
        base_url: the download site.
        key: ``<os>-<arch>`` (default: this machine).
        sha256: pinned archive hashes by key.

    Returns:
        The installed executable.

    Raises:
        RcloneUnavailable: the download failed or the archive's hash is wrong.
    """
    key = key or platform_key()
    name = f"rclone-v{RCLONE_VERSION}-{key}"
    final_dir = directory / f"rclone-v{RCLONE_VERSION}"
    executable = _executable_name(key)
    url = f"{base_url.rstrip('/')}/v{RCLONE_VERSION}/{name}.zip"
    directory.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".rclone-download-", dir=directory))
    try:
        archive = work / "rclone.zip"
        try:
            actual = _fetch(url, archive)
        except (httpx.HTTPError, OSError) as e:
            raise RcloneUnavailable(f"downloading rclone from {url} failed: {e}") from None
        if actual != sha256.get(key):
            raise RcloneUnavailable(
                f"rclone download {url} has SHA256 {actual}, expected {sha256.get(key)}"
            )
        staged = work / "install"
        staged.mkdir()
        try:
            with zipfile.ZipFile(archive) as zf:
                data = zf.read(f"{name}/{executable}")
        except (KeyError, zipfile.BadZipFile) as e:
            raise RcloneUnavailable(f"rclone archive {url} is not as expected: {e}") from None
        (staged / executable).write_bytes(data)
        os.chmod(staged / executable, 0o755)
        try:
            os.replace(staged, final_dir)
        except OSError:
            if not (final_dir / executable).is_file():  # not a concurrent install
                raise
        return final_dir / executable
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(work)
