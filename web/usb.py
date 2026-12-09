"""Manage local USB disks. Internal SATA and eMMC are excluded at the device boundary."""

import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from nas_common import Conflict, command, load, output, save
from usb_operations import Interrupted, defer_interrupt, eject_state

ROOT = Path("/srv/pelican/usb")
REGISTRY = Path("/etc/pelicannas/access/usb.json")
CONNECTIONS = Path("/run/pelican-usb/connections.json")
POWER_POLICY = REGISTRY.with_name("usb-power.json")
POWER_LOCK = Path("/run/pelican-usb-power.lock")
USB = re.compile(r"/dev/sd[a-z]+[0-9]*")
USB_DISK_NAME = re.compile(r"sd[a-z]+")
MAX_DELAY_MS = 2**31 - 1
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
FORMAT_FILESYSTEMS = {"btrfs", "ext4"}
COMPATIBLE_FILESYSTEMS = {
    "vfat": ("vfat", re.compile(r"[0-9a-f]{4}-[0-9a-f]{4}")),
    "exfat": ("exfat", re.compile(r"[0-9a-f]{4}-[0-9a-f]{4}")),
    "ntfs": ("ntfs3", re.compile(r"[0-9a-f]{16}")),
}
MOUNT_FILESYSTEMS = FORMAT_FILESYSTEMS | COMPATIBLE_FILESYSTEMS.keys()
PBKDF = ("--pbkdf", "argon2id", "--pbkdf-memory", "65536", "--pbkdf-parallel", "2")


def attribute(path):
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


def usb_location(node):
    parents = (node / "device").resolve(strict=True).parents
    device = next((parent for parent in parents if (parent / "idVendor").is_file()), None)
    if device is None:
        return None, None
    interface = next((parent for parent in parents if parent.parent == device), None)
    return device, interface


def power_id(device):
    try:
        fields = [(device / field).read_bytes().strip() for field in ("idVendor", "idProduct", "serial")]
    except OSError:
        return None
    if all(fields):
        return hashlib.sha256(b"\0".join(fields)).hexdigest()
    return None


def usb_features(node, device, interface):
    try:
        driver = (interface / "driver").readlink().name if interface else None
    except OSError:
        driver = None
    return {
        "version": attribute(device / "version"),
        "speedMbps": attribute(device / "speed"),
        "driver": driver,
        "autosuspendSupported": attribute(interface / "supports_autosuspend") if driver else None,
        "powerControl": attribute(device / "power/control"),
        "powerStatus": attribute(device / "power/runtime_status"),
        "autosuspendDelayMs": attribute(device / "power/autosuspend_delay_ms"),
        "autosuspendPersistent": power_id(device) is not None,
        "usb2Lpm": attribute(device / "power/usb2_hardware_lpm"),
        "usb3U1": attribute(device / "power/usb3_hardware_lpm_u1"),
        "usb3U2": attribute(device / "power/usb3_hardware_lpm_u2"),
        "discardMaxBytes": attribute(node / "queue/discard_max_bytes"),
        "logicalBlockBytes": attribute(node / "queue/logical_block_size"),
        "physicalBlockBytes": attribute(node / "queue/physical_block_size"),
    }


def disk_id(path, node):
    sequence = (node / "diskseq").read_text().strip()
    return hashlib.sha256(f"{path}:{sequence}".encode()).hexdigest()[:16]


def present_disks(disks):
    """Filter stored disk IDs by the kernel’s per-attachment sequence number."""
    present = {}
    for identity, path in disks.items():
        try:
            if disk_id(path, Path("/sys/class/block") / Path(path).name) == identity:
                present[identity] = path
        except FileNotFoundError:
            pass
    return present


