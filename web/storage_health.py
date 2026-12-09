#!/usr/bin/env python3
"""Storage health observations and read-only Btrfs scrub control."""

from __future__ import annotations

import json
import fcntl
import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import usb
import usb_operations
from nas_common import Conflict, atomic_write, command, load, output

BERLIN = ZoneInfo("Europe/Berlin")
CONFIG = Path("/etc/pelicannas/storage-health.json")
HISTORY = Path("/var/lib/pelicannas/storage-health.json")
TIMER_OVERRIDE = Path("/etc/systemd/system/pelican-scrub.timer.d/50-web.conf")
HISTORY_LIMIT = 90
SCRUB_LOCK = Path("/run/pelican-btrfs-scrub.lock")
HISTORY_LOCK = Path("/run/pelican-storage-health.lock")
STORAGE_CONFIG = Path("/etc/pelicannas/storage")
TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DISKS = {
    "data": {"name": "Daten", "mount": "/srv/pelican/data"},
    "replica": {"name": "Replikation", "mount": "/srv/pelican/replica"},
}
DEFAULT = {"scrubEnabled": False, "scrubDay": 6, "scrubTime": "04:00"}


def now():
    return datetime.now(BERLIN).isoformat(timespec="seconds")


def disk_path(role):
    """Resolve the SATA parent of the configured LUKS partition."""
    try:
        luks_uuid, _ = (STORAGE_CONFIG / role).read_text().split()
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", luks_uuid):
            return None
        partition = Path("/dev/disk/by-uuid") / luks_uuid
        if not stat.S_ISBLK(partition.stat().st_mode):
            return None
        parent, kind = output("lsblk", "-dnro", "PKNAME,TYPE", "--", str(partition)).split()
        if kind != "part" or not re.fullmatch(r"[A-Za-z0-9_-]+", parent):
            return None
        path = Path("/dev") / parent
        if output("lsblk", "-dnro", "TYPE,TRAN", "--", str(path)) == "disk sata":
            return path
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def settings():
    value = load(CONFIG, {})
    if not isinstance(value, dict):
        value = {}
    result = dict(DEFAULT)
    result.update(value)
    if type(result["scrubEnabled"]) is not bool:
        result["scrubEnabled"] = DEFAULT["scrubEnabled"]
    if type(result["scrubDay"]) is not int or not 0 <= result["scrubDay"] <= 6:
        result["scrubDay"] = DEFAULT["scrubDay"]
    if not isinstance(result["scrubTime"], str) or not TIME.fullmatch(result["scrubTime"]):
        result["scrubTime"] = DEFAULT["scrubTime"]
    return result


def validate_settings(enabled, day, value):
    if type(enabled) is not bool or type(day) is not int or not 0 <= day <= 6:
        raise ValueError("Bitte einen gültigen Scrub-Tag wählen.")
    if not isinstance(value, str) or not TIME.fullmatch(value):
        raise ValueError("Bitte eine gültige Scrub-Uhrzeit wählen.")
    return {"scrubEnabled": enabled, "scrubDay": day, "scrubTime": value}


def mount_state(role):
    mount = DISKS[role]["mount"]
    try:
        _, uuid = (STORAGE_CONFIG / role).read_text().split()
    except (OSError, ValueError):
        return False
    return output("findmnt", "--mountpoint", mount, "-nro", "FSTYPE,UUID", check=False) == f"btrfs {uuid}"


def emmc():
    fs = os.statvfs("/")
    total = fs.f_blocks * fs.f_frsize
    available = fs.f_bavail * fs.f_frsize
    used = total - available
    return {"mount": "/", "total": total, "available": available,
            "used": used, "percent": round(used * 100 / total, 1) if total else 100,
            "life": _emmc_life()}


def _emmc_life():
    values = {}
    for path in (Path("/sys/block/mmcblk0/device/life_time"), Path("/sys/block/mmcblk0/device/pre_eol_info")):
        try:
            values[path.name] = path.read_text().strip()
        except OSError:
            pass
    return values


