"""rclone sessions: one rcd per config, shared in a process (STO-20).

Every rclone call runs inside a session for its config
(:meth:`SessionManager.use`). A session holds the config's lock
(``rclone:<block>`` or ``rclone:file:<hash>``; a Prefect global concurrency
limit on a server, a process-local lock otherwise) for its whole life, copies
the config into a private temp config, runs rcd on it, and at the end stops
rcd and saves what rclone changed back to the block or file, even after a
failure. The lock is entered and left in a dedicated session thread, since a
lock may have to be released by the thread that took it.

A process has at most one session per config at a time, shared by reference
count by every caller in the process, closed ``idle`` seconds after its last
use. Sessions of different configs are independent and run in parallel.

The session thread wakes every ``poll`` seconds and:

- saves rclone's changes to the temp config (a refreshed OAuth token) at once
  (:class:`~heliopuddle.storage.rclone.writeback.ConfigSync`), so a process
  killed later does not lose them;
- closes the session if rcd has died, so the next call starts a new one
  instead of failing until the process restarts;
- after ``max_hold`` seconds marks the session draining: no new caller joins
  it, the callers inside finish, it closes and releases the lock, and the next
  caller starts a new session and waits for the lock again, so steady traffic
  in one process cannot keep a config from every other node forever. A
  session closed that way leaves ``handover`` seconds before the next one of
  this process asks for the lock, giving a waiting node its turn.

Every wait of one call (for a draining or closing session, for the lock and
for rcd to be ready) shares one deadline; inside :func:`wait_limit` (an API
request) every call shares the request's deadline.
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import shutil
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

from heliopuddle.storage.rclone import binary
from heliopuddle.storage.rclone.config import (
    BlockStore,
    ConfigSource,
    load_config,
    parse_sections,
    refused_remotes,
)
from heliopuddle.storage.rclone.errors import RcloneBusyError, RcloneConfigError
from heliopuddle.storage.rclone.process import Rcd, start_rcd
from heliopuddle.storage.rclone.waits import (
    current_deadline,
    deadline_in,
    wait_limit,
    wait_per_call,
)
from heliopuddle.storage.rclone.waits import (
    remaining as _remaining,
)
from heliopuddle.storage.rclone.writeback import ConfigSync

__all__ = [
    "Lease",
    "LockFactory",
    "Session",
    "SessionManager",
    "manager",
    "set_session_hooks",
    "wait_limit",
    "wait_per_call",
]

logger = logging.getLogger(__name__)

#: ``lock_factory(lock_names, timeout)`` returns a context manager holding every
#: named lock; ``timeout`` None waits forever, otherwise a ``TimeoutError`` is raised.
LockFactory = Callable[[list[str], float | None], AbstractContextManager[Any]]

_UNSET: Any = object()
_LIVE = ("starting", "open")


def _busy(source: ConfigSource) -> RcloneBusyError:
    return RcloneBusyError(
        f"rclone {source.describe()} is busy (in use elsewhere); try again later"
    )


class LocalLocks:
    """The default lock factory: one process-local lock per name."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @contextmanager
    def __call__(self, names: list[str], timeout: float | None) -> Iterator[None]:
        deadline = None if timeout is None else time.monotonic() + timeout
        held: list[threading.Lock] = []
        try:
            for name in sorted(names):
                with self._guard:
                    lock = self._locks.setdefault(name, threading.Lock())
                remaining = -1.0 if deadline is None else max(0.0, deadline - time.monotonic())
                if not lock.acquire(timeout=remaining):
                    raise TimeoutError(f"rclone config lock {name!r} is busy")
                held.append(lock)
            yield
        finally:
            for lock in reversed(held):
                lock.release()