def inventory(*, udev_only=False):
    properties = ("--properties-by", "udev") if udev_only else ()
    listing = output("lsblk", "--json", "--bytes", "--paths", "--tree",
                     *properties, "-o", "PATH,TYPE,TRAN,MODEL,SERIAL,SIZE,FSTYPE,UUID,LABEL,MOUNTPOINTS", timeout=10)
    devices = []
    for disk in json.loads(listing)["blockdevices"]:
        if disk["type"] != "disk" or disk["tran"] != "usb" or not USB.fullmatch(disk["path"]):
            continue
        node = Path("/sys/class/block") / Path(disk["path"]).name
        try:
            usb_device, interface = usb_location(node)
            if usb_device is None:
                continue
            disk["id"] = disk_id(disk["path"], node)
        except OSError:
            continue
        disk["features"] = usb_features(node, usb_device, interface)
        devices.append(disk)
    return devices


def status(shares):
    disks = inventory()
    available = {}
    for disk, part in candidates(disks):
        if part["uuid"]:
            available.setdefault(part["uuid"].lower(), []).append((disk, part))
    registered = []
    for identity, volume in volumes().items():
        mounted = mountpoint(identity)
        matches = available.get(identity, [])
        connected = bool(matches)
        if mounted:
            target = str(ROOT / identity)
            matches = [(disk, part) for disk, part in matches if has_mountpoint(part, target)]
        entry = {"id": identity, **volume, "mounted": mounted, "connected": connected,
                 "shares": sorted(name for name, share in shares.items() if share["source"] == identity)}
        if len(matches) == 1:
            disk, part = matches[0]
            entry.update(disk=disk["id"], path=part["path"])
        registered.append(entry)
    return {"disks": disks, "volumes": registered}


def volumes():
    return load(REGISTRY, {})


def mountpoint(key):
    return bool(output("findmnt", "-nro", "TARGET", "--mountpoint", str(ROOT / key), check=False))


def mount_id(key):
    return output("findmnt", "-nro", "ID", "--mountpoint", str(ROOT / key), check=False)


def candidates(disks):
    for disk in disks:
        parts = [part for part in disk.get("children", [])
                 if part["type"] == "part" and USB.fullmatch(part["path"])]
        for part in parts or [disk]:
            yield disk, part


def has_mountpoint(part, target):
    return any(target in (entry.get("mountpoints") or []) for entry in [part, *part.get("children", [])])


def remember(identity, disk, part, *, mounted):
    connections = load(CONNECTIONS, {})
    connections[identity] = {"disk": disk["id"], "path": part["path"],
                             "mountId": mount_id(identity) if mounted else ""}
    save(CONNECTIONS, connections)


def mounts():
    result = {}
    for key, volume in volumes().items():
        target = ROOT / key
        actual = output("findmnt", "-nro", "UUID", "--mountpoint", str(target), check=False)
        if actual and actual.lower() == volume["fsUuid"].lower():
            result[key] = target
    return result


def sources():
    mounted = mounts()
    result = {}
    for key, volume in volumes().items():
        mode = "eingebunden" if key in mounted else "ausgehängt"
        if volume["filesystem"] in COMPATIBLE_FILESYSTEMS:
            if key in mounted:
                mode = "nur Lesen" if volume.get("readOnly", True) else "Lesen und schreiben"
            mode = "gesamtes Volume · " + mode
        result[key] = f"USB · {volume['label']} ({mode})"
    return result


def device(request, *, whole=False):
    disk = next((entry for entry in inventory() if entry["id"] == request.get("disk")), None)
    if disk is None:
        raise Conflict("Das ursprüngliche USB-Gerät ist nicht mehr angeschlossen.")
    if disk["id"] in eject_state()["disks"]:
        raise Conflict("Das USB-Gerät wurde zum Auswerfen vorgemerkt. Ziehe es ab und schließe es erneut an.")
    path = request.get("path")
    if whole:
        if path == disk["path"]:
            return disk, disk
    else:
        for part in disk.get("children", []):
            if part["path"] == path and part["type"] == "part" and USB.fullmatch(path):
                return disk, part
        if path == disk["path"] and not any(part["type"] == "part" for part in disk.get("children", [])):
            return disk, disk
    raise ValueError("Bitte einen Datenträger oder eine seiner Partitionen auswählen.")


@contextmanager
def locked_power():
    with POWER_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def valid_power_delay(delay):
    return delay is None or type(delay) is int and 0 <= delay <= MAX_DELAY_MS


