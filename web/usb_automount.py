"""Reconcile registered USB volumes after boot and USB block-device events."""

import subprocess
import sys

import access
import transfer_jobs
import usb
import usb_operations
from nas_common import Conflict, command, load, locked, save


REFRESH = usb.CONNECTIONS.with_name("refresh-shares")


def reconcile():
    attached = []
    registry = usb.volumes()
    connections = load(usb.CONNECTIONS, {})
    enabled = {identity: volume for identity, volume in registry.items() if volume.get("autoMount")}
    if not (enabled or connections or REFRESH.exists()):
        return
    available = list(usb.candidates(usb.inventory(udev_only=True)))
    connected = {(disk["id"], part["path"]) for disk, part in available}
    state = access.config()
    shared = {item["source"] for item in state["shares"].values()}
    changed = False
    for identity, connection in list(connections.items()):
        if identity not in registry:
            del connections[identity]
            changed = True
            continue
        if (connection["disk"], connection["path"]) in connected:
            continue
        try:
            recorded = connection["mountId"]
            if recorded:
                current = usb.mount_id(identity)
                if current == recorded:
                    if identity in shared:
                        REFRESH.touch()
                        access.stop_access()
                    command("umount", "--", str(usb.ROOT / identity), timeout=20)
                if not current or current == recorded:
                    usb.close_mapper(identity, registry[identity])
            del connections[identity]
            changed = True
        except (Conflict, OSError, subprocess.SubprocessError) as exc:
            print(f"USB {identity}: {exc}", file=sys.stderr)
    if changed:
        save(usb.CONNECTIONS, connections)

    ejected = usb_operations.eject_state()["disks"]
    for identity, volume in enabled.items():
        if identity in connections or usb.mountpoint(identity):
            continue
        matches = [(disk, part) for disk, part in available if (part["uuid"] or "").lower() == identity]
        if len(matches) != 1:
            if matches:
                print(f"USB {identity}: UUID ist mehrfach angeschlossen.", file=sys.stderr)
            continue
        disk, part = matches[0]
        if disk["id"] in ejected:
            continue
        try:
            usb.attach({"disk": disk["id"], "path": part["path"], "keyMode": "smb",
                        "write": not volume.get("readOnly", volume["filesystem"] in usb.COMPATIBLE_FILESYSTEMS)},
                       file_gid=access.group(access.ACCOUNT_GROUP), expected=(identity, volume))
            if identity in shared:
                REFRESH.touch()
            attached.append(identity)
            print(f"USB {identity}: automatisch eingebunden.")
        except (Conflict, ValueError, OSError, subprocess.SubprocessError) as exc:
            print(f"USB {identity}: {exc}", file=sys.stderr)

    transfer_jobs.usb_attached(attached)

    if REFRESH.exists() and ("sata" not in shared or access.sata_ready()):
        access.apply(state)
        REFRESH.unlink()


if __name__ == "__main__":
    try:
        with usb_operations.operation(), locked():
            reconcile()
    except (usb_operations.Ejecting, usb_operations.Interrupted):
        pass
    except Conflict as exc:
        print(exc, file=sys.stderr)
