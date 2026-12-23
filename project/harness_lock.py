"""Cooperative cross-process locks for exact vendor sessions (stdlib only)."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import time
import uuid


class LockUnavailable(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def lock_directory():
    """Return the shared lock directory; an override must match across callers."""
    return (
        Path(os.environ.get("HARNESS_STATE_DIR", str(Path.home() / ".local/state/harness/locks")))
        .expanduser()
        .absolute()
    )


@contextmanager
def session_lock(vendor, session_id, namespace):
    """Exclude cooperating callers until exit; never unlink a lock's inode."""
    identity = [str(vendor), str(uuid.UUID(str(session_id))), str(Path(namespace).resolve())]
    with _identity_lock(identity):
        yield


@contextmanager
def namespace_lock(kind, namespace, *extra, wait_until=None, shared=False):
    """Serialize namespace writes against other writers and shared readers."""
    identity = [str(kind), str(Path(namespace).resolve()), *(str(item) for item in extra)]
    with _identity_lock(identity, wait_until=wait_until, shared=shared):
        yield


@contextmanager
def provider_update_lock(vendor):
    """Host/provider updates share a key across native namespaces.

    Like session locks, all cooperating callers must use the same HARNESS_STATE_DIR.
    This does not lock native clients or vendor automatic updaters.
    """
    with _identity_lock(["provider-update", str(vendor)]):
        yield


@contextmanager
def _identity_lock(identity, *, wait_until=None, shared=False):
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    root = lock_directory()
    directory_fd = fd = None
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        info = os.fstat(directory_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise LockUnavailable("unsafe-lock-directory")
        filename = key + ".lock"
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        # Concurrent openat(O_CREAT | O_NOFOLLOW) can return ENOENT on macOS.
        # Publish the inode exclusively, then open the winner on contention.
        try:
            fd = os.open(filename, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
        except FileExistsError:
            fd = os.open(filename, flags, dir_fd=directory_fd)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise LockUnavailable("unsafe-lock-directory")
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if wait_until is None:
                    raise LockUnavailable("session-busy") from None
                remaining = wait_until - time.monotonic()
                if remaining <= 0:
                    raise LockUnavailable("deadline-exceeded") from None
                time.sleep(min(0.05, remaining))
    except OSError as exc:
        if fd is not None:
            os.close(fd)
            fd = None
        if directory_fd is not None:
            os.close(directory_fd)
            directory_fd = None
        raise LockUnavailable("unsafe-lock-directory") from exc
    except BaseException:
        if fd is not None:
            os.close(fd)
        if directory_fd is not None:
            os.close(directory_fd)
        raise
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        if directory_fd is not None:
            os.close(directory_fd)
