"""Cross-process lock so only one cleanup run touches Plex at a time.

Scheduled runs (separate processes started by cron) and webhook-triggered runs
(inside the long-running webhook server) take the same lock file.
"""
import os
import tempfile
import time
from pathlib import Path
from typing import Optional

try:  # POSIX (the Docker image)
    import fcntl
except ImportError:  # pragma: no cover - exercised on Windows only
    fcntl = None
    import msvcrt

DEFAULT_LOCK_FILE = os.path.join(tempfile.gettempdir(), 'dumpsterr.lock')
DEFAULT_TIMEOUT_SECONDS = 900


class RunLockTimeout(TimeoutError):
    """Another run held the lock for longer than the timeout."""


def get_lock_file() -> str:
    """Return the lock file path, overridable with the DUMPSTERR_LOCK_FILE environment variable."""
    return os.getenv('DUMPSTERR_LOCK_FILE') or DEFAULT_LOCK_FILE


class RunLock:
    """Exclusive, cross-process lock held for the duration of a cleanup run.

    Usage::

        with RunLock():
            ...  # validate and empty trash
    """

    def __init__(self, path: Optional[str] = None, timeout: float = DEFAULT_TIMEOUT_SECONDS,
                 poll_interval: float = 0.5):
        """Initialize the lock.

        Args:
            path: Lock file path. Defaults to ``get_lock_file()``.
            timeout: Seconds to wait for another run to finish before giving up.
            poll_interval: Seconds between acquisition attempts.
        """
        self.path = Path(path or get_lock_file())
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._file = None

    def _try_lock(self) -> bool:
        try:
            if fcntl:
                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows only
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def acquire(self) -> None:
        """Wait for and take the lock.

        Raises:
            RunLockTimeout: If another run held the lock for longer than ``timeout``.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self.path, 'a+')
        deadline = time.monotonic() + self.timeout
        while not self._try_lock():
            if time.monotonic() >= deadline:
                self._file.close()
                self._file = None
                raise RunLockTimeout(f'Another cleanup run held "{self.path}" for more than {self.timeout} seconds')
            time.sleep(self.poll_interval)

    def release(self) -> None:
        """Release the lock if held."""
        if self._file is None:
            return
        try:
            if fcntl:
                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows only
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self._file.close()
            self._file = None

    def __enter__(self) -> 'RunLock':
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
