"""Resolve a storage location's credentials from Prefect blocks (STO-18, STO-19).

A storage location may name a Prefect ``RemoteFileSystem`` block (``block:``)
and may hold ``{{ prefect.blocks.secret.<name> }}`` placeholders in its
``url`` and ``storage_options``. They are resolved here, lazily, whenever a
storage location is opened for use, through a :class:`BlockResolver` that the
server registers (:func:`set_block_resolver`); this module never imports
Prefect. Block lookups are cached per block for :data:`CACHE_TTL` seconds, so
a block created or changed after startup is picked up without a restart.

A block that is missing (or a Prefect that cannot be reached) makes the
storage location **incomplete**: :func:`resolve` and :func:`open_location`
raise :class:`StorageLocationIncomplete`, and :func:`location_problems`
returns the problems. Other modules can add problems for a resolved storage
location with :func:`register_problem_check`.

Resolved secret values are registered with
:func:`heliopuddle.storage.redact.register_secret`, so they are hidden in
error messages and logs. See docs/design/storage.md ("Credentials").
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol, TypeVar
from urllib.parse import urlsplit, urlunsplit

import fsspec

from heliopuddle.config.placeholders import PLACEHOLDER, is_whole_placeholder, substitute
from heliopuddle.storage.backends import FIRST_LOCATION_SERVER_ONLY, server_only
from heliopuddle.storage.location import StorageLocation
from heliopuddle.storage.redact import is_secret_key, redact_text, register_secret

if TYPE_CHECKING:
    from heliopuddle.config import StorageLocationConfig

__all__ = [
    "CACHE_TTL",
    "BlockResolver",
    "StorageLocationIncomplete",
    "clear_cache",
    "location_problems",
    "open_location",
    "register_problem_check",
    "resolve",
    "root_identity",
    "set_block_resolver",
    "set_clock",
]

#: Seconds a block lookup (found, missing or failed) is cached.
CACHE_TTL = 60.0

ProblemCheck = Callable[[str, dict[str, Any]], list[str]]
_S = TypeVar("_S", bound=StorageLocation)


class StorageLocationIncomplete(Exception):
    """A storage location cannot be used until its blocks exist (STO-18).

    Attributes:
        problems: one message per problem, naming the project file, field and block.
    """

    def __init__(self, problems: list[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class BlockResolver(Protocol):
    """Looks up Prefect blocks. Both methods raise ``LookupError`` for a missing
    block and any other exception when Prefect cannot be reached."""

    def secret(self, name: str) -> Any:
        """The value of the Secret block ``name`` (a string or JSON value)."""
        ...

    def remote_file_system(self, name: str) -> tuple[str, dict[str, Any]]:
        """The ``basepath`` and ``settings`` of the RemoteFileSystem block ``name``."""
        ...


#: A cached lookup: (expires_at, value, the exception raised or None).
_Entry = tuple[float, Any, BaseException | None]


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.resolver: BlockResolver | None = None
        self.clock: Callable[[], float] = time.monotonic
        # (kind, name) -> (expires_at, value or the exception raised)
        self.cache: dict[tuple[str, str], _Entry] = {}
        # One lock per (kind, name): only one thread looks a block up at a time.
        self.key_locks: dict[tuple[str, str], threading.Lock] = {}
        self.checks: list[ProblemCheck] = []


_state = _State()


def set_block_resolver(resolver: BlockResolver | None) -> None:
    """Install the process's block resolver (None removes it) and clear the cache."""
    with _state.lock:
        _state.resolver = resolver
        _state.cache.clear()


def get_block_resolver() -> BlockResolver | None:
    """The installed block resolver, or None."""
    return _state.resolver


def set_clock(clock: Callable[[], float] | None) -> None:
    """Use ``clock`` (seconds, monotonic) for cache expiry; None restores the real clock."""
    with _state.lock:
        _state.clock = clock or time.monotonic


def clear_cache() -> None:
    """Forget every cached block lookup."""
    with _state.lock:
        _state.cache.clear()


