#!/usr/bin/env python3
"""Local control socket for the unprivileged PelicanNAS web server."""

import fcntl
import json
import os
import re
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import access
import power
import sessions
import snapshots
import storage_health
import transfer
import transfer_jobs
import usb
import usb_operations
import cloud
from nas_common import Conflict, atomic_write, locked

TIMER = "pelican-replication.timer"
REPLICATION = "pelican-replication.service"
TIMER_OVERRIDE = Path("/etc/systemd/system/pelican-replication.timer.d/50-web.conf")
TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
BERLIN = ZoneInfo("Europe/Berlin")


def command(*args, check=True, timeout=5):
    return subprocess.run(
        args, capture_output=True, text=True, check=check, timeout=timeout,
        env=dict(os.environ, LC_ALL="C", TZ="UTC", SYSTEMD_COLORS="0"),
    )


def read(path, default=""):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def unit_state(unit, *keys):
    flags = [f"--property={key}" for key in keys]
    result = command("systemctl", "show", "--no-pager", *flags, unit).stdout
    return dict(line.split("=", 1) for line in result.splitlines() if "=" in line)


def iso_now():
    return datetime.now(BERLIN).isoformat(timespec="seconds")


def capacity(path):
    fs = os.statvfs(path)
    return {"total": fs.f_blocks * fs.f_frsize, "available": fs.f_bavail * fs.f_frsize}


def sensors():
    values = {"soc": None, "rpm": None, "pwm": None}
    channels = {"soc_thermal": ("soc", "temp1_input"), "pwmfan": ("pwm", "pwm1"),
                "rtd129x_fan": ("rpm", "fan1_input")}
    for path in Path("/sys/class/hwmon").glob("hwmon*"):
        channel = channels.get(read(path / "name"))
        if channel:
            key, filename = channel
            value = read(path / filename)
            if value.isdecimal():
                values[key] = int(value)
    return values


def disk_info():
    disks = []
    history = storage_health.history()
    for role, disk in storage_health.DISKS.items():
        path = storage_health.disk_path(role)
        mount = disk["mount"]
        mode = "unbekannt"
        if path is not None:
            try:
                result = command("hdparm", "-C", str(path), check=False, timeout=2).stdout
                match = re.search(r"drive state is:\s+(\S+)", result)
                if match:
                    mode = match[1]
            except subprocess.TimeoutExpired:
                pass
        mounted = command("findmnt", "--mountpoint", mount, "-nro", "FSTYPE", check=False).stdout.strip() == "btrfs"
        smart = next((sample for sample in reversed(history[role]) if sample.get("query") == "ok"), None)
        disks.append({"role": role, "name": disk["name"], "mode": mode, "mounted": mounted,
                      "mount": mount, "space": capacity(mount) if mounted else None,
                      "smart": smart, "smartDetails": history["smartDetails"].get(role)})
    return disks


def schedule():
    match = re.search(r"OnCalendar=\*-\*-\* (\d\d:\d\d):00 Europe/Berlin", read(TIMER_OVERRIDE))
    timer = unit_state(TIMER, "UnitFileState", "ActiveState", "NextElapseUSecRealtime")
    next_run = timer.get("NextElapseUSecRealtime", "")
    try:
        next_run = datetime.strptime(next_run, "%a %Y-%m-%d %H:%M:%S %Z").replace(
            tzinfo=ZoneInfo("UTC")).astimezone(BERLIN).isoformat(timespec="seconds")
    except ValueError:
        next_run = None
    return {"time": match[1] if match else "03:00", "enabled": timer.get("UnitFileState") == "enabled",
            "active": timer.get("ActiveState") == "active", "next": next_run}