class Session:
    """One rcd over one config. Created by :class:`SessionManager`.

    Attributes:
        source: the config of this session.
        remotes: the remote names it defines (after start).
        directory: the private 0700 session directory (socket, config, log).
        rcd: the running rcd (after start).
        error: why the session failed to start, if it did.
        writeback_errors: failures saving rclone's changes back (logged too).
    """

    def __init__(self, source: ConfigSource, owner: SessionManager) -> None:
        self.source = source
        self.remotes: frozenset[str] = frozenset()
        self.refused: dict[str, str] = {}
        self.directory: Path | None = None
        self.rcd: Rcd | None = None
        self.error: BaseException | None = None
        self.writeback_errors: list[str] = []
        self.refs = 0
        self.holders: Counter[int] = Counter()
        self.state = "starting"  # -> open -> closing -> closed
        self.draining = False
        self.close_now = False
        self.held_too_long = False
        self.last_release = time.monotonic()
        self.opened_at = time.monotonic()
        self.ready = threading.Event()
        self.done = threading.Event()
        self._owner = owner
        self._sync: ConfigSync | None = None
        self._thread = threading.Thread(target=self._run, name="hp-rclone-session", daemon=True)

    def __repr__(self) -> str:
        return f"Session({self.source.describe()}, state={self.state})"

    @property
    def client(self) -> Any:
        """The rc client of the running rcd."""
        if self.rcd is None:
            raise RcloneConfigError("the rclone session is not running")
        return self.rcd.client

    def joinable_by(self, tid: int) -> bool:
        """Whether a caller in thread ``tid`` may use this session now (guarded by ``cond``).

        A draining session still takes the threads already inside it, so a
        nested use never waits for itself.
        """
        if self.state not in _LIVE or self.close_now:
            return False
        return not self.draining or self.holders[tid] > 0

    def rcd_exited(self) -> bool:
        """Whether rcd was started and has exited since."""
        return self.rcd is not None and self.rcd.process.poll() is not None

    def start(self, wait: float | None) -> None:
        """Start the session thread, which takes the lock (waiting at most ``wait``)."""
        self._wait = wait
        self._thread.start()

    def _run(self) -> None:
        owner = self._owner
        locked = False
        try:
            with owner.lock_factory([self.source.lock_name], self._wait):
                locked = True
                with owner.cond:
                    if self.refs == 0:  # every caller gave up waiting: do not start rcd
                        self.state = "closing"
                        return
                try:
                    self._start(owner.block_store)
                    with owner.cond:
                        self.state = "open"
                        self.opened_at = time.monotonic()
                    self.ready.set()
                    self._serve()
                finally:
                    self._shutdown()
        except BaseException as e:
            if not locked and isinstance(e, TimeoutError):
                e = _busy(self.source)
            self.error = e
        finally:
            with owner.cond:
                self.state = "closed"
                if self.held_too_long and owner.handover > 0:
                    owner.handover_until[self.source] = time.monotonic() + owner.handover
                if owner.session_of.get(self.source) is self:
                    del owner.session_of[self.source]
                owner.cond.notify_all()
            self.ready.set()
            self.done.set()

    def _start(self, store: BlockStore | None) -> None:
        executable = binary.find_rclone()
        text = load_config(self.source, store)
        sections = parse_sections(text, self.source.describe())
        self.remotes = frozenset(sections)
        self.refused = refused_remotes(sections)  # STO-25, from the config just read
        self.directory = Path(tempfile.mkdtemp(prefix="hp-rclone-", dir=self._owner.tmp_dir))
        os.chmod(self.directory, 0o700)
        config = self.directory / "rclone.conf"
        fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        self._sync = ConfigSync(self.source, store, config, sections, self.writeback_errors)
        self.rcd = start_rcd(executable, config, self.directory, self._owner.start_timeout)
        logger.debug("rclone session started: %r", self)

    def _serve(self) -> None:
        """Wait until the session should close, saving rclone's changes and watching rcd."""
        cond = self._owner.cond
        while True:
            with cond:
                if self._should_close():
                    self.state = "closing"
                    return
                cond.wait(self._next_check())
            if self.rcd_exited():
                self._rcd_died()
            if self._sync is not None:
                self._sync.poll()

    def _should_close(self) -> bool:
        """Whether to close now (guarded by ``cond``); starts draining after ``max_hold``."""
        owner = self._owner
        now = time.monotonic()
        if self.close_now:
            return True
        if not self.draining and now - self.opened_at >= owner.max_hold:
            self.draining = self.held_too_long = True
            logger.debug("rclone session %r held %.0fs: draining", self, owner.max_hold)
        if self.refs > 0:
            return False
        return self.draining or now - self.last_release >= owner.idle

    def _next_check(self) -> float:
        owner = self._owner
        wait = owner.poll
        if self.refs == 0 and not self.draining:
            wait = min(wait, self.last_release + owner.idle - time.monotonic())
        return max(0.001, wait)

    def _rcd_died(self) -> None:
        assert self.rcd is not None
        logger.warning(
            "rclone rcd of %s exited (code %s); the next call starts a new one",
            self.source.describe(),
            self.rcd.process.returncode,
        )
        with self._owner.cond:
            self.draining = self.close_now = True

    def _shutdown(self) -> None:
        try:
            if self.rcd is not None:
                try:
                    self.rcd.stop()
                except Exception as e:  # the config is saved all the same
                    logger.warning(
                        "stopping rclone rcd of %r failed: %s: %s", self, type(e).__name__, e
                    )
            if self._sync is not None:
                self._sync.save()
        finally:
            if self.directory is not None:
                shutil.rmtree(self.directory, ignore_errors=True)
            logger.debug("rclone session closed: %r", self)