def write_power(power, control, delay=None):
    if delay is not None:
        (power / "autosuspend_delay_ms").write_text(f"{delay}\n")
    (power / "control").write_text(f"{control}\n")


def change_autosuspend(request):
    if "delayMs" not in request or not valid_power_delay(request["delayMs"]):
        raise ValueError("Bitte eine gültige Leerlaufzeit für Autosuspend eingeben.")
    delay = request["delayMs"]
    control = "on" if delay is None else "auto"
    with locked_power():
        disk, _ = device(request, whole=True)
        node = Path("/sys/class/block") / Path(disk["path"]).name
        location, interface = usb_location(node)
        if location is None or interface is None or attribute(interface / "supports_autosuspend") != "1":
            raise Conflict("Der Speichertreiber unterstützt Autosuspend für dieses Gerät nicht.")
        directory = os.open(location / "power", os.O_PATH | os.O_DIRECTORY)
        try:
            power = Path("/proc/self/fd") / str(directory)
            original_control = attribute(power / "control")
            original_delay = attribute(power / "autosuspend_delay_ms")
            if original_control not in {"on", "auto"} or original_delay is None:
                raise Conflict("Die Autosuspend-Einstellungen sind für dieses Gerät nicht verfügbar.")
            device(request, whole=True)
            identity = power_id(location)
            settings = load(POWER_POLICY, {}) if identity else {}
            try:
                write_power(power, control, delay)
                if attribute(power / "control") != control or (
                    delay is not None and attribute(power / "autosuspend_delay_ms") != str(delay)
                ):
                    raise Conflict("Der Kernel hat die Autosuspend-Einstellung nicht übernommen.")
                if identity:
                    settings[identity] = delay
                    save(POWER_POLICY, settings)
            except (Conflict, OSError):
                try:
                    write_power(power, original_control, original_delay)
                except OSError:
                    pass
                raise
        finally:
            os.close(directory)


def restore_autosuspend(name):
    if not USB_DISK_NAME.fullmatch(name) or not POWER_POLICY.is_file():
        return
    with locked_power():
        location, interface = usb_location(Path("/sys/class/block") / name)
        if location is None or interface is None or attribute(interface / "supports_autosuspend") != "1":
            return
        identity = power_id(location)
        settings = load(POWER_POLICY, {})
        if identity in settings and valid_power_delay(settings[identity]):
            delay = settings[identity]
            write_power(location / "power", "on" if delay is None else "auto", delay)


def unused(entry):
    if any(entry["mountpoints"] or []) or entry.get("children"):
        raise Conflict("Der Datenträger ist eingebunden oder wird von einem anderen Gerät verwendet.")
    if any((Path("/sys/class/block") / Path(entry["path"]).name / "holders").iterdir()):
        raise Conflict("Der Datenträger wird noch verwendet.")


def confirmation(request, entry):
    if request.get("confirm") != entry["path"]:
        raise ValueError("Zum Bestätigen bitte den vollständigen angezeigten Gerätepfad eingeben.")


def probe(path, field):
    return output("blkid", "-p", "-s", field, "-o", "value", path, check=False)


