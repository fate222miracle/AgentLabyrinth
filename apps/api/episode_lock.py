"""Single-host file locks for GridWorld execution and lab startup."""

import errno
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep
from typing import BinaryIO


def _try_lock(handle: BinaryIO) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            mode = fcntl.LOCK_EX if handle.writable() else fcntl.LOCK_SH
            fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


@contextmanager
def initialization_lock(path: Path, timeout: float = 15) -> Iterator[None]:
    """Serialize first-open WAL setup and migrations, never task execution."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        deadline = monotonic() + timeout
        while not _try_lock(handle):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Lab database initialization still in progress")
            sleep(min(0.05, remaining))
        yield


@contextmanager
def claim_episode(path: Path) -> Iterator[None]:
    # Keep the same inode across owners. Closing the handle releases the OS lock on exit.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if not _try_lock(handle):
            raise ValueError("Episode is already running")
        yield


def episode_is_active(path: Path) -> bool:
    """Probe only existing files. Old checkpoints may predate ownership tracking."""
    try:
        with path.open("rb") as handle:
            return not _try_lock(handle)
    except FileNotFoundError:
        return False
