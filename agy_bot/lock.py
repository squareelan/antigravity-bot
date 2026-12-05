"""Single-instance file lock using non-blocking fcntl.flock."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from types import TracebackType


class InstanceLockError(RuntimeError):
    """Raised when another antigravity-bot instance already holds the lock."""


class SingleInstanceLock:
    """Process-level exclusive non-blocking lock on a lockfile."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            existing_pid = self._read_pid_safe(fd)
            os.close(fd)
            pid_note = f" (PID {existing_pid})" if existing_pid else ""
            raise InstanceLockError(
                f"Another antigravity-bot instance is already running{pid_note}: {self.lock_path}"
            ) from exc
        except OSError:
            os.close(fd)
            raise

        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode())
        os.fsync(fd)
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @staticmethod
    def _read_pid_safe(fd: int) -> str:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, 32).decode("utf-8", errors="ignore").strip()
            return raw if raw.isdigit() else ""
        except OSError:
            return ""

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