def ntfs_maintenance(request, *, repair):
    disk, part = device(request)
    path = part["path"]
    if not shutil.which("ntfsfix") or not shutil.which("ntfsinfo"):
        raise Conflict("Für die NTFS-Wartung wird das Debian-Paket ntfs-3g benötigt.")
    if repair:
        confirmation(request, part)
        if any(part["mountpoints"] or []):
            raise Conflict("Wirf das NTFS-Volume vor der Reparatur aus.")
        unused(part)
    elif any(part["mountpoints"] or []):
        mounts = output("findmnt", "-rn", "-o", "VFS-OPTIONS", "--source", path, check=False).splitlines()
        if not mounts or any("ro" not in options.split(",") for options in mounts):
            raise Conflict("Wirf das Volume für die Kurzprüfung aus oder binde es nur lesend ein.")

    flags = os.O_RDWR | os.O_EXCL if repair else os.O_RDONLY
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in {errno.EBUSY, errno.EROFS}:
            raise Conflict("Das NTFS-Gerät ist belegt oder schreibgeschützt.") from exc
        raise
    backing = f"/proc/self/fd/{fd}"
    loop = None
    try:
        device(request)
        kind = command("blkid", "-p", "-s", "TYPE", "-o", "value", backing,
                       pass_fds=(fd,), text=True, check=False)
        if kind.stdout.strip() != "ntfs":
            raise ValueError("Bitte ein direkt erkanntes NTFS-Volume auswählen.")
        target = backing
        if not repair:
            with defer_interrupt():
                loop = command("losetup", "--find", "--show", "--read-only", backing,
                               pass_fds=(fd,), text=True, timeout=10).stdout.strip()
            target = loop
        arguments = {"pass_fds": (fd,), "check": False, "text": True, "errors": "replace"}
        run = command("ntfsfix", "--clear-dirty" if repair else "--no-action", target,
                      timeout=100, **arguments)
        # ntfsinfo reads metadata only. --force also lets it report a set dirty bit.
        info = command("ntfsinfo", "--force", "--mft", target, timeout=15, **arguments)
        flags = re.search(r"^\s*Volume Flags: 0x([0-9a-fA-F]+)\b", info.stdout, re.MULTILINE)
        dirty = bool(int(flags[1], 16) & 1) if info.returncode == 0 and flags else None
        report = "\n".join(filter(None, (run.stdout.strip(), run.stderr.strip())))
        report = report.replace(target, path)[:8192]
        return {"disk": disk["id"], "path": path, "dirty": dirty, "output": report,
                "ok": run.returncode == 0 and (not repair or dirty is False)}
    finally:
        try:
            if loop:
                command("losetup", "--detach", loop, timeout=10)
        finally:
            os.close(fd)


def secret(request, field, minimum):
    value = request.get(field)
    if not isinstance(value, str) or not minimum <= len(value) <= 256 or "\0" in value:
        raise ValueError(f"Die LUKS-Passphrase braucht {minimum}–256 Zeichen.")
    return value.encode()


def key(request, *, new=False):
    mode = request.get("keyMode")
    if mode == "passphrase":
        return secret(request, "key", 12 if new else 1)
    if mode == "smb":
        try:
            result = command("/usr/local/sbin/pelican-smb-key", "fetch", "data", timeout=25).stdout
        except subprocess.SubprocessError as exc:
            raise Conflict("Der vorhandene SATA-1-Schlüssel konnte nicht vom SMB-Schlüsselserver geladen werden.") from exc
        if result:
            return result
    raise ValueError("Bitte eine LUKS-Passphrase oder den vorhandenen SMB-Schlüssel wählen.")


def open_luks(path, identifier, value):
    mapper = "pelican-usb-" + identifier
    result = command("cryptsetup", "open", "--type", "luks", "--key-file", "-", path, mapper,
                     input=value, check=False, timeout=30)
    if result.returncode:
        raise Conflict("LUKS konnte nicht geöffnet werden. Prüfe den Schlüssel und den Gerätestatus.")
    return mapper


def require_unused_disk(disk):
    # Only ordinary partitions may be replaced. Mappers and mounted volumes block the operation.
    for part in disk.get("children", []):
        if part["type"] != "part":
            raise Conflict("Der Datenträger wird noch verwendet.")
        unused(part)
    if any(disk["mountpoints"] or []) or any(
        (Path("/sys/class/block") / Path(disk["path"]).name / "holders").iterdir()
    ):
        raise Conflict("Der Datenträger wird noch verwendet.")


def partition(request):
    _, disk = device(request, whole=True)
    confirmation(request, disk)
    if int(disk["size"]) < 128 * 1024**2:
        raise ValueError("Der Datenträger braucht mindestens 128 MiB.")
    require_unused_disk(disk)
    device(request, whole=True)
    command("sfdisk", "--lock=yes", "--wipe=always", "--wipe-partitions=always", disk["path"],
            input=b"label: gpt\n\ntype=0FC63DAF-8483-4772-8E79-3D69D8477DE4\n", timeout=25)
    command("udevadm", "settle", "--timeout=15", timeout=17)


