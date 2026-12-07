"""Cancel USB work, release storage and indicate when the disks can be removed."""

import fcntl
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import access
import storage_health
import transfer_jobs
import usb
import usb_operations
from nas_common import Conflict, command, locked, save
from usb_automount import REFRESH

ERRORS = (Conflict, OSError, subprocess.SubprocessError)
LED = Path("/sys/class/leds/white:sys")
PATTERNS = {"working": (150, 150), "ready": (500, 500), "failed": (150, 1350)}


@contextmanager
def storage_lock():
    # USB owners have been signalled. Give their cleanup and other short storage tasks time to finish.
    deadline = time.monotonic() + 30
    while True:
        lock = locked()
        try:
            lock.__enter__()
        except Conflict:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
        else:
            break
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def wait_for_usb_operations():
    deadline = time.monotonic() + 30
    while True:
        running = False
        for path in usb_operations.OPERATIONS.iterdir():
            try:
                pidfd = usb_operations.active_operation(path)
            except FileNotFoundError:
                continue
            if pidfd is not None:
                os.close(pidfd)
                running = True
        if not running:
            return
        if time.monotonic() >= deadline:
            raise Conflict("Mindestens eine USB-Aktion konnte nicht beendet werden.")
        time.sleep(0.1)


def release_volumes():
    registry = usb.volumes()
    targets = {identity: volume for identity, volume in registry.items() if usb.mountpoint(identity)}
    state = access.config()
    refresh = REFRESH.exists() or any(item["source"] in targets for item in state["shares"].values())
    failures = []
    try:
        if refresh:
            REFRESH.touch()
            access.stop_access()
        for identity, volume in targets.items():
            try:
                # Check that the mount belongs to the USB hardware, even if the registry is stale.
                usb.mounted_device(identity, volume)
                if volume["filesystem"] == "btrfs":
                    command("btrfs", "scrub", "cancel", str(usb.ROOT / identity), check=False, timeout=10)
                usb.detach({"volume": identity})
            except ERRORS as exc:
                failures.append(f"{identity}: {exc}")
    finally:
        if refresh:
            access.apply(state)
            REFRESH.unlink(missing_ok=True)
    return failures


def release_disks(disks):
    failures = []
    inventory = {disk["id"]: disk for disk in usb.inventory(udev_only=True)}
    for identity, path in usb.present_disks(disks).items():
        disk = inventory.get(identity)
        if disk is None:
            failures.append(f"{path}: Das USB-Gerät ist nicht eindeutig zugeordnet.")
            continue
        try:
            for entry in [disk, *disk.get("children", [])]:
                for child in entry.get("children", []):
                    if child["type"] != "crypt" or any(child.get("mountpoints") or []) or child.get("children"):
                        continue
                    mapper = Path(child["path"]).resolve().name
                    node = Path("/sys/class/block") / mapper
                    name = usb.attribute(node / "dm" / "name")
                    if (name and name.startswith("pelican-usb-")
                            and {slave.name for slave in (node / "slaves").iterdir()} == {Path(entry["path"]).name}):
                        command("cryptsetup", "close", name, timeout=15)

            # O_EXCL also guards USB partitions mounted outside PelicanNAS or held by another block device.
            fd = os.open(disk["path"], os.O_RDONLY | os.O_EXCL | os.O_NOFOLLOW)
            try:
                if not usb.present_disks({disk["id"]: disk["path"]}):
                    continue
                command("blockdev", "--flushbufs", f"/proc/self/fd/{fd}", pass_fds=(fd,), timeout=15)
            finally:
                os.close(fd)
        except ERRORS as exc:
            if usb.present_disks({disk["id"]: disk["path"]}):
                failures.append(f"{disk['path']}: {exc}")
    return failures


def eject():
    with usb_operations.admission(fcntl.LOCK_EX):
        disks = {disk["id"]: disk["path"] for disk in usb.inventory(udev_only=True)}
        save(usb_operations.STATE, {"phase": "working", "disks": disks})
        phase = "failed"
        try:
            if disks:
                try:
                    command("systemctl", "start", "--no-block", "pelican-usb-eject-led.service")
                except ERRORS as exc:
                    print(f"USB-LED konnte nicht gestartet werden: {exc}", file=sys.stderr)
            usb_operations.interrupt_operations()
            transfer_jobs.cancel_usb_waiting()
            wait_for_usb_operations()
            with storage_lock():
                failures = release_volumes()
                failures.extend(release_disks(disks))
                if failures:
                    raise Conflict("\n".join(failures))
            phase = "ready"
            print(f"USB-Auswurf abgeschlossen. Angeschlossene Datenträger beim Start: {len(disks)}.")
        finally:
            save(usb_operations.STATE, {"phase": phase, "disks": disks})


def watch_led():
    stopping = False

    def stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    original = None
    pattern = None

    def write(attribute, value):
        (LED / attribute).write_text(f"{value}\n")

    def restore():
        if original is not None:
            trigger, brightness, delays = original
            write("trigger", "none")
            write("brightness", brightness)
            if trigger == "timer":
                write("trigger", "timer")
                write("delay_on", delays[0])
                write("delay_off", delays[1])

    try:
        while not stopping:
            state = usb_operations.eject_state()
            phase = state["phase"] if usb.present_disks(state["disks"]) else "idle"
            if phase == "working" and not usb_operations.ejecting():
                # A killed eject process releases its lock without writing a result.
                phase = usb_operations.eject_state()["phase"]
                if phase == "working":
                    phase = "failed"
            if phase != pattern:
                if phase in PATTERNS:
                    if original is None:
                        trigger = next(item[1:-1] for item in (LED / "trigger").read_text().split()
                                       if item.startswith("["))
                        if trigger not in ("none", "timer"):
                            print(f"USB-LED bleibt beim aktiven Trigger {trigger}.", file=sys.stderr)
                            return
                        brightness = (LED / "brightness").read_text().strip()
                        delays = tuple((LED / name).read_text().strip() for name in ("delay_on", "delay_off")) \
                            if trigger == "timer" else ()
                        original = (trigger, brightness, delays)
                        write("trigger", "none")
                        write("brightness", int(brightness) or int((LED / "max_brightness").read_text()))
                        write("trigger", "timer")
                    on, off = PATTERNS[phase]
                    write("delay_on", on)
                    write("delay_off", off)
                else:
                    restore()
                    original = None
                pattern = phase
            time.sleep(0.25 if pattern != "idle" else 1)
    finally:
        restore()


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--led"]:
            watch_led()
        else:
            eject()
    except ERRORS as exc:
        raise SystemExit(str(exc)) from None
