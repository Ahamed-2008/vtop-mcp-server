"""Local operator handoff over a private session directory (including bind mounts)."""
from __future__ import annotations

import hashlib
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def revision(path: Path, origin: str) -> str:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = b""
    return hashlib.sha256(origin.encode() + b"\0" + data).hexdigest()


def request_path(path):
    return path.with_name(path.name + ".prompt")


@contextmanager
def watcher_lock(path: Path):
    import fcntl

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".watch"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def watching(path):
    if os.name != "posix" or not path.with_name(path.name + ".watch").exists():
        return False
    try:
        with watcher_lock(path):
            return False
    except BlockingIOError:
        return True


@contextmanager
def prompt_request(path, origin, seconds):
    marker = request_path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        stream.write(f"{revision(path, origin)} {time.time() + seconds}")
    try:
        os.replace(stream.name, marker)
        yield marker
    finally:
        Path(stream.name).unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
