"""Append-only JSONL files that survive a kill, and crash points for kill tests."""

from __future__ import annotations

import hashlib
import fcntl
import json
import os
import signal
import stat
import tempfile
from dataclasses import dataclass
from contextlib import contextmanager
from pathlib import Path


def canonical(obj: object) -> str:
    """One JSON form for an object, so that digests and signatures are stable."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(obj: object) -> str:
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


@contextmanager
def lock(path: Path, *, blocking: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append(path: Path, row: dict) -> None:
    """Append one row and fsync it. The row is on disk when this returns."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        # A kill during an earlier append can leave a torn last line without a newline.
        # Start a new line so that the torn fragment does not swallow this row.
        if f.seek(0, os.SEEK_END) > 0:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.write((canonical(row) + "\n").encode())
        f.flush()
        os.fsync(f.fileno())
    sync_dir(path.parent)


@dataclass
class Rows:
    rows: list[dict]
    bad_lines: list[int]  # line numbers that did not parse; the caller must report them


def read(path: Path) -> Rows:
    """Read every row. A line that does not parse is reported, never dropped in silence."""
    if not path.exists():
        return Rows([], [])
    rows: list[dict] = []
    bad: list[int] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        for number, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                bad.append(number)
                continue
            if isinstance(row, dict):
                rows.append(row)
            else:
                bad.append(number)
    return Rows(rows, bad)


def write_atomic(path: Path, text: str, *, original: os.stat_result | None = None) -> None:
    """Replace a file so readers see either the old or the new content."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            if original is not None:
                current = os.fstat(f.fileno())
                if (current.st_uid, current.st_gid) != (original.st_uid, original.st_gid):
                    os.fchown(f.fileno(), original.st_uid, original.st_gid)
                os.fchmod(f.fileno(), stat.S_IMODE(original.st_mode))
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    sync_dir(path.parent)


def crashpoint(name: str) -> None:
    """Kill this process with SIGKILL when STEWARD_CRASH_AT names this point.

    The kill tests use it to stop the process at an exact place, with no cleanup.
    """
    if os.environ.get("STEWARD_CRASH_AT") == name:
        os.kill(os.getpid(), signal.SIGKILL)