def history():
    value = load(HISTORY, {})
    if not isinstance(value, dict):
        value = {}
    result = {role: [] for role in DISKS}
    for role in DISKS:
        entries = value.get(role, [])
        result[role] = entries[-HISTORY_LIMIT:] if isinstance(entries, list) else []
    result["emmc"] = value.get("emmc", [])[-HISTORY_LIMIT:] if isinstance(value.get("emmc", []), list) else []
    result["scrub"] = value.get("scrub", {}) if isinstance(value.get("scrub", {}), dict) else {}
    details = value.get("smartDetails", {})
    result["smartDetails"] = details if isinstance(details, dict) else {}
    return result


def _write_history(entries):
    HISTORY.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(HISTORY, json.dumps(entries, ensure_ascii=False), 0o600)


def _smart_report(role, *, wake=False):
    path = disk_path(role)
    if path is None:
        return {"query": "missing", "checked": now()}
    args = ("smartctl", "-j", "-d", "ata")
    try:
        result = command(*args, "-n", "standby,3,5", "-H", "-A", str(path),
                         check=False, timeout=8)
        if result.returncode == 3:
            if not wake:
                return {"query": "standby", "checked": now()}
            # Bypass the page cache so the disk sees a read even if the sector is cached.
            command("dd", f"if={path}", "of=/dev/null", "iflag=direct", "bs=4096", "count=1",
                    "status=none", check=False, timeout=20)
            result = command(*args, "-H", "-A", str(path), check=False, timeout=8)
        report = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"query": "error", "checked": now()}
    attributes = {
        entry["id"]: entry for entry in report.get("ata_smart_attributes", {}).get("table", [])
        if type(entry.get("id")) is int
    }

    def raw(attribute_id):
        return attributes.get(attribute_id, {}).get("raw", {}).get("value")

    passed = report.get("smart_status", {}).get("passed")
    return {"query": "ok" if passed is not None else "error", "checked": now(), "passed": passed,
            "temp": report.get("temperature", {}).get("current"), "reallocated": raw(5),
            "pending": raw(197), "uncorrectable": raw(198), "attributes": list(attributes.values())}


def record_smart(source="periodic", roles=DISKS):
    samples = {role: _smart_report(role, wake=source != "periodic") for role in roles}
    with HISTORY_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = history()
        if source in ("periodic", "manual"):
            entries["emmc"] = (entries["emmc"] + [{"checked": now(), "free": emmc()}])[-HISTORY_LIMIT:]
        for role, sample in samples.items():
            attributes = sample.pop("attributes", [])
            sample["source"] = source
            if attributes:
                previous = (entries["smartDetails"].get(role) or {}).get("checked")
                if not previous or datetime.fromisoformat(sample["checked"]) >= datetime.fromisoformat(previous):
                    entries["smartDetails"][role] = {"checked": sample["checked"], "attributes": attributes}
            if sample["query"] != "ok":
                continue
            entries[role].append(sample)
            entries[role].sort(key=lambda entry: datetime.fromisoformat(entry["checked"]))
            entries[role] = entries[role][-HISTORY_LIMIT:]
        _write_history(entries)
    return samples


def record_job_smart(source, roles):
    try:
        for role, sample in record_smart(source, roles).items():
            if sample["query"] != "ok":
                print(f"SMART-Messung für {DISKS[role]['name']} fehlgeschlagen: {sample['query']}",
                      file=sys.stderr)
    except (OSError, ValueError) as exc:
        print(f"SMART-Verlauf konnte nicht aktualisiert werden: {exc}", file=sys.stderr)


def _read_scrub(mount):
    if shutil.which("btrfs") is None:
        return {"state": "unavailable", "checked": now()}
    result = command("btrfs", "scrub", "status", mount, check=False, timeout=8)
    text = (result.stdout + b"\n" + result.stderr).decode(errors="replace").strip()
    status = re.search(r"\bstatus:\s*([A-Za-z_-]+)", text, re.IGNORECASE)
    errors = re.search(r"error\(s\) in:\s*(\d+)", text, re.IGNORECASE)
    summary = re.search(r"Error summary:\s*(.+)", text, re.IGNORECASE)
    if errors:
        errors_value = int(errors.group(1))
    elif summary and "no errors" in summary.group(1).lower():
        errors_value = 0
    elif summary:
        counts = [int(value) for value in re.findall(r"=\s*(\d+)", summary.group(1))]
        errors_value = sum(counts) if counts else None
    else:
        errors_value = None
    return {"state": status.group(1).lower() if status else ("unknown" if result.returncode else "ready"),
            "errors": errors_value, "summary": summary.group(1).strip() if summary else None, "checked": now()}


