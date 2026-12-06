"""Shared helpers for local NAS administration."""

import fcntl
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


def command(*args, check=True, timeout=5, **kwargs):
    return subprocess.run(
        args, capture_output=True, check=check, timeout=timeout,
        env=dict(os.environ, LC_ALL="C", TZ="UTC", SYSTEMD_COLORS="0"), **kwargs,
    )


def output(*args, check=True, timeout=5):
    return command(*args, check=check, timeout=timeout, text=True).stdout.strip()


def atomic_write(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
            os.replace(temp, path)
            descriptor = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            temp.unlink(missing_ok=True)


class Conflict(Exception):
    pass


@contextmanager
def locked(*, wait=False):
    with open("/run/pelican-storage-access.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Conflict("Eine Speicher- oder Freigabeaktion läuft bereits.") from None
        yield


def load(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(path, json.dumps(value, indent=2, sort_keys=True) + "\n")
