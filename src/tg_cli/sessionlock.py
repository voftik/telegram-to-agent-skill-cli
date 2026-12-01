"""Cross-process ownership of the single Telethon session.

Only one process may drive the Telegram session at a time: Telethon keeps
a write transaction open on the session SQLite file, so a second process
fails with "database is locked". Instead of failing at random, every
session user takes an advisory lock first:

- interactive commands (sync, files --download, send, status…) *wait* for
  the lock, and while waiting they post a yield request;
- background workers (autosync, bootstrap) never wait — a busy session
  means "skip this tick" — and they check `yield_requested()` between
  chats, finishing early so an interactive command gets the session within
  seconds instead of after a whole pass.

The lock is an OS-level flock on <data_dir>/session.lock: released by the
kernel when the holder dies, so a crashed worker can never wedge it.
On platforms without fcntl (Windows) the lock degrades to a no-op.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import get_data_dir

try:  # POSIX only
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

DEFAULT_WAIT_SECONDS = 120.0
# A yield request is "live" while its waiter keeps touching it.
_YIELD_TTL_SECONDS = 15.0
_POLL_SECONDS = 0.5


class SessionBusyError(RuntimeError):
    """The Telegram session is held by another tg process."""


def lock_path() -> Path:
    return get_data_dir() / "session.lock"


def yield_path() -> Path:
    return get_data_dir() / "session.yield"


def default_wait() -> float:
    """Seconds an interactive command waits for the session (TG_SESSION_WAIT)."""
    raw = os.environ.get("TG_SESSION_WAIT")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_WAIT_SECONDS


def _try_flock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _request_yield() -> None:
    try:
        path = yield_path()
        path.touch(exist_ok=True)
        os.utime(path, None)
    except OSError:
        pass


def _clear_yield() -> None:
    try:
        yield_path().unlink(missing_ok=True)
    except OSError:
        pass


def yield_requested() -> bool:
    """True while some interactive command is waiting for the session."""
    try:
        age = time.time() - yield_path().stat().st_mtime
    except OSError:
        return False
    return age < _YIELD_TTL_SECONDS


@contextmanager
def session_lock(
    wait: float | None = None,
    *,
    on_wait: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Hold the session lock for the duration of the block.

    wait=None → default_wait(); wait=0 → fail immediately when busy.
    Raises SessionBusyError when the lock is not acquired in time.
    on_wait fires once, when the first attempt finds the session busy.
    """
    if fcntl is None:  # pragma: no cover - Windows
        yield
        return
    if wait is None:
        wait = default_wait()

    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        acquired = _try_flock(fd)
        if not acquired and wait > 0:
            if on_wait:
                on_wait()
            deadline = time.monotonic() + wait
            while not acquired and time.monotonic() < deadline:
                _request_yield()
                time.sleep(_POLL_SECONDS)
                acquired = _try_flock(fd)
            if acquired:
                _clear_yield()
        if not acquired:
            raise SessionBusyError(
                "Telegram session is busy (another tg process holds it: a sync,"
                " download or `tg listen`). Retry in a minute."
            )
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        except OSError:
            pass
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def session_busy() -> bool:
    """Non-blocking probe: is another process holding the session?"""
    if fcntl is None:  # pragma: no cover - Windows
        return False
    path = lock_path()
    if not path.exists():
        return False
    fd = os.open(path, os.O_RDWR)
    try:
        if _try_flock(fd):
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        return True
    finally:
        os.close(fd)
