"""Safe inspection, retention and asynchronous restoration of Btrfs snapshots.

This module is called by the privileged PelicanNAS control service.  The web
process never gets direct access to these functions.  Restores are queued for
``pelican-snapshot-restore@.service`` so a large snapshot cannot be cut off by
the short control-socket request timeout.
"""

from __future__ import annotations

import copy
import fcntl
import itertools
import json
import os
import re
import secrets
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from nas_common import Conflict, atomic_write, command, load, output, save


DATA = Path("/srv/pelican/data")
REPLICA = Path("/srv/pelican/replica")
SOURCE_SNAPSHOTS = DATA / "snapshots"
REPLICA_SNAPSHOTS = REPLICA / "snapshots"
RECOVERED = DATA / "recovered"
CONFIG = Path("/etc/pelicannas/snapshots.json")
JOB_ROOT = Path("/var/lib/pelicannas/snapshot-jobs")
REPLICATION_LOCK = Path("/run/pelican-replication.lock")
GENERATION = re.compile(r"pelican-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}\Z")
JOB_ID = re.compile(r"[a-f0-9]{16}\Z")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
DEFAULT_CONFIG = {"enabled": False, "keep": 30}


def _read_storage_uuid(role: str) -> tuple[str, str]:
    values = (Path("/etc/pelicannas/storage") / role).read_text().split()
    if len(values) != 2:
        raise Conflict(f"Die Speicherkennung für {role} ist ungültig.")
    return values[0], values[1]


def _mounted(path: Path, role: str) -> bool:
    try:
        _, uuid = _read_storage_uuid(role)
    except (OSError, Conflict):
        return False
    return output("findmnt", "-nro", "FSTYPE,UUID", "--mountpoint", str(path), check=False) == f"btrfs {uuid}"


def _mount_state() -> dict[str, bool]:
    return {"data": _mounted(DATA, "data"), "replica": _mounted(REPLICA, "replica")}


def _valid_name(name: Any) -> str:
    if not isinstance(name, str) or not GENERATION.fullmatch(name):
        raise ValueError("Ungültiger Wiederherstellungspunkt.")
    return name


def _safe_snapshot(root: Path, name: str) -> Path:
    _valid_name(name)
    path = root / name
    if path.parent != root or path.is_symlink() or not path.is_dir():
        raise Conflict("Der Wiederherstellungspunkt ist nicht sicher zugreifbar.")
    return path


def _read_only(path: Path) -> bool:
    try:
        return output("btrfs", "property", "get", "-ts", str(path), "ro", check=False) == "ro=true"
    except OSError:
        return False


def _subvolume_fields(path: Path) -> dict[str, str]:
    try:
        result = output("btrfs", "subvolume", "show", str(path), check=False)
    except OSError:
        return {}
    fields: dict[str, str] = {}
    for line in result.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip()
    return fields


def _storage_subvolume_uuid() -> str:
    fields = _subvolume_fields(DATA / "storage")
    value = fields.get("UUID", "")
    if not value:
        raise Conflict("Das Daten-Subvolume ist nicht verfügbar.")
    return value


def _pending_generation() -> str | None:
    marker = REPLICA_SNAPSHOTS / ".pelican-in-progress"
    try:
        if marker.is_symlink() or not marker.is_file():
            return None
        value = marker.read_text().splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    return value if GENERATION.fullmatch(value) else None


def _pending_present() -> bool:
    marker = REPLICA_SNAPSHOTS / ".pelican-in-progress"
    try:
        return marker.exists() or marker.is_symlink()
    except OSError:
        return True