def _scrub_text_live(role):
    if not mount_state(role):
        return {"state": "unmounted", "checked": now()}
    return _read_scrub(DISKS[role]["mount"])


def _scrub_text(role):
    if not mount_state(role):
        return {"state": "unmounted", "checked": now()}
    if shutil.which("btrfs") is None:
        return {"state": "unavailable", "checked": now()}
    service = f"pelican-scrub@{role}.service"
    if output("systemctl", "is-active", service, check=False) in {"active", "activating"}:
        return {"state": "running", "checked": now()}
    saved = history().get("scrub", {}).get(role)
    if isinstance(saved, dict):
        return saved
    return {"state": "never", "checked": now()}


def _save_scrub(role, failed=False):
    observed = _scrub_text_live(role)
    if failed and not observed.get("errors"):
        observed.update(state="failed", errors=None)
    with HISTORY_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = history()
        entries["scrub"][role] = observed
        _write_history(entries)


def _scrub_lock():
    lock = SCRUB_LOCK.open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock
    except Exception:
        lock.close()
        raise


def warnings(smart, scrub):
    result = []
    free = emmc()["percent"]
    if free >= 92:
        result.append({"level": "critical", "code": "emmc-full", "text": "Die eMMC ist fast voll."})
    elif free >= 85:
        result.append({"level": "warning", "code": "emmc-low", "text": "Auf der eMMC ist wenig freier Speicher verfügbar."})
    for role, entries in smart.items():
        if role not in DISKS or not entries:
            continue
        latest = next((entry for entry in reversed(entries) if entry.get("query") == "ok"), entries[-1])
        if latest.get("passed") is False:
            result.append({"level": "critical", "code": f"smart-{role}", "text": f"SMART meldet einen Fehler auf {DISKS[role]['name']}."})
        if any(isinstance(latest.get(key), int) and latest[key] > 0 for key in ("pending", "uncorrectable")):
            result.append({"level": "critical", "code": f"sectors-{role}", "text": f"Auf {DISKS[role]['name']} gibt es problematische Sektoren."})
    for role, state in scrub.items():
        if state.get("errors") not in (None, 0) or state.get("state") == "failed":
            result.append({"level": "critical", "code": f"scrub-{role}", "text": f"Der letzte Btrfs-Scrub meldete Fehler auf {DISKS[role]['name']}."})
    return result


def status():
    smart = history()
    smart.pop("smartDetails")
    scrub = {role: _scrub_text(role) for role in DISKS}
    try:
        attached = {"usb": usb_health()}
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"PelicanNAS USB-Speicherzustand: {exc}", file=sys.stderr)
        attached = {"usbError": "Der USB-Speicherzustand ist gerade nicht verfügbar."}
    return {"settings": settings(), "emmc": emmc(), "smart": smart, "scrub": scrub,
            "warnings": warnings(smart, scrub), "checked": now(), **attached}


def usb_mount(identity, volume):
    if not isinstance(identity, str) or not any(usb.valid_uuid(fs, identity) for fs in usb.MOUNT_FILESYSTEMS):
        return None
    filesystem = usb.COMPATIBLE_FILESYSTEMS.get(volume["filesystem"], (volume["filesystem"],))[0]
    target = usb.ROOT / identity
    found = output("findmnt", "--mountpoint", str(target), "-nro", "FSTYPE,UUID", check=False).split()
    if len(found) == 2 and found[0] == filesystem and found[1].lower() == volume["fsUuid"].lower():
        return target
    return None


def usb_scrub_unit(identity):
    if isinstance(identity, str) and usb.UUID.fullmatch(identity):
        return f"pelican-usb-scrub@{identity}.service"
    return None


def usb_scrub_state(identity):
    unit = usb_scrub_unit(identity)
    if unit is None:
        return {}
    lines = output("systemctl", "show", "-p", "ActiveState", "-p", "Job", unit, check=False).splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def _scrub_pending(state):
    return state.get("ActiveState") in {"active", "activating", "deactivating"} or bool(state.get("Job"))


def usb_scrub_running(identity):
    return _scrub_pending(usb_scrub_state(identity))