class Lease:
    """One reference to a session; :meth:`release` it exactly once (idempotent)."""

    def __init__(self, session: Session, owner: SessionManager, thread_id: int) -> None:
        self.session = session
        self._owner = owner
        self._thread_id = thread_id
        self._released = False

    def release(self) -> None:
        """Drop the reference; the session closes ``idle`` seconds after its last one."""
        if self._released:
            return
        self._released = True
        self._owner.release(self.session, self._thread_id)


class SessionManager:
    """The process-wide owner of the rclone sessions (see the module docstring).

    Attributes:
        idle: seconds a session stays open after its last use.
        max_hold: seconds after which a session drains and gives up its lock.
        handover: seconds a session closed after ``max_hold`` leaves before
            this process asks for the lock again (0 on a single machine).
        poll: seconds between the session thread's checks of rcd and its config.
        tmp_dir: where session directories are made (default: the system temp
            dir; keep it short, the Unix socket path is limited to ~100 bytes).
        spool_dir: where write spools are made (default: ``tmp_dir``).
        start_timeout: seconds to wait for rcd to answer.
        lock_factory: the config lock (see :func:`set_session_hooks`).
        block_store: where ``config_block`` configs live, or None.
        session_of: the session of each config not closed yet (guarded by
            ``cond``; read :attr:`sessions` instead).
        handover_until: per config, when this process may ask for its lock again.
    """

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.session_of: dict[ConfigSource, Session] = {}
        self.handover_until: dict[ConfigSource, float] = {}
        self.idle = 2.0
        self.max_hold = 300.0
        self.handover = 0.0
        self.poll = 1.0
        self.tmp_dir: str | None = None
        self.spool_dir: str | None = None
        self.start_timeout = 30.0
        self.lock_factory: LockFactory = LocalLocks()
        self.block_store: BlockStore | None = None

    @property
    def sessions(self) -> tuple[Session, ...]:
        """The sessions of this process that have not closed yet."""
        with self.cond:
            return tuple(self.session_of.values())

    @contextmanager
    def use(self, source: ConfigSource, wait: float | None = _UNSET) -> Iterator[Session]:
        """Run the block inside the session of ``source``.

        Args:
            source: the config needed.
            wait: seconds to wait (None: forever); by default what remains of
                the :func:`wait_limit` in effect.

        Raises:
            RcloneBusyError: the lock was not free within ``wait``.
            RcloneUnavailable: no rclone binary, a missing config, or rcd failed.
            RcloneConfigError: an invalid config.
        """
        lease = self.acquire(source, wait)
        try:
            yield lease.session
        finally:
            lease.release()

    def acquire(self, source: ConfigSource, wait: float | None = _UNSET) -> Lease:
        """Like :meth:`use`, for a reference held across calls.

        One deadline bounds every wait: for a draining or closing session, the
        handover, the lock and rcd to be ready.
        """
        deadline = current_deadline() if wait is _UNSET else deadline_in(wait)
        tid = threading.get_ident()
        while True:
            with self.cond:
                session = self._join_or_create(source, tid, deadline)
            try:
                ready = session.ready.wait(_remaining(deadline))
                error = session.error
                if ready and error is None:
                    return Lease(session, self, tid)
            except BaseException:
                self.release(session, tid)
                raise
            # Out of time, or the session failed: drop only this caller's
            # reference; the session keeps starting for its other callers.
            self.release(session, tid)
            if not ready or error is None:
                raise _busy(source)
            # A session started by a caller with a shorter budget gave up on
            # its lock: try again within this caller's own budget.
            left = _remaining(deadline)
            if not isinstance(error, RcloneBusyError) or (left is not None and left <= 0):
                raise error

    def _join_or_create(self, source: ConfigSource, tid: int, deadline: float | None) -> Session:
        """Join or start the session of ``source``, waiting while one drains (under ``cond``)."""
        while True:
            remaining = _remaining(deadline)
            session = self.session_of.get(source)
            pause = 0.0
            if session is not None:
                if session.joinable_by(tid):
                    return self._ref(session, tid)
            else:
                pause = self.handover_until.get(source, 0.0) - time.monotonic()
                if pause <= 0 and (remaining is None or remaining > 0):
                    session = Session(source, self)
                    self.session_of[source] = session
                    session.start(remaining)
                    return self._ref(session, tid)
            if remaining is not None and remaining <= 0:
                raise _busy(source)
            self.cond.wait(_shortest(remaining, pause if pause > 0 else None))

    @staticmethod
    def _ref(session: Session, tid: int) -> Session:
        session.refs += 1
        session.holders[tid] += 1
        return session

    def release(self, session: Session, thread_id: int) -> None:
        """Drop one reference taken by ``thread_id`` (see :class:`Lease`)."""
        with self.cond:
            session.refs -= 1
            session.holders[thread_id] -= 1
            if session.holders[thread_id] <= 0:
                del session.holders[thread_id]
            session.last_release = time.monotonic()
            self.cond.notify_all()

    def discard_if_dead(self, session: Session) -> bool:
        """Close ``session`` at once if its rcd has exited; True if it had.

        A caller whose call could not reach rcd uses this to start a new
        session for its retry instead of waiting for the session thread.
        """
        if not session.rcd_exited():
            return False
        with self.cond:
            session.draining = session.close_now = True
            self.cond.notify_all()
        return True

    def close(self, timeout: float | None = None, *, force: bool = False) -> bool:
        """Close every session once unused (``force``: now) and wait for them.

        Returns:
            True if every session closed within ``timeout``.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.cond:
            sessions = list(self.session_of.values())
            for session in sessions:
                session.draining = True
                session.close_now = session.close_now or force
            self.cond.notify_all()
        return all([session.done.wait(_remaining(deadline)) for session in sessions])

    def shutdown(self) -> None:
        """Close every session now, saving changed configs (atexit), within a few seconds."""
        with contextlib.suppress(Exception):
            self.close(10.0, force=True)


def _shortest(*waits: float | None) -> float | None:
    known = [w for w in waits if w is not None]
    return min(known) if known else None


manager = SessionManager()
atexit.register(manager.shutdown)


def set_session_hooks(
    lock_factory: LockFactory | None = None, block_store: BlockStore | None = None
) -> None:
    """Register the config lock and the config block store (the server does this).

    Args:
        lock_factory: ``(lock_names, timeout) -> context manager`` holding every
            named lock (entered and left in one thread); None restores the
            process-local default.
        block_store: loads and saves ``config_block`` configs (``load(name)``
            raises ``LookupError`` if missing); None means none.
    """
    manager.lock_factory = lock_factory or LocalLocks()
    manager.block_store = block_store
