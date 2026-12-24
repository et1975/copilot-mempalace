"""Bounded, single-writer state in private POSIX directories."""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import stat
import time
from typing import Callable, Iterator
import uuid

from .payload import parse_json

try:
    import fcntl
except ImportError:
    fcntl = None

HAVE_FCNTL = fcntl is not None
MAX_STATE = 256 * 1024
LOCK_TIMEOUT = 0.3


class StateUnavailable(ValueError):
    """No safe, exclusive access to the requested state."""


def check_name(name: str) -> None:
    if (not isinstance(name, str) or not name.strip() or name in (".", "..")
            or any(c in name for c in ("/", "\\", "\0"))):
        raise StateUnavailable("invalid private artifact name")


def _check_path(path: Path, *, create: bool = False) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise StateUnavailable("path must be absolute without traversal")
    # Check each ancestor *before* creating anything underneath it.
    for current in (*reversed(path.parents), path):
        try:
            info = current.lstat()
        except FileNotFoundError:
            if not create:
                raise
            current.mkdir(mode=0o700, exist_ok=True)
            info = current.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise StateUnavailable("symlink path rejected")
        if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
            raise StateUnavailable("untrusted path ownership or permissions")


def private_dir(directory: Path) -> Path:
    _check_path(directory, create=True)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise StateUnavailable("state directory must be private")
    return directory


def private_fd(fd: int) -> None:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise StateUnavailable("state file must be private, regular and singly linked")


def _open_at(directory_fd: int | None, name: str, flags: int) -> int:
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise StateUnavailable("cannot open private file") from exc
    try:
        private_fd(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(fd: int, limit: int) -> bytes:
    with os.fdopen(fd, "rb") as stream:
        if limit < 0:
            raise StateUnavailable("negative byte limit")
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise StateUnavailable("private file exceeds budget")
    return value


def read_private(path: Path, limit: int = MAX_STATE) -> bytes:
    _check_path(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise StateUnavailable("expected regular file")
    return _read(_open_at(None, str(path), os.O_RDONLY), limit)


def read_at(directory_fd: int, name: str) -> bytes:
    check_name(name)
    return _read(_open_at(directory_fd, name, os.O_RDONLY), MAX_STATE)


def write_at(directory_fd: int, name: str, raw: bytes) -> None:
    """Replace a private file atomically, never a link or foreign destination."""
    if len(raw) > MAX_STATE:
        raise StateUnavailable("state exceeds budget")
    try:
        read_at(directory_fd, name)
    except FileNotFoundError:
        pass
    tmp = "." + uuid.uuid4().hex
    fd = _open_at(directory_fd, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


@contextmanager
def file_lock(directory_fd: int, name: str, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    check_name(name)
    if not HAVE_FCNTL or not math.isfinite(timeout):
        raise StateUnavailable("state locking unavailable")
    fd = _open_at(directory_fd, name, os.O_RDWR | os.O_CREAT)
    try:
        until = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise StateUnavailable("state lock busy")
                time.sleep(min(remaining, 0.01))
        yield
    finally:
        os.close(fd)


@contextmanager
def locked_bytes(directory: Path, name: str, timeout: float = LOCK_TIMEOUT
                 ) -> Iterator[tuple[bytes | None, Callable[[bytes], None]]]:
    """Hold a stable side lock through the read and any explicit atomic writes."""
    check_name(name)
    if not HAVE_FCNTL:
        raise StateUnavailable("state locking unavailable")
    fd = os.open(private_dir(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with file_lock(fd, f".{name}.lock", timeout):
            try:
                raw = read_at(fd, name)
            except FileNotFoundError:
                raw = None
            yield raw, lambda data: write_at(fd, name, data)
    finally:
        os.close(fd)


@contextmanager
def locked_state(dir: Path, name: str, timeout: float = LOCK_TIMEOUT) -> Iterator[dict]:
    """Load a JSON object under lock; commit only on successful exit."""
    with locked_bytes(dir, name, timeout) as (raw, write):
        value = {} if raw is None else parse_json(raw)
        yield value
        write(json.dumps(value, sort_keys=True, allow_nan=False).encode())