def usb_health():
    registered = usb.volumes()
    entries = {}
    ntfs_tools = shutil.which("ntfsfix") and shutil.which("ntfsinfo")
    for disk, part in usb.candidates(usb.inventory()):
        fs = part.get("fstype")
        identity = (part.get("uuid") or "").lower()
        if not identity or fs not in usb.MOUNT_FILESYSTEMS | {"crypto_LUKS"}:
            continue
        if identity in entries and not usb.has_mountpoint(part, str(usb.ROOT / identity)):
            continue
        known = registered.get(identity, {})
        label = part.get("label")
        if fs == "crypto_LUKS":
            mapper = next((child for child in part.get("children", []) if child.get("type") == "crypt"), None)
            inner_label = mapper.get("label") if mapper is not None else known.get("filesystemLabel")
            label = inner_label or label
        entry = {"id": identity, "label": known.get("label") or label or disk.get("model") or part["path"],
                 "serial": disk.get("serial"), "filesystemLabel": label,
                 "filesystem": known.get("filesystem", fs), "encrypted": fs == "crypto_LUKS",
                 "path": part["path"], "connected": True}
        if fs == "ntfs" and ntfs_tools:
            mounted = any(part.get("mountpoints") or [])
            options = output("findmnt", "-rn", "-o", "VFS-OPTIONS", "--source", part["path"],
                             check=False).splitlines() if mounted else []
            entry["ntfs"] = {"disk": disk["id"], "path": part["path"], "repair": not mounted,
                             "check": not mounted or bool(options) and all("ro" in line.split(",") for line in options)}
        entries[identity] = entry
    for identity, volume in registered.items():
        entry = entries.setdefault(identity, {"id": identity, "label": volume["label"],
                                              "serial": volume.get("serial"),
                                              "filesystemLabel": volume.get("filesystemLabel"),
                                              "filesystem": volume["filesystem"],
                                              "encrypted": volume["encrypted"], "connected": False})
        mount = usb_mount(identity, volume)
        if mount:
            try:
                fs = os.statvfs(mount)
            except OSError:
                continue
            entry.update(mounted=True, connected=True, readOnly=bool(fs.f_flag & os.ST_RDONLY),
                         total=fs.f_blocks * fs.f_frsize, available=fs.f_bavail * fs.f_frsize)
            if volume["filesystem"] == "btrfs":
                state = usb_scrub_state(identity)
                try:
                    scrub = {"state": "running"} if _scrub_pending(state) else _read_scrub(mount)
                except (OSError, subprocess.SubprocessError):
                    scrub = {"state": "unknown"}
                if state.get("ActiveState") == "failed":
                    scrub["state"] = "failed"
                entry["scrub"] = scrub
    return list(entries.values())


def usb_btrfs_mount(identity):
    if usb_scrub_unit(identity) is not None:
        volume = usb.volumes().get(identity)
        if volume and volume["filesystem"] == "btrfs":
            mount = usb_mount(identity, volume)
            if mount:
                return mount
    raise Conflict("Das USB-Volume ist nicht als Btrfs eingebunden.")


def start_usb_scrub(identity):
    usb_btrfs_mount(identity)
    if not shutil.which("btrfs"):
        raise Conflict("btrfs-progs ist nicht installiert.")
    if usb_scrub_running(identity):
        return {"queued": False, "alreadyRunning": True}
    command("systemctl", "start", "--no-block", usb_scrub_unit(identity), timeout=10)
    return {"queued": True}