def format_disk(request):
    _, part = device(request)
    confirmation(request, part)
    unused(part)
    fs = request.get("filesystem")
    if not isinstance(fs, str) or fs not in FORMAT_FILESYSTEMS:
        raise ValueError("Bitte Btrfs oder ext4 auswählen.")
    if int(part["size"]) < 128 * 1024**2:
        raise ValueError("Die Partition braucht mindestens 128 MiB.")
    path = part["path"]
    mode = request.get("keyMode")
    value = None if mode == "none" else key(request, new=True)
    device(request)
    mapper = None
    command("wipefs", "--all", "--lock=yes", "--", path, timeout=15)
    try:
        if value is not None:
            command("cryptsetup", "luksFormat", "--batch-mode", "--type", "luks2", *PBKDF,
                    "--key-file", "-", path, input=value, timeout=45)
            with defer_interrupt():
                mapper = open_luks(path, probe(path, "UUID"), value)
            path = "/dev/mapper/" + mapper
        if fs == "btrfs":
            command("mkfs.btrfs", "-f", "--nodiscard", path, timeout=60)
        else:
            command("mkfs.ext4", "-F", "-E", "nodiscard", path, timeout=60)
    finally:
        if mapper:
            command("cryptsetup", "close", mapper, timeout=15)
    command("udevadm", "settle", "--timeout=15", timeout=17)


def internal_ids():
    storage = Path("/etc/pelicannas/storage")
    return set().union(*(set((storage / role).read_text().split()) for role in ("data", "replica")))


def valid_uuid(filesystem, value):
    if filesystem in COMPATIBLE_FILESYSTEMS:
        return COMPATIBLE_FILESYSTEMS[filesystem][1].fullmatch(value)
    return UUID.fullmatch(value)


def validate_label(value):
    if isinstance(value, str):
        value = value.strip()
        if 1 <= len(value) <= 80 and all(char.isprintable() for char in value):
            return value
    raise ValueError("Der Anzeigename muss 1 bis 80 druckbare Zeichen enthalten.")


def rename(request):
    identity = request.get("volume")
    registry = volumes()
    if not isinstance(identity, str) or identity not in registry:
        raise Conflict("Das USB-Volume ist nicht mehr registriert.")
    registry[identity]["label"] = validate_label(request.get("label"))
    save(REGISTRY, registry)