def _source_valid(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink() or not _read_only(path):
        return False
    fields = _subvolume_fields(path)
    try:
        parent_uuid = _storage_subvolume_uuid()
    except Conflict:
        return False
    return bool(UUID.fullmatch(fields.get("UUID", "")) and fields.get("Parent UUID") == parent_uuid)


def _replica_valid(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink() or not _read_only(path):
        return False
    received_uuid = _subvolume_fields(path).get("Received UUID", "")
    return bool(UUID.fullmatch(received_uuid))


def _confirmed(name: str) -> bool:
    """Return true only for the source/receive pair used as a send anchor."""

    source = _safe_snapshot(SOURCE_SNAPSHOTS, name)
    received = _safe_snapshot(REPLICA_SNAPSHOTS, name)
    if not _source_valid(source) or not _replica_valid(received):
        return False
    source_fields = _subvolume_fields(source)
    replica_fields = _subvolume_fields(received)
    source_uuid = source_fields.get("UUID", "")
    try:
        parent_uuid = _storage_subvolume_uuid()
    except Conflict:
        return False
    return bool(
        source_uuid
        and source_fields.get("Parent UUID") == parent_uuid
        and replica_fields.get("Received UUID") == source_uuid
    )


def generation_timestamp(name: str) -> str | None:
    match = re.match(r"pelican-(\d{8})T(\d{6})Z-[a-f0-9]{8}\Z", name)
    if not match:
        return None
    try:
        parsed = datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return parsed.isoformat(timespec="seconds").replace("+00:00", "Z")


def _names(root: Path) -> set[str]:
    try:
        return {
            entry.name for entry in root.iterdir()
            if GENERATION.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink()
        }
    except FileNotFoundError:
        return set()


def _valid_names(root: Path, replica: bool) -> set[str]:
    result = set()
    for name in _names(root):
        path = root / name
        if (replica and _replica_valid(path)) or (not replica and _source_valid(path)):
            result.add(name)
    return result


def _snapshot_entries() -> list[dict[str, Any]]:
    state = _mount_state()
    source_names = _valid_names(SOURCE_SNAPSHOTS, False) if state["data"] else set()
    replica_names = _valid_names(REPLICA_SNAPSHOTS, True) if state["replica"] else set()
    pending = _pending_generation() if state["replica"] else None
    if pending:
        replica_names.discard(pending)
    entries = []
    for name in sorted(source_names | replica_names, reverse=True):
        source_present = name in source_names
        replica_present = name in replica_names
        confirmed = False
        if source_present and replica_present:
            try:
                confirmed = _confirmed(name)
            except (Conflict, OSError):
                confirmed = False
        entries.append({
            "name": name,
            "createdAt": generation_timestamp(name),
            "source": source_present,
            "replica": replica_present,
            "confirmed": confirmed,
            "restorable": source_present or replica_present,
            "restoreSource": "data" if source_present else "replica" if replica_present else None,
        })
    return entries


def _config() -> dict[str, Any]:
    value = load(CONFIG, DEFAULT_CONFIG)
    if not isinstance(value, dict):
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        enabled = value["enabled"] is True
        keep = int(value["keep"])
    except (KeyError, TypeError, ValueError):
        return copy.deepcopy(DEFAULT_CONFIG)
    return {"enabled": enabled, "keep": max(1, min(3650, keep))}


def _job_files() -> Iterator[Path]:
    try:
        entries = JOB_ROOT.iterdir()
    except OSError:
        return iter(())
    return (entry for entry in entries if JOB_ID.fullmatch(entry.name) and entry.is_file() and not entry.is_symlink())


def _jobs() -> list[dict[str, Any]]:
    jobs = []
    for path in _job_files():
        try:
            item = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(item, dict) and JOB_ID.fullmatch(str(item.get("id", path.name))):
            item["id"] = path.name
            jobs.append(item)
    jobs.sort(key=lambda item: item.get("createdAt", ""), reverse=True)
    return jobs


def _active_generations() -> set[str]:
    return {
        str(job["generation"])
        for job in _jobs()
        if job.get("state") in {"queued", "running"} and GENERATION.fullmatch(str(job.get("generation", "")))
        and ("copy" not in job or copy_job(job["id"])["state"] in {"queued", "running"})
    }


def status(include_snapshots: bool = False) -> dict[str, Any]:
    mounts = _mount_state()
    return {
        "mounts": mounts,
        "config": _config(),
        # Listing Btrfs subvolumes can wake a sleeping SATA disk.  The normal
        # dashboard poll therefore returns only eMMC-backed configuration and
        # queued job receipts.  The UI explicitly requests a listing when the
        # user opens the snapshot browser.
        "snapshots": _snapshot_entries() if include_snapshots else [],
        "loaded": include_snapshots,
        "jobs": _jobs()[:24],
        "restoresPath": str(RECOVERED),
    }


def list_snapshots() -> dict[str, Any]:
    with replication_shared():
        return status(include_snapshots=True)


def _safe_relative(root: Path, relative: Any) -> Path:
    if relative is None:
        relative = ""
    if not isinstance(relative, str) or len(relative) > 1024 or "\x00" in relative or relative.startswith("/"):
        raise ValueError("Ungültiger Pfad.")
    parts = relative.split("/") if relative else []
    if any(not part or part in {".", ".."} for part in parts):
        raise ValueError("Der Pfad darf keine Traversierung enthalten.")
    current = root
    for part in parts:
        current = current / part
        try:
            if current.is_symlink():
                raise Conflict("Symlinks werden nicht durchlaufen.")
        except OSError as exc:
            raise Conflict("Der Pfad ist nicht zugreifbar.") from exc
    if not current.exists() or not current.is_dir():
        raise ValueError("Der Pfad ist kein Verzeichnis.")
    return current


def version_candidates() -> tuple[list[str], dict[str, bool]]:
    mounts = _mount_state()
    names = _names(SOURCE_SNAPSHOTS) if mounts["data"] else set()
    if mounts["replica"]:
        names |= _names(REPLICA_SNAPSHOTS) - {_pending_generation()}
    return sorted(names, reverse=True), mounts


def snapshot_root(name: str, mounts: dict[str, bool] | None = None) -> tuple[Path, str]:
    """Choose a complete read-only copy, preferring SATA 1."""

    _valid_name(name)
    data_mounted = mounts["data"] if mounts is not None else _mounted(DATA, "data")
    if data_mounted:
        candidate = SOURCE_SNAPSHOTS / name
        if _source_valid(candidate):
            return candidate, "data"
    replica_mounted = mounts["replica"] if mounts is not None else _mounted(REPLICA, "replica")
    if replica_mounted:
        if _pending_generation() == name:
            raise Conflict("Dieser Wiederherstellungspunkt wird noch empfangen.")
        candidate = REPLICA_SNAPSHOTS / name
        if _replica_valid(candidate):
            return candidate, "replica"
    raise Conflict("Für diesen Wiederherstellungspunkt ist keine vollständige schreibgeschützte Kopie verfügbar.")


def browse(fields: dict[str, Any]) -> dict[str, Any]:
    name = _valid_name(fields.get("generation"))
    try:
        limit = int(fields.get("limit", 200))
        offset = int(fields.get("offset", 0))
    except (TypeError, ValueError):
        raise ValueError("Ungültige Seitengröße.") from None
    if not 1 <= limit <= 200 or not 0 <= offset <= 100000:
        raise ValueError("Die Seitengröße muss zwischen 1 und 200 liegen.")
    with replication_shared():
        snapshot, source = snapshot_root(name)
        directory = _safe_relative(snapshot, fields.get("path"))
        children = sorted(directory.iterdir(), key=lambda item: (item.is_dir(), item.name.casefold(), item.name), reverse=True)
        page = list(itertools.islice(children, offset, offset + limit + 1))
        has_more = len(page) > limit
        page = page[:limit]
        entries: list[dict[str, Any]] = []
        for entry in page:
            try:
                is_link = entry.is_symlink()
                stat = entry.lstat()
            except OSError:
                continue
            if is_link:
                entries.append({"name": entry.name, "type": "symlink", "accessible": False})
                continue
            entries.append({
                "name": entry.name,
                "type": "directory" if entry.is_dir() else "file",
                "accessible": True,
                "size": stat.st_size if entry.is_file() else None,
            })
        relative = directory.relative_to(snapshot).as_posix()
        return {
            "generation": name,
            "source": source,
            "path": "" if relative == "." else relative,
            "entries": entries,
            "nextOffset": offset + limit if has_more else None,
        }


@contextmanager
def _replication_locked(wait: bool = False) -> Iterator[None]:
    REPLICATION_LOCK.parent.mkdir(mode=0o755, exist_ok=True)
    with REPLICATION_LOCK.open("a") as lock:
        flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(lock, flags)
        except BlockingIOError:
            raise Conflict("Replikation oder Wiederherstellung läuft bereits.") from None
        yield


@contextmanager
def replication_shared(*, wait: bool = False) -> Iterator[None]:
    REPLICATION_LOCK.parent.mkdir(mode=0o755, exist_ok=True)
    with REPLICATION_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH if wait else fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Conflict("Replikation oder Wiederherstellung läuft bereits.") from None
        yield


def _job_path(job_id: str) -> Path:
    if not JOB_ID.fullmatch(job_id):
        raise ValueError("Ungültige Wiederherstellungskennung.")
    return JOB_ROOT / job_id


def _write_job(job: dict[str, Any]) -> None:
    JOB_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    JOB_ROOT.chmod(0o700)
    atomic_write(_job_path(str(job["id"])), json.dumps(job, ensure_ascii=False, sort_keys=True) + "\n", 0o600)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def copy_job(job_id: Any) -> dict[str, Any]:
    if not isinstance(job_id, str):
        raise ValueError("Ungültige Wiederherstellungskennung.")
    try:
        job = json.loads(_job_path(job_id).read_text())
    except FileNotFoundError:
        raise Conflict("Der Wiederherstellungsauftrag ist nicht mehr verfügbar.") from None
    if "copy" not in job:
        raise Conflict("Der Wiederherstellungsauftrag ist nicht mehr verfügbar.")
    if job["state"] in {"queued", "running"}:
        unit = f"pelican-snapshot-restore@{job_id}.service"
        result = output("systemctl", "show", "-p", "ActiveState,Job", unit, check=False)
        properties = dict(line.split("=", 1) for line in result.splitlines() if "=" in line)
        if properties.get("ActiveState") in {"failed", "inactive"} and not properties.get("Job", "").strip("0"):
            job = json.loads(_job_path(job_id).read_text())
            if job["state"] in {"queued", "running"}:
                job.update(state="failed", error="Die Wiederherstellung wurde unterbrochen.")
    return job


def enqueue_restore(generation: str, *, copy_path: str | None = None,
                    replace_version: tuple[int, ...] | None = None) -> dict[str, Any]:
    with replication_shared():
        _, origin = snapshot_root(generation)
        job = {
            "id": secrets.token_hex(8),
            "generation": generation,
            "origin": origin,
            "state": "queued",
            "createdAt": _now(),
        }
        if copy_path is not None:
            job["copy"] = copy_path
            if replace_version is not None:
                job["replaceVersion"] = replace_version
        _write_job(job)
    try:
        command("systemctl", "start", "--no-block", f"pelican-snapshot-restore@{job['id']}.service", timeout=15)
    except subprocess.SubprocessError as exc:
        job.update({"state": "failed", "finishedAt": _now(), "error": "Der Wiederherstellungsdienst konnte nicht gestartet werden."})
        _write_job(job)
        raise Conflict("Der Wiederherstellungsdienst konnte nicht gestartet werden.") from exc
    return job


def _receive_to_target(source: Path, target: Path, job_id: str) -> None:
    """Copy a received SATA-2 subvolume into a new SATA-1 subvolume.

    ``btrfs receive`` creates the sender's basename below its destination.  A
    private staging directory lets us rename that fresh subvolume to the
    collision-resistant recovery name only after the stream completed.
    """

    staging = RECOVERED / f".incoming-{job_id}"
    if staging.exists() or staging.is_symlink():
        raise Conflict("Das temporäre Wiederherstellungsziel existiert bereits.")
    staging.mkdir(mode=0o700)
    sender = receiver = None
    received = staging / source.name
    try:
        environment = dict(os.environ, LC_ALL="C", TZ="UTC", SYSTEMD_COLORS="0")
        sender = subprocess.Popen(
            ["btrfs", "send", str(source)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
        receiver = subprocess.Popen(
            ["btrfs", "receive", str(staging)],
            stdin=sender.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
        if sender.stdout is not None:
            sender.stdout.close()
        try:
            receiver_out, receiver_err = receiver.communicate(timeout=24 * 60 * 60)
            sender_out, sender_err = sender.communicate(timeout=10)
            sender_rc = sender.returncode
        except subprocess.TimeoutExpired as exc:
            receiver.kill()
            receiver.communicate()
            sender.kill()
            sender.communicate()
            raise Conflict("Die Wiederherstellung hat das Zeitlimit überschritten.") from exc
        if sender_rc != 0 or receiver.returncode != 0:
            raise Conflict("Die Wiederherstellung von SATA 2 konnte nicht abgeschlossen werden.")
        if not received.is_dir() or received.is_symlink():
            raise Conflict("Der empfangene Snapshot ist nicht sicher zugreifbar.")
        # A received read-only subvolume cannot be renamed with mv on this
        # kernel.  Create a writable COW snapshot at the final, unique target
        # and remove the receive staging subvolume afterwards.
        command("btrfs", "subvolume", "snapshot", str(received), str(target), timeout=600)
    finally:
        if sender is not None and sender.poll() is None:
            sender.kill()
            sender.communicate()
        if receiver is not None and receiver.poll() is None:
            receiver.kill()
            receiver.communicate()
        if received.exists() and not received.is_symlink():
            command("btrfs", "subvolume", "delete", "--", str(received), check=False, timeout=120)
        try:
            staging.rmdir()
        except OSError:
            pass


def _restore_worker(job_id: str) -> None:
    path = _job_path(job_id)
    try:
        job = json.loads(path.read_text())
        generation = _valid_name(job.get("generation"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise Conflict("Der Wiederherstellungsauftrag ist ungültig.") from exc
    if job.get("state") not in {"queued", "running"}:
        return
    job.update({"state": "running", "startedAt": _now()})
    _write_job(job)
    try:
        if "copy" in job:
            from file_manager import restore_snapshot_copy

            job.update(restore_snapshot_copy(generation, job["copy"], job_id, job.get("replaceVersion")))
        else:
            _restore_subvolume(job, generation, job_id)
        job.update({"state": "done", "finishedAt": _now()})
    except (Conflict, OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        job.update({"state": "failed", "finishedAt": _now(), "error": str(exc)[:240]})
    _write_job(job)
    if job.get("state") == "failed":
        raise Conflict(str(job.get("error", "Wiederherstellung fehlgeschlagen.")))


def _restore_subvolume(job: dict[str, Any], generation: str, job_id: str) -> None:
    with _replication_locked(wait=True):
        if not _mounted(DATA, "data"):
            raise Conflict("Der Datenspeicher ist nicht eingehängt.")
        source, origin = snapshot_root(generation)
        RECOVERED.mkdir(mode=0o750, exist_ok=True)
        if RECOVERED.is_symlink() or RECOVERED.stat().st_uid != 0:
            raise Conflict("Der Wiederherstellungsordner ist nicht sicher.")
        target = RECOVERED / f"{generation}-restore-{job_id[:8]}"
        if target.exists() or target.is_symlink():
            raise Conflict("Das Wiederherstellungsziel existiert bereits.")
        if origin == "data":
            command("btrfs", "subvolume", "snapshot", str(source), str(target), timeout=600)
        else:
            _receive_to_target(source, target, job_id)
        job["target"] = str(target)


def _prune() -> dict[str, Any]:
    settings = _config()
    if settings["enabled"] is not True:
        raise Conflict("Automatische Aufbewahrung ist nicht aktiviert.")
    if settings["keep"] < 1:
        raise Conflict("Mindestens ein Wiederherstellungspunkt muss erhalten bleiben.")
    deleted: list[str] = []
    with _replication_locked():
        # Re-read all inputs after taking the same lock as the replication
        # script.  This prevents deleting an anchor selected before a send
        # completed and refuses a stale/in-progress receive marker.
        if _pending_present():
            raise Conflict("Eine unvollständige Replikation wartet auf Bereinigung.")
        if not all(_mount_state().values()):
            raise Conflict("Beide SATA-Dateisysteme müssen für das Aufräumen eingehängt sein.")
        active = _active_generations()
        paired = [
            item["name"] for item in _snapshot_entries()
            if item["confirmed"] and item["name"] not in active
        ]
        # Entries are newest first.  Keep the newest shared anchor and only
        # remove old, confirmed pairs.  Unpaired snapshots stay untouched for
        # diagnosis.
        candidates = list(reversed(paired[settings["keep"]:]))
        for name in candidates:
            if _pending_present() or name in _active_generations() or not _confirmed(name):
                continue
            source = _safe_snapshot(SOURCE_SNAPSHOTS, name)
            replica = _safe_snapshot(REPLICA_SNAPSHOTS, name)
            # Remove the receive copy first.  If the source deletion fails, the
            # extra replica remains a harmless diagnostic copy.
            command("btrfs", "subvolume", "delete", str(replica), timeout=120)
            command("btrfs", "subvolume", "delete", str(source), timeout=120)
            deleted.append(name)
    return {"deleted": deleted, "kept": settings["keep"]}


def retention_worker() -> dict[str, Any]:
    """Apply opted-in retention after a successful replication run."""

    if not _config()["enabled"]:
        return {"deleted": [], "kept": _config()["keep"], "enabled": False}
    return {**_prune(), "enabled": True}


def change(fields: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(fields, dict):
        raise ValueError("Ungültige Snapshot-Aktion.")
    action = fields.get("action")
    if action in {"retention", "configure"}:
        enabled = fields.get("enabled")
        keep = fields.get("keep")
        if type(enabled) is not bool or type(keep) is not int or not 1 <= keep <= 3650:
            raise ValueError("Die Aufbewahrung braucht eine Anzahl von 1 bis 3650 Snapshots.")
        save(CONFIG, {"enabled": enabled, "keep": keep})
        return status()
    if action == "list":
        return list_snapshots()
    if action == "browse":
        return browse(fields)
    if action == "restore":
        return enqueue_restore(_valid_name(fields.get("generation")))
    if action == "prune":
        if fields.get("confirm") != "PRUNE":
            raise ValueError("Zum Löschen bitte PRUNE bestätigen.")
        result = _prune()
        result["status"] = list_snapshots()
        return result
    raise ValueError("Unbekannte Snapshot-Aktion.")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "worker" and JOB_ID.fullmatch(sys.argv[2]):
        _restore_worker(sys.argv[2])
    elif len(sys.argv) == 2 and sys.argv[1] == "retention-worker":
        print(json.dumps(retention_worker(), ensure_ascii=False))
    else:
        raise SystemExit("Aufruf: snapshots.py worker JOB-ID | retention-worker")