def register_problem_check(check: ProblemCheck) -> None:
    """Add a check run on every resolved ``(url, storage_options)``.

    A check returns problems (empty when the storage location is usable); a
    non-empty result makes the storage location incomplete. Registering the
    same function twice has no effect.
    """
    with _state.lock:
        if check not in _state.checks:
            _state.checks.append(check)


def unregister_problem_check(check: ProblemCheck) -> None:
    """Remove a check added with :func:`register_problem_check` (no error if absent)."""
    with _state.lock:
        if check in _state.checks:
            _state.checks.remove(check)


class _MissingBlock(Exception):
    def __init__(self, problem: str) -> None:
        super().__init__(problem)
        self.problem = problem


def _fresh(key: tuple[str, str]) -> _Entry | None:
    """The cached lookup for ``key`` while it has not expired."""
    with _state.lock:
        cached = _state.cache.get(key)
        now = _state.clock()
    return cached if cached is not None and cached[0] > now else None


def _fetch(kind: str, name: str, what: str, where: str) -> _Entry:
    """Look a block up (one thread per block at a time) and cache the outcome."""
    key = (kind, name)
    with _state.lock:
        key_lock = _state.key_locks.setdefault(key, threading.Lock())
    with key_lock:
        cached = _fresh(key)  # another thread may have just looked it up
        if cached is not None:
            return cached
        resolver = _state.resolver
        if resolver is None:
            raise _MissingBlock(
                f"{where}: cannot load Prefect {what} block {name!r}: Prefect is not "
                "connected in this process"
            )
        value, error = None, None
        try:
            value = resolver.secret(name) if kind == "secret" else resolver.remote_file_system(name)
        except Exception as e:  # LookupError: missing; anything else: unreachable
            error = e
        with _state.lock:
            # Expiry counts from the end of the lookup, which may have taken long.
            entry = (_state.clock() + CACHE_TTL, value, error)
            _state.cache[key] = entry
        return entry


def _lookup(kind: str, name: str, what: str, where: str) -> Any:
    """A cached block lookup; raises :class:`_MissingBlock` with a problem message."""
    entry = _fresh((kind, name)) or _fetch(kind, name, what, where)
    _, value, error = entry
    if isinstance(error, LookupError):
        raise _MissingBlock(f"{where}: Prefect {what} block {name!r} not found")
    if error is not None:
        detail = redact_text(f"{type(error).__name__}: {error}")
        raise _MissingBlock(f"{where}: cannot load Prefect {what} block {name!r}: {detail}")
    return copy.deepcopy(value)  # a caller may change it; the cached value must not change


def _register_secrets(value: Any) -> None:
    """Register every string in a secret value for redaction."""
    if isinstance(value, str):
        register_secret(value)
    elif isinstance(value, dict):
        for item in value.values():
            _register_secrets(item)
    elif isinstance(value, list):
        for item in value:
            _register_secrets(item)


def _register_block_secrets(basepath: Any, settings: Any) -> None:
    """Register a RemoteFileSystem block's credentials: its URL's password and
    every value under a setting whose key looks secret (``password``, ``*_key``, ...)."""
    try:
        password = urlsplit(basepath).password if isinstance(basepath, str) else None
    except ValueError:
        password = None
    if password:
        register_secret(password)
    if isinstance(settings, dict):
        for key, value in settings.items():
            if is_secret_key(str(key)):
                _register_secrets(value)
            else:
                _register_block_secrets(None, value)
    elif isinstance(settings, list):
        for item in settings:
            _register_block_secrets(None, item)


def _secret(name: str, where: str) -> Any:
    value = _lookup("secret", name, "Secret", where)
    if isinstance(value, int | float) and not isinstance(value, bool):
        # A Secret that is a number (a PIN, say) is substituted as its text.
        # Not numbers or booleans inside a JSON value: those are settings, and
        # hiding text such as "false" or "30" everywhere would mangle messages.
        register_secret(_as_text(value))
    _register_secrets(value)
    return value