def scrub_usb(identity):
    mount = usb_btrfs_mount(identity)
    descriptor = os.open(mount, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _scrub_lock():
            if usb_btrfs_mount(identity) != mount or not os.path.samestat(os.fstat(descriptor), os.stat(mount)):
                raise Conflict("Das USB-Volume wurde während des Starts gewechselt.")
            command("btrfs", "scrub", "start", "-B", "-r", mount, timeout=7 * 24 * 3600)
    finally:
        os.close(descriptor)


def configure(enabled, day, value):
    new = validate_settings(enabled, day, value)
    CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    TIMER_OVERRIDE.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    timer = "pelican-scrub.timer"
    old = TIMER_OVERRIDE.read_text() if TIMER_OVERRIDE.exists() else None
    was_enabled = output("systemctl", "is-enabled", timer, check=False) == "enabled"
    was_active = output("systemctl", "is-active", timer, check=False) == "active"
    content = "[Timer]\nOnCalendar=\nOnCalendar=%s *-*-* %s:00 Europe/Berlin\n" % (DAY_NAMES[day], value)
    try:
        atomic_write(TIMER_OVERRIDE, content, 0o644)
        command("systemctl", "daemon-reload", timeout=10)
        if enabled:
            command("systemctl", "enable", timer, timeout=10)
            command("systemctl", "restart", timer, timeout=10)
        else:
            command("systemctl", "disable", "--now", timer, timeout=10)
        atomic_write(CONFIG, json.dumps(new, ensure_ascii=False), 0o600)
    except (OSError, subprocess.SubprocessError):
        if old is None:
            TIMER_OVERRIDE.unlink(missing_ok=True)
        else:
            atomic_write(TIMER_OVERRIDE, old, 0o644)
        command("systemctl", "daemon-reload", check=False, timeout=10)
        command("systemctl", "enable" if was_enabled else "disable", timer, check=False, timeout=10)
        command("systemctl", "restart" if was_active else "stop", timer, check=False, timeout=10)
        raise
    return status()


def start_scrub(role):
    if not isinstance(role, str) or role not in DISKS:
        raise ValueError("Unbekanntes Btrfs-Dateisystem.")
    if not mount_state(role):
        raise ValueError(f"{DISKS[role]['name']} ist nicht als Btrfs eingehängt.")
    service = f"pelican-scrub@{role}.service"
    if output("systemctl", "is-active", service, check=False) in {"active", "activating"}:
        return {"queued": False, "alreadyRunning": True, "role": role}
    command("systemctl", "start", "--no-block", service, timeout=10)
    return {"queued": True, "role": role}


def change(fields):
    """Apply one authenticated web action and return a dashboard payload."""
    if not isinstance(fields, dict):
        raise ValueError("Ungültige Speicherzustandsaktion.")
    action = fields.get("action")
    if action == "settings":
        return configure(fields.get("scrubEnabled"), fields.get("scrubDay"), fields.get("scrubTime"))
    if action == "scrub":
        return start_scrub(fields.get("target"))
    if action == "record":
        record_smart("manual")
        return status()
    raise ValueError("Unbekannte Speicherzustandsaktion.")


def scrub_all():
    failed = []
    for role in DISKS:
        if not mount_state(role):
            continue
        service = f"pelican-scrub@{role}.service"
        result = command("systemctl", "start", service, timeout=7 * 24 * 3600, check=False)
        if result.returncode:
            failed.append(role)
    if failed:
        raise RuntimeError(f"Btrfs-Scrub fehlgeschlagen: {', '.join(failed)}")


def scrub_role(role):
    if role not in DISKS:
        raise ValueError("Unbekanntes Btrfs-Dateisystem.")
    if shutil.which("btrfs") is None:
        raise RuntimeError("btrfs-progs ist nicht installiert.")
    lock = _scrub_lock()
    try:
        if not mount_state(role):
            raise ValueError(f"{DISKS[role]['name']} ist nicht als Btrfs eingehängt.")
        record_job_smart("scrub", (role,))
        try:
            command("btrfs", "scrub", "start", "-B", "-r", DISKS[role]["mount"], timeout=7 * 24 * 3600)
        except (OSError, subprocess.SubprocessError):
            _save_scrub(role, failed=True)
            raise
        else:
            _save_scrub(role)
    finally:
        lock.close()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--record-smart"]:
        record_smart()
    elif argv == ["--record-smart", "replication"]:
        if all(mount_state(role) for role in DISKS):
            record_job_smart("replication", DISKS)
    elif argv == ["--scrub-all"]:
        scrub_all()
    elif len(argv) == 2 and argv[0] == "--scrub-role":
        scrub_role(argv[1])
    elif len(argv) == 2 and argv[0] == "--scrub-usb":
        try:
            with usb_operations.operation():
                scrub_usb(argv[1])
        except (usb_operations.Ejecting, usb_operations.Interrupted) as exc:
            raise SystemExit(str(exc)) from None
    else:
        raise SystemExit("Aufruf: --record-smart [replication] | --scrub-all")


if __name__ == "__main__":
    main()