def drive_counts():
    """Count physical disks and mounts without probing file system signatures."""
    try:
        result = command("lsblk", "--json", "--tree", "--properties-by", "udev",
                         "-o", "NAME,TYPE,TRAN,MOUNTPOINTS", timeout=3)
        devices = json.loads(result.stdout)["blockdevices"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None

    def mounted(device):
        return any(device.get("mountpoints") or ()) or any(map(mounted, device.get("children", ())))

    disks = [device for device in devices if device["type"] == "disk"]
    usb_disks = [device for device in disks if device["tran"] == "usb"]
    return {"sata": sum(device["tran"] == "sata" for device in disks),
            "usb": len(usb_disks), "usbMounted": sum(map(mounted, usb_disks))}


def status():
    state = unit_state(REPLICATION, "ActiveState", "Result")
    history = command("journalctl", "-u", REPLICATION, "--no-pager", "--reverse", "-o", "cat", "-n", "8",
                      "--grep=^Wiederherstellungspunkt", check=False).stdout.splitlines()
    generations = [line.rsplit("/", 1)[-1] for line in history if line.startswith("Wiederherstellungspunkt")]
    uptime = read("/proc/uptime", "0").split()[0]
    os_label = next((line.split("=", 1)[1].strip('"') for line in read("/etc/os-release").splitlines()
                     if line.startswith("PRETTY_NAME=")), "Debian")
    memory = {line.split(":")[0]: int(line.split()[1]) * 1024
              for line in read("/proc/meminfo").splitlines() if line.startswith(("MemTotal:", "MemAvailable:"))}
    return {"hostname": socket.gethostname(), "model": read("/proc/device-tree/model").rstrip("\0"),
            "os": os_label, "kernel": os.uname().release, "arch": os.uname().machine,
            "uptime": int(float(uptime)), "system_space": capacity("/"), "memory": memory,
            "sensors": sensors(), "disks": disk_info(), "driveCounts": drive_counts(), "checked": iso_now(),
            "replication": {**schedule(), "state": state.get("ActiveState"), "result": state.get("Result"),
                            "generations": generations}}


def system_events(category):
    filters = {
        "services": ("--unit=pelican-*",),
        "warnings": ("--priority=warning",),
    }
    if not isinstance(category, str) or category not in filters:
        raise ValueError("Unbekannte Ereigniskategorie.")
    result = command(
        "journalctl", "--no-pager", "--reverse", "--lines=60", "--output=json",
        "--output-fields=MESSAGE,PRIORITY,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER",
        *filters[category], timeout=10,
    )
    events = []
    for line in result.stdout.splitlines():
        entry = json.loads(line)
        message = entry.get("MESSAGE")
        if not isinstance(message, str):
            continue
        events.append({
            "time": datetime.fromtimestamp(int(entry["__REALTIME_TIMESTAMP"]) / 1e6, BERLIN).isoformat(),
            "unit": entry.get("_SYSTEMD_UNIT") or entry.get("SYSLOG_IDENTIFIER"),
            "priority": entry.get("PRIORITY"),
            "message": message[:600],
        })
    return {"events": events}


def system_power(action, source):
    if action not in ("poweroff", "reboot"):
        raise ValueError("Unbekannte Energieaktion.")
    try:
        command("systemd-run", "--quiet", "--unit=pelican-system-power", "--on-active=5s",
                "--timer-property=AccuracySec=1s",
                "/usr/bin/systemctl", "--no-block", action)
    except subprocess.CalledProcessError:
        if unit_state("pelican-system-power.timer", "ActiveState").get("ActiveState") == "active":
            raise Conflict("Eine Energieaktion ist bereits geplant.") from None
        raise
    origin = "Home Assistant" if source == "mqtt" else "Webinterface"
    print(f"Energieaktion über {origin} geplant: {action}", file=sys.stderr, flush=True)
    return {"queued": True}


def configure_clock(value, enabled):
    if not isinstance(value, str) or not TIME.fullmatch(value) or type(enabled) is not bool:
        raise ValueError("Bitte eine gültige Uhrzeit wählen.")
    with open("/run/pelican-web-schedule.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = TIMER_OVERRIDE.read_text() if TIMER_OVERRIDE.exists() else None
        was_enabled = schedule()["enabled"]
        TIMER_OVERRIDE.parent.mkdir(exist_ok=True)
        atomic_write(TIMER_OVERRIDE, f"[Timer]\nOnCalendar=\nOnCalendar=*-*-* {value}:00 Europe/Berlin\n", 0o644)
        try:
            command("systemctl", "daemon-reload", timeout=10)
            if enabled:
                command("systemctl", "enable", TIMER)
                command("systemctl", "restart", TIMER)
            else:
                command("systemctl", "disable", "--now", TIMER)
        except subprocess.SubprocessError:
            if old is None:
                TIMER_OVERRIDE.unlink(missing_ok=True)
            else:
                atomic_write(TIMER_OVERRIDE, old, 0o644)
            command("systemctl", "daemon-reload", check=False, timeout=10)
            command("systemctl", "enable" if was_enabled else "disable", "--now", TIMER, check=False)
            raise
    return schedule()


def main():
    try:
        request = json.loads(sys.stdin.buffer.readline(131073))
        if not isinstance(request, dict):
            raise ValueError("Ungültige Anfrage.")
        operation = request.get("operation")
        if operation == "status":
            result = status()
        elif operation == "health":
            result = storage_health.record_smart("manual")
        elif operation == "schedule":
            result = configure_clock(request.get("time"), request.get("enabled"))
        elif operation == "power_status":
            result = power.status()
        elif operation == "power_update":
            result = power.configure(request["fields"])
        elif operation == "system_events":
            result = system_events(request.get("category"))
        elif operation == "system_power":
            result = system_power(request.get("action"), request.get("source"))
        elif operation == "replicate":
            command("systemctl", "start", "--no-block", REPLICATION)
            result = {"queued": True}
        elif operation in ("identity_status", "identity_download", "identity_change"):
            import identities
            if operation == "identity_status":
                result = identities.status()
            elif operation == "identity_download":
                result = identities.public_file(request.get("which"))
            else:
                result = identities.change(request["fields"], request.get("served"))
        elif operation == "web_password_store":
            from web_credentials import replace
            result = replace(request.get("expected"), request.get("encoded"))
        elif operation == "security_audit":
            import security_audit
            result = security_audit.recent()
        elif operation in ("mqtt_status", "mqtt_change"):
            import mqtt_security
            result = mqtt_security.status() if operation == "mqtt_status" else mqtt_security.change(request["fields"])
        elif operation == "access_status":
            result = access.status()
        elif operation == "access_update":
            with locked():
                fields = request["fields"]
                if fields.get("section") == "ssh-keys":
                    raise ValueError("Bitte die SSH-Schlüsselverwaltung verwenden.")
                result = access.change(fields)
                import security_audit
                labels = {"user": "Dateikonto", "share": "Freigabe", "services": "Protokolle",
                          "networks": "Quellnetze"}
                label = labels.get(fields.get("section"), "Freigaben")
                name = fields.get("name", "") if fields.get("section") in ("user", "share") else ""
                security_audit.record("access_changed", f"{label} {name}".strip())
        elif operation == "snapshots_status":
            result = snapshots.status()
        elif operation == "snapshots_update":
            result = snapshots.change(request["fields"])
        elif operation == "storage_health_status":
            result = storage_health.status()
        elif operation == "storage_health_update":
            fields = request["fields"]
            action = fields.get("action")
            if action == "settings":
                with locked():
                    result = storage_health.configure(fields.get("scrubEnabled"), fields.get("scrubDay"),
                                                      fields.get("scrubTime"))
            elif action == "scrub":
                result = storage_health.start_scrub(fields.get("target"))
            elif action == "usb-scrub":
                with usb_operations.operation(), locked():
                    result = storage_health.start_usb_scrub(fields.get("volume"))
            elif action == "record":
                result = storage_health.change(fields)
            else:
                raise ValueError("Unbekannte Aktion für den Speicherzustand.")
        elif operation in ("lan_ipv4_status", "lan_ipv4_update"):
            import lan
            import lan_ipv4
            if operation == "lan_ipv4_status":
                state = lan.status()
                result = {"settings": lan_ipv4.settings(state), "lan": state,
                          "emergencyAddress": str(lan.EMERGENCY_IP)}
            else:
                result = lan_ipv4.change(request["fields"])
        elif operation == "sessions_status":
            if request.get("fields", {}).get("view") == "network":
                import lan
                result = {"lan": lan.status(), "networks": access.config()["networks"]}
            else:
                result = sessions.status()
        elif operation == "sessions_update":
            fields = request["fields"]
            if fields.get("action") != "networks":
                raise ValueError("Unbekannte Aktion für Dateisitzungen.")
            with locked():
                access.change({"section": "networks", "networks": fields.get("networks")})
                import security_audit
                security_audit.record("access_changed", "Quellnetze")
                result = sessions.status()
        elif operation in ("recovery_status", "recovery_update"):
            import recovery

            result = recovery.status() if operation == "recovery_status" else recovery.submit(request["fields"])
        elif operation == "usb_status":
            result = usb.status(access.config()["shares"])
        elif operation == "transfer_status":
            result = transfer.status(request["fields"])
        elif operation == "transfer_update":
            with locked():
                result = transfer.start(request["fields"])
        elif operation == "transfer_jobs_status":
            result = transfer_jobs.job_status()
        elif operation == "transfer_jobs_update":
            with locked():
                result = transfer_jobs.change(request["fields"])
        elif operation == "transfer_conflicts_status":
            import transfer_conflicts

            result = transfer_conflicts.status(request["fields"])
        elif operation == "transfer_conflicts_update":
            with locked():
                result = transfer_jobs.submit_resolution(request["fields"])
        elif operation == "cloud_status":
            result = cloud.status(request["fields"])
        elif operation == "cloud_update":
            fields = request["fields"]
            with locked():
                identity = fields.get("id")
                if fields.get("action") in ("remove", "settings", "connect") and identity:
                    old = cloud.registered(identity)
                    if fields["action"] == "remove" or (
                        fields["action"] == "settings" and old["root"] != fields.get("root")
                    ):
                        transfer_jobs.check_dependency(identity)
                    elif transfer_jobs.busy(identity, queued=True):
                        raise Conflict("Auf diesem Speicher steht noch ein Ordnertransfer an.")
                result = cloud.change(fields, request["session"], request["origin"])
        elif operation == "usb_update":
            fields = request["fields"]
            usb_action = fields.get("action")
            ntfs_report = None
            with usb_operations.operation(), locked():
                if usb_action == "autosuspend":
                    usb.change_autosuspend(fields)
                elif usb_action in ("ntfs-check", "ntfs-repair"):
                    ntfs_report = usb.ntfs_maintenance(fields, repair=usb_action == "ntfs-repair")
                elif usb_action == "partition":
                    usb.partition(fields)
                elif usb_action == "format":
                    usb.format_disk(fields)
                elif usb_action == "add-key":
                    usb.add_key(fields)
                elif usb_action == "attach":
                    usb.attach(fields, file_gid=access.group(access.ACCOUNT_GROUP))
                    access.apply(access.config())
                elif usb_action == "rename":
                    usb.rename(fields)
                elif usb_action == "automount":
                    usb.set_automount(fields)
                elif usb_action == "unregister":
                    identity = fields.get("volume")
                    registry = usb.volumes()
                    if not isinstance(identity, str) or identity not in registry:
                        raise Conflict("Das USB-Volume ist nicht mehr registriert.")
                    if usb.mountpoint(identity):
                        raise Conflict("Wirf das USB-Volume zuerst aus.")
                    transfer_jobs.check_dependency(identity)
                    if storage_health.usb_scrub_running(identity):
                        raise Conflict("Warte mit dem Entfernen, bis der Btrfs-Scrub beendet ist.")
                    state = access.config()
                    shares = sorted(name for name, share in state["shares"].items() if share["source"] == identity)
                    if fields.get("shares") != shares:
                        raise Conflict("Die zugehörigen Freigaben haben sich geändert. Aktualisiere die USB-Liste.")
                    usb.close_mapper(identity, registry[identity])
                    if shares:
                        access.remove_volume_shares(state, shares)
                    usb.unregister(identity)
                elif usb_action == "detach":
                    identity = fields.get("volume")
                    if not isinstance(identity, str) or identity not in usb.volumes() or not usb.mountpoint(identity):
                        raise Conflict("Das USB-Volume ist nicht eingebunden.")
                    transfer.check_eject(identity)
                    if storage_health.usb_scrub_running(identity):
                        raise Conflict("Warte mit dem Auswerfen, bis der Btrfs-Scrub beendet ist.")
                    access.stop_access()
                    try:
                        usb.detach(fields)
                    finally:
                        access.apply(access.config())
                else:
                    raise ValueError("Unbekannte USB-Aktion.")
                result = usb.status(access.config()["shares"])
                if ntfs_report is not None:
                    result["ntfsReport"] = ntfs_report
        else:
            raise ValueError("Unbekannte Aktion.")
        print(json.dumps({"data": result}, ensure_ascii=False))
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "status": 400}, ensure_ascii=False))
    except (Conflict, usb_operations.Interrupted) as exc:
        print(json.dumps({"error": str(exc), "status": 409}, ensure_ascii=False))
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"PelicanNAS control: {exc}", file=sys.stderr)
        print(json.dumps({"error": "Der Systemdienst konnte die Aktion nicht abschließen.", "status": 503}))


if __name__ == "__main__":
    main()