def _whole_value(secret: Any) -> Any:
    """A whole-value placeholder takes the secret's JSON object or array when it holds one."""
    if isinstance(secret, str):
        try:
            parsed = json.loads(secret)
        except ValueError:
            return secret
        # Only objects and arrays: a password such as "12345" stays a string.
        if not isinstance(parsed, dict | list):
            return secret
        _register_secrets(parsed)  # each credential inside is redacted on its own
        return parsed
    return secret


def _as_text(secret: Any) -> str:
    return secret if isinstance(secret, str) else json.dumps(secret)


def _expand_text(value: str, where: str, problems: list[str]) -> Any:
    """Expand one string; every missing block is reported and the string is kept."""
    missing: list[str] = []

    def secret(name: str) -> Any:
        try:
            return _secret(name, where)
        except _MissingBlock as e:
            if e.problem not in missing:
                missing.append(e.problem)
            return ""

    if is_whole_placeholder(value):
        match = PLACEHOLDER.search(value)
        assert match is not None
        expanded = _whole_value(secret(match.group(1)))
    else:
        expanded = substitute(value, lambda name: _as_text(secret(name)))
    problems.extend(missing)
    return value if missing else expanded


def _expand(value: Any, where: str, problems: list[str]) -> Any:
    """Expand the placeholders in a nested value, collecting problems.

    Each string is expanded once: a secret's value is never expanded again.
    """
    if isinstance(value, dict):
        return {k: _expand(v, f"{where}.{k}", problems) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v, f"{where}.{i}", problems) for i, v in enumerate(value)]
    if not isinstance(value, str) or ("{{" not in value and "}}" not in value):
        return value
    return _expand_text(value, where, problems)


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """``over`` merged over ``base``; nested mappings are merged key by key."""
    merged = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _options(cfg: StorageLocationConfig, problems: list[str]) -> dict[str, Any]:
    """The inline ``storage_options`` as a mapping, placeholders expanded."""
    where = f"{cfg.origin}.storage_options"
    options = cfg.storage_options
    expanded = _expand(options, where, problems)
    if isinstance(expanded, dict):
        return expanded
    if expanded is not options:  # resolved, but not to a mapping
        problems.append(f"{where}: the Prefect Secret block must hold a JSON object")
    return {}


def _block(name: str, where: str, problems: list[str]) -> tuple[Any, dict[str, Any]]:
    """A RemoteFileSystem block's ``basepath`` and ``settings``, placeholders expanded."""
    try:
        basepath, settings = _lookup("fs", name, "RemoteFileSystem", where)
    except _MissingBlock as e:
        problems.append(e.problem)
        return "", {}
    _register_block_secrets(basepath, settings)  # Prefect keeps settings as plain text
    url = _expand(basepath, f"{where}.basepath", problems)
    return url, _expand(dict(settings or {}), f"{where}.settings", problems)


def resolve(cfg: StorageLocationConfig) -> tuple[str, dict[str, Any]]:
    """Resolve a storage location's URL and storage options from its blocks.

    The RemoteFileSystem block (``block:``) gives the URL and base options;
    the inline ``storage_options`` are merged over them. Every Secret
    placeholder in each source is expanded once (a secret's own value is
    never expanded). Block lookups are cached for :data:`CACHE_TTL`.

    Args:
        cfg: the storage location config.

    Returns:
        ``(url, storage_options)`` ready for :class:`StorageLocation`.

    Raises:
        StorageLocationIncomplete: a block is missing or cannot be loaded.
    """
    problems: list[str] = []
    if cfg.block is not None:
        url, base = _block(cfg.block, f"{cfg.origin}.block", problems)
    else:
        url, base = _expand(cfg.url or "", f"{cfg.origin}.url", problems), {}
    options = _merge(base, _options(cfg, problems))
    if not problems and cfg.uses_blocks:
        field = f"{cfg.origin}.block" if cfg.block is not None else f"{cfg.origin}.url"
        problems.extend(_url_problems(url, field))
    if not problems and not (isinstance(url, str) and url):
        problems.append(f"{cfg.origin}.url: resolves to an empty URL")
    if not problems and cfg.is_first and server_only(url):
        # The literal URL is checked when the config loads; a block can only
        # be checked once it resolves (STO-05).
        problems.append(f"{cfg.origin}: {FIRST_LOCATION_SERVER_ONLY}")
    if problems:
        raise StorageLocationIncomplete(problems)
    return url, options