def attach(request, *, file_gid, expected=None):
    disk, part = device(request)
    path = part["path"]
    outer_fs = probe(path, "TYPE")
    if outer_fs != "crypto_LUKS" and outer_fs not in MOUNT_FILESYSTEMS:
        raise ValueError("Unterstützt werden Btrfs, ext4, FAT (VFAT), exFAT und NTFS, optional in einem LUKS-Container.")
    identity = probe(path, "UUID").lower()
    if not valid_uuid(outer_fs, identity):
        raise ValueError("Zum Einbinden wird ein Dateisystem oder LUKS-Container mit UUID benötigt.")
    if "uuid" in request and request["uuid"] != identity:
        raise Conflict("Das ausgewählte USB-Volume wurde seit der Erkennung gewechselt.")
    label = validate_label(request["label"]) if "label" in request else None
    if identity in internal_ids():
        raise Conflict("Die Volume-UUID ist bereits für einen internen Datenträger reserviert.")
    if mountpoint(identity):
        raise Conflict("Dieses Volume ist bereits eingebunden.")
    unused(part)
    encrypted = outer_fs == "crypto_LUKS"
    if expected is not None and (identity != expected[0] or encrypted != expected[1]["encrypted"]):
        raise Conflict("Das ursprüngliche USB-Volume ist nicht mehr angeschlossen.")
    auto = request.get("autoMount")
    if auto is not None and type(auto) is not bool:
        raise ValueError("Ungültige Einstellung für das automatische Einbinden.")
    if auto and encrypted and request.get("keyMode") != "smb":
        raise ValueError("Für die automatische LUKS-Entsperrung wird der SMB-Schlüssel benötigt.")
    write_requested = request.get("write", True)
    if type(write_requested) is not bool:
        raise ValueError("Ungültige Einstellung für den USB-Schreibzugriff.")
    mapper = None
    target = ROOT / identity
    previous = volumes()
    old = previous.get(identity)
    if auto is None:
        auto = bool(old and old.get("autoMount"))
    mount_attempted = False
    try:
        if encrypted:
            value = key(request)
            device(request)
            with defer_interrupt():
                mapper = open_luks(path, identity, value)
            path = "/dev/mapper/" + mapper
        if encrypted:
            fs, fs_uuid = probe(path, "TYPE"), probe(path, "UUID").lower()
        else:
            fs, fs_uuid = outer_fs, identity
        if fs not in MOUNT_FILESYSTEMS or not valid_uuid(fs, fs_uuid):
            raise ValueError("Unterstützt werden Btrfs, ext4, FAT (VFAT), exFAT und NTFS mit einer gültigen UUID.")
        if fs == "btrfs":
            report = output("btrfs", "inspect-internal", "dump-super", path)
            if not re.search(r"^num_devices\s+1\s*$", report, re.MULTILINE):
                raise ValueError("Ein Btrfs aus mehreren Geräten kann hier nicht eingebunden werden.")
        if old and (old["fsUuid"].lower() != fs_uuid or old["filesystem"] != fs):
            raise Conflict("Das Dateisystem stimmt nicht mit dem registrierten Volume überein.")
        if fs_uuid in internal_ids() or fs_uuid in output("findmnt", "-rn", "-o", "UUID").lower().splitlines():
            raise Conflict("Ein Dateisystem mit derselben UUID ist bereits eingehängt.")
        ROOT.mkdir(mode=0o755, exist_ok=True)
        ROOT.chmod(0o755)
        target.mkdir(mode=0o000, exist_ok=True)
        options = "nodev,nosuid,noexec,noatime"
        compatible = fs in COMPATIBLE_FILESYSTEMS
        driver = fs
        if compatible:
            driver = COMPATIBLE_FILESYSTEMS[fs][0]
            options += ",utf8" if fs == "vfat" else ",iocharset=utf8"
            options += f",uid=0,gid={file_gid},dmask=0007,fmask=0117"
            if fs == "ntfs":
                options += ",windows_names"
        if not write_requested and fs in ("btrfs", "ext4"):
            options += ",rescue=nologreplay" if fs == "btrfs" else ",noload"
        mode = ["--read-write" if write_requested else "--read-only"]
        if not encrypted:
            device(request)
        try:
            mount_attempted = True
            command("mount", *mode, "-t", driver, "-o", options, "--", path, str(target), timeout=30)
        except subprocess.CalledProcessError as exc:
            if write_requested:
                raise Conflict("Das Volume konnte nicht schreibbar eingebunden werden. "
                               "Prüfe das Dateisystem oder versuche es schreibgeschützt.") from exc
            raise
        filesystem_label = probe(path, "LABEL") if encrypted else part.get("label")
        volume = {"label": label or (old and old["label"]) or filesystem_label or
                  (disk["model"] or disk["path"]).strip(),
                  "fsUuid": fs_uuid, "filesystem": fs, "encrypted": encrypted,
                  "serial": disk.get("serial"), "filesystemLabel": filesystem_label or None}
        actual = output("findmnt", "-nro", "VFS-OPTIONS", "--mountpoint", str(target)).split(",")
        if ("rw" if write_requested else "ro") not in actual:
            raise Conflict("Der gewünschte Schreibschutzmodus konnte nicht bestätigt werden.")
        volume["readOnly"] = not write_requested
        if auto:
            volume["autoMount"] = True
        remember(identity, disk, part, mounted=True)
        previous[identity] = volume
        save(REGISTRY, previous)
    except (ValueError, Conflict, Interrupted, OSError, subprocess.SubprocessError):
        if mount_attempted and mountpoint(identity):
            command("umount", "--", str(target))
        if mapper and (Path("/dev/mapper") / mapper).exists():
            command("cryptsetup", "close", mapper)
        raise


