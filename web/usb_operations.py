"""Coordinate interruptible USB operations with the forced eject service."""

import fcntl
import os
import signal
from contextlib import contextmanager
from pathlib import Path

from nas_common import Conflict, load

RUNTIME = Path("/run/pelican-usb")
STATE = RUNTIME / "eject.json"
OPERATIONS = RUNTIME / "operations"


class Ejecting(Conflict):
    """The USB eject service is holding the admission lock."""


class Interrupted(Exception):
    """A running USB operation was interrupted by the eject service."""


def interrupt(_signal, _frame):
    raise Interrupted("USB-Aktion durch die Powertaste abgebrochen.")


def eject_state():
    return load(STATE, {"phase": "idle", "disks": {}})


@contextmanager
def admission(mode):
    OPERATIONS.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (RUNTIME / "eject.lock").open("a") as gate:
        try:
            fcntl.flock(gate, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Ejecting("USB-Geräte werden gerade ausgeworfen.") from None
        yield


@contextmanager
def defer_interrupt():
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def ejecting():
    try:
        with admission(fcntl.LOCK_SH):
            return False
    except Ejecting:
        return True


@contextmanager
def operation():
    """Publish a PID under the admission lock, then let eject interrupt its operation."""
    signal.signal(signal.SIGUSR1, interrupt)
    path = OPERATIONS / str(os.getpid())
    marker = None
    try:
        # Keep SIGUSR1 pending until the cleanup block is installed and the gate is released.
        with defer_interrupt(), admission(fcntl.LOCK_SH):
            marker = path.open("a")
            fcntl.flock(marker, fcntl.LOCK_EX)
        yield
    finally:
        # A late signal from the eject service must not affect the worker’s next job.
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        if marker is not None:
            path.unlink(missing_ok=True)
            marker.close()


def active_operation(path):
    """Return a pidfd for a live operation, or remove a stale registration."""
    with path.open() as marker:
        try:
            pidfd = os.pidfd_open(int(path.name))
        except ProcessLookupError:
            path.unlink(missing_ok=True)
            return
        try:
            fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return pidfd
        os.close(pidfd)
        path.unlink(missing_ok=True)


def interrupt_operations():
    """Signal only processes still holding a USB operation registration."""
    for path in OPERATIONS.iterdir():
        try:
            pidfd = active_operation(path)
            if pidfd is not None:
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGUSR1)
                finally:
                    os.close(pidfd)
        except (FileNotFoundError, ProcessLookupError):
            pass