_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}(?=:)")


def _parse(url: str) -> tuple[str, str, str]:
    """``(scheme, host[:port], path)`` of ``url``; raises ValueError if it cannot be parsed."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return parts.scheme, host, parts.path


def _url_problems(url: Any, field: str) -> list[str]:
    """Why a URL resolved from blocks cannot be used: it cannot be parsed (a
    credential broke it) or no installed fsspec filesystem has its protocol."""
    if not isinstance(url, str):
        return [f"{field}: resolves to a {type(url).__name__}, not a URL"]
    try:
        _parse(url)
    except ValueError:
        # Never quote the URL or the error: either may hold the credential.
        return [
            f"{field}: the resolved URL cannot be parsed, probably because a credential "
            "in it holds a reserved character such as '/', '?', '#', '@' or '['; put the "
            "credential in storage_options instead, or percent-encode it in the Secret"
        ]
    chained_or_plain = "::" in url or "://" not in url
    protocol = None if chained_or_plain else _SCHEME.match(url)
    if protocol is not None:
        try:
            fsspec.get_filesystem_class(protocol.group(0).lower())
        except (ValueError, ImportError) as e:
            detail = redact_text(f"{type(e).__name__}: {e}")
            name = protocol.group(0)
            return [f"{field}: unknown or unavailable storage protocol {name!r}: {detail}"]
    return []


def _check(url: str, options: dict[str, Any]) -> list[str]:
    with _state.lock:
        checks = list(_state.checks)
    problems: list[str] = []
    for check in checks:
        try:
            problems.extend(check(url, options))
        except Exception as e:
            problems.append(redact_text(f"{type(e).__name__}: {e}"))
    return problems


def location_problems(cfg: StorageLocationConfig) -> list[str]:
    """Why a storage location is incomplete; empty when it is usable. Never raises."""
    try:
        url, options = resolve(cfg)
    except StorageLocationIncomplete as e:
        return e.problems
    except Exception as e:  # defensive: a listing must never fail on one storage location
        return [redact_text(f"{cfg.origin}: {type(e).__name__}: {e}")]
    return _check(url, options)


def open_location(cfg: StorageLocationConfig, cls: type[_S] = StorageLocation) -> _S:
    """Open a configured storage location with its credentials resolved.

    Args:
        cfg: the storage location config.
        cls: the :class:`StorageLocation` class to build (a subclass for tests
            or counting stores).

    Raises:
        StorageLocationIncomplete: a block is missing or cannot be loaded, or
            a registered check reports a problem.
    """
    url, options = resolve(cfg)
    problems = _check(url, options)
    if problems:
        raise StorageLocationIncomplete(problems)
    return cls(url, options, cfg.create_root, cfg.project_subfolder)


def root_identity(url: str) -> str:
    """A storage location root without credentials: scheme, host, port and path.

    User info (and any password), query and fragment are dropped, so the value
    is safe to store and compare (STO-19). Never raises: a URL that cannot be
    parsed (a credential with a reserved character broke it) gives
    ``unparseable:<scheme>``, since any other part might hold the credential.
    :func:`resolve` reports such a URL as a problem, so it is not normally
    recorded.

    Args:
        url: a resolved storage URL.
    """
    try:
        scheme, host, path = _parse(url)
    except ValueError:
        scheme = _SCHEME.match(url)
        return "unparseable:" + (scheme.group(0) if scheme else "")
    return urlunsplit((scheme, host, path.rstrip("/"), "", ""))