def detach(request):
    identity = request.get("volume")
    registry = volumes()
    if not isinstance(identity, str) or identity not in registry or not mountpoint(identity):
        raise Conflict("Das USB-Volume ist nicht eingebunden.")
    volume = registry[identity]
    attached = mounted_device(identity, volume) if volume.get("autoMount") else None
    command("umount", "--", str(ROOT / identity), timeout=20)
    if attached:
        disk, part = attached
        remember(identity, disk, part, mounted=False)
    close_mapper(identity, volume)


def close_mapper(identity, volume):
    mapper = "pelican-usb-" + identity
    if volume["encrypted"] and (Path("/dev/mapper") / mapper).exists():
        command("cryptsetup", "close", mapper, timeout=15)


def unregister(identity):
    registry = volumes()
    if not isinstance(identity, str) or identity not in registry:
        raise Conflict("Das USB-Volume ist nicht mehr registriert.")
    if mountpoint(identity):
        raise Conflict("Wirf das USB-Volume zuerst aus.")
    del registry[identity]
    save(REGISTRY, registry)


def mounted_device(identity, volume):
    actual_uuid = output("findmnt", "-nro", "UUID", "--mountpoint", str(ROOT / identity), check=False)
    if actual_uuid.lower() != volume["fsUuid"].lower():
        raise Conflict("Das eingebundene Dateisystem stimmt nicht mit dem registrierten Volume überein.")
    source = output("findmnt", "-vnro", "SOURCE", "--mountpoint", str(ROOT / identity), check=False)
    if source.startswith("/dev/"):
        node = Path(source).resolve().name
        if volume["encrypted"]:
            mapper = Path("/dev/mapper") / ("pelican-usb-" + identity)
            if mapper.exists() and mapper.resolve().name == node:
                slaves = list((Path("/sys/class/block") / node / "slaves").iterdir())
                node = slaves[0].name if len(slaves) == 1 else ""
            else:
                node = ""
        for disk, part in candidates(inventory()):
            if part["path"] == f"/dev/{node}" and (part["uuid"] or "").lower() == identity:
                return disk, part
    raise Conflict("Das eingebundene USB-Gerät konnte nicht eindeutig zugeordnet werden.")


def set_automount(request):
    identity, enabled = request.get("volume"), request.get("enabled")
    registry = volumes()
    if not isinstance(identity, str) or identity not in registry or type(enabled) is not bool:
        raise ValueError("Bitte ein registriertes USB-Volume auswählen.")
    volume = registry[identity]
    if enabled and not volume.get("autoMount"):
        disk, part = mounted_device(identity, volume)
        if volume["encrypted"]:
            value = key({"keyMode": "smb"})
            device({"disk": disk["id"], "path": part["path"]})
            if command("cryptsetup", "open", "--type", "luks", "--test-passphrase", "--key-file",
                       "-", part["path"], input=value, check=False, timeout=30).returncode:
                raise Conflict("Der SMB-Schlüssel passt nicht zu diesem USB-Volume.")
        remember(identity, disk, part, mounted=True)
    volume["autoMount"] = enabled
    save(REGISTRY, registry)


def add_key(request):
    _, part = device(request)
    path = part["path"]
    if probe(path, "TYPE") != "crypto_LUKS":
        raise ValueError("Bitte einen vorhandenen LUKS-Container auswählen.")
    value = key(request)
    new = secret(request, "newKey", 12)
    if new == value:
        raise ValueError("Die zusätzliche Passphrase muss sich vom vorhandenen Schlüssel unterscheiden.")
    device(request)
    fd = os.memfd_create("pelican-luks-key", flags=os.MFD_CLOEXEC)
    try:
        os.write(fd, new)
        os.lseek(fd, 0, os.SEEK_SET)
        if command("cryptsetup", "luksAddKey", "--batch-mode", *PBKDF, "--key-file", "-",
                   path, f"/proc/self/fd/{fd}", input=value, pass_fds=(fd,),
                   check=False, timeout=45).returncode:
            raise Conflict("Der Schlüssel konnte nicht hinzugefügt werden. Prüfe den bisherigen Schlüssel und die freien LUKS-Slots.")
    finally:
        os.close(fd)


if __name__ == "__main__" and len(sys.argv) == 2:
    restore_autosuspend(sys.argv[1])
