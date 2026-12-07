"""Persistent job definitions and a single FIFO for manual and automatic transfers."""

import errno
import fcntl
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import cloud
import transfer
import transfer_report
import usb
import usb_operations
from nas_common import Conflict, command, load, locked, save

DIRECTORY = Path("/etc/pelicannas/transfer-jobs")
RUNTIME = Path("/run/pelican-transfer")
ZONE = ZoneInfo("Europe/Berlin")
MAX_JOBS = 32
MAX_QUEUE = 64
BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def state():
    data = load(DIRECTORY / "state.json",
                {"jobs": {}, "last": {}, "queue": [], "active": None, "latest": None, "calendar": {}, "boot": BOOT})
    data.setdefault("paused", {})
    return data


def store(value):
    save(DIRECTORY / "state.json", value)


@contextmanager
def lock_state():
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (RUNTIME / "state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def current():
    data = state()
    run = None
    if data["boot"] != BOOT:
        run = data["active"] or (data["queue"][0] if data["queue"] else None)
        if run:
            run = {**run, "state": "interrupted", "error": "Das NAS wurde während des Auftrags neu gestartet."}
    if run is None:
        if data["active"]:
            run = active_status(data)
        elif data["queue"]:
            run = data["queue"][0]
        else:
            run = next(reversed(data["paused"].values()), data["latest"])
    if run and data.get("manualReport"):
        return {**run, "manualReport": data["manualReport"]}
    return run


def active_status(data):
    run = with_live_progress(data["active"])
    requested = data.get("requested", {})
    if requested.get("id") == run["id"]:
        return {**run, "requested": requested["action"]}
    return run


def with_live_progress(run):
    observed = load(RUNTIME / "progress.json", None)
    if observed and (observed["id"], observed["completed"]) == (run["id"], run["completed"]):
        return {**run, "progress": observed["progress"]}
    return run


def touches(job, volume):
    return volume in (job["sourceVolume"], job["targetVolume"])


def busy(volume, *, queued=False):
    data = state()
    return data["boot"] == BOOT and (
        bool(data["active"] and touches(data["active"], volume))
        or queued and any(touches(job, volume) for job in data["queue"]))


def check_dependency(volume):
    data = state()
    if any(touches(job, volume) for job in data["jobs"].values()):
        raise Conflict("Dieser Speicher wird in gespeicherten Transferjobs verwendet. Ändere oder lösche diese Jobs zuerst.")
    if busy(volume, queued=True):
        raise Conflict("Für diesen Speicher steht noch ein Transfer an.")
    if any(touches(job, volume) for job in data["paused"].values()):
        raise Conflict("Für diesen Speicher gibt es einen pausierten Transfer.")


def result(data, run, state, error=None):
    run.update(state=state, finished=int(time.time()))
    if run["savedJob"]:
        data["last"][run["savedJob"]] = run
    elif run.get("hashReport"):
        data["manualReport"] = run["id"]
    data["latest"] = run
    if error:
        run["error"] = error


def recover_boot(data):
    if data["boot"] == BOOT:
        return False
    interrupted = ([data["active"]] if data["active"] else []) + data["queue"]
    for run in interrupted:
        if run.get("canControl"):
            run.update(state="paused", resume=True)
            data["paused"][run["id"]] = run
        else:
            result(data, run, "interrupted", "Das NAS wurde vor Abschluss des Auftrags neu gestartet.")
    data.update(boot=BOOT, active=None, queue=[], requested={})
    return bool(interrupted)


def make_run(fields, trigger, *, identity=None, label=None):
    run = {**fields, "id": secrets.token_hex(8), "state": "queued", "trigger": trigger, "savedJob": identity,
           "label": label, "completed": 0, "missing": 0, "skipped": 0, "submitted": int(time.time())}
    if is_onedrive_copy(run):
        run["canControl"] = True
    if identity and fields["mode"] in ("copy", "move") and not transfer.reconcile_mode(fields):
        stamp = datetime.now(ZONE).strftime("%Y-%m-%d_%H-%M-%S")
        run["dated"] = f"{stamp}_{run['id']}"
    return run


def is_onedrive_copy(run):
    return (run["mode"] == "copy" and not transfer.reconcile_mode(run) and run["targetVolume"] == "sata"
            and cloud.is_cloud(run["sourceVolume"])
            and cloud.registry().get(run["sourceVolume"], {}).get("provider") == "onedrive")


def remove_partial(run):
    stage = transfer.STAGING_PREFIX + run["id"]
    with ExitStack() as stack:
        target, mount = stack.enter_context(transfer.location(run["targetVolume"], run["target"]))
        if run.get("dated"):
            if transfer.entry_info(target, run["dated"]) is None:
                return
            target = stack.enter_context(transfer.directory(target, run["dated"], mount))
        info = transfer.entry_info(target, stage)
        if info is None:
            return
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Conflict("Der Zwischenordner konnte nicht sicher entfernt werden.")
        with transfer.directory(target, stage, mount):
            shutil.rmtree(stage, dir_fd=target)


def control_run(action, identity, confirmed=False):
    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{16}", identity):
        raise ValueError("Ungültige Transferkennung.")
    if action == "cancel" and not confirmed:
        raise ValueError("Bitte das Abbrechen bestätigen.")
    with lock_state():
        data = state()
        recover_boot(data)
        active = data["active"]
        paused = data["paused"].get(identity)
        queued = next((run for run in data["queue"] if run["id"] == identity), None)
        run = active if active and active["id"] == identity else paused or queued
        if not run or not run.get("canControl"):
            raise Conflict("Der Transfer kann derzeit nicht gesteuert werden.")
        if action == "resume" and paused:
            if len(data["queue"]) >= MAX_QUEUE:
                raise Conflict("Die Warteschlange für Ordnertransfers ist voll.")
            del data["paused"][identity]
            run.update(state="queued", resume=True)
            data["queue"].insert(0, run)
        elif action in ("pause", "cancel") and run is active:
            data["requested"] = {"id": identity, "action": action}
            run = {**with_live_progress(run), "requested": action}
        elif action == "pause" and queued:
            data["queue"].remove(run)
            run.update(state="paused", resume=True)
            data["paused"][identity] = run
        elif action == "cancel" and (paused or queued):
            if run.get("resume") and run.get("started"):
                remove_partial(run)
            if paused:
                del data["paused"][identity]
            else:
                data["queue"].remove(run)
            result(data, run, "cancelled")
        else:
            raise Conflict("Die gewünschte Aktion passt nicht zum aktuellen Transferstatus.")
        store(data)
    if action == "resume":
        kick()
    return run


def kick():
    try:
        command("systemctl", "start", "--no-block", transfer.UNIT, timeout=10)
    except (OSError, subprocess.SubprocessError):
        # The minute timer retries even if systemd is temporarily unreachable.
        print("PelicanNAS-Ordnertransfer: Der Kopierdienst konnte noch nicht gestartet werden.", file=sys.stderr)


def submit(fields):
    with lock_state():
        data = state()
        recover_boot(data)
        decision = fields.get("resolution")
        if decision and any(
            run and run.get("resolution", {}).get("id") == decision["id"]
            for run in (data["active"], *data["queue"])
        ):
            raise Conflict("Für diesen Konflikt wartet bereits eine Entscheidung.")
        if len(data["queue"]) >= MAX_QUEUE:
            raise Conflict("Die Warteschlange für Ordnertransfers ist voll.")
        run = make_run(fields, "manual")
        data["queue"].append(run)
        store(data)
    kick()
    return run


def submit_resolution(fields):
    import transfer_conflicts

    if fields.get("confirmed") is not True:
        raise ValueError("Bitte die Konfliktentscheidung bestätigen.")
    conflict = transfer_conflicts.lookup(fields.get("id"), fields.get("revision"))
    choice = fields.get("choice")
    if choice not in conflict["choices"]:
        raise ValueError("Diese Konfliktentscheidung ist nicht verfügbar.")
    job = transfer.definition(conflict["job"], confirmed=False)
    job["resolution"] = {"id": conflict["id"], "revision": conflict["revision"], "choice": choice}
    return submit(job)


def job_status(data=None):
    if data is None:
        data = state()
    jobs = []
    for identity, definition in data["jobs"].items():
        pending = data["active"] if data["active"] and data["active"]["savedJob"] == identity else next(
            (run for run in [*data["queue"], *data["paused"].values()] if run["savedJob"] == identity), None)
        if pending and data["boot"] != BOOT:
            pending = {**pending, "state": "interrupted", "error": "Das NAS wurde neu gestartet."}
        elif pending and pending["state"] == "running":
            pending = active_status(data)
        jobs.append({"id": identity, **definition, "pending": pending, "last": data["last"].get(identity)})
    return {"jobs": jobs}


def schedule_fields(fields, selected):
    label = cloud.text(fields.get("label"), "Der Jobname", 80).strip()
    if not label:
        raise ValueError("Bitte einen Jobnamen eingeben.")
    enabled, on_usb, frequency = fields.get("enabled"), fields.get("onUsb"), fields.get("frequency")
    frequencies = ("none", "daily", "weekly", "minutely") if transfer.reconcile_mode(selected) else ("none", "daily", "weekly")
    if type(enabled) is not bool or type(on_usb) is not bool or frequency not in frequencies:
        raise ValueError("Ungültige Automatik-Einstellung.")
    clock, weekday = fields.get("time"), fields.get("weekday")
    if frequency in ("daily", "weekly") and (not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock)):
        raise ValueError("Bitte eine gültige Uhrzeit eingeben.")
    if frequency == "weekly" and (type(weekday) is not int or not 0 <= weekday <= 6):
        raise ValueError("Bitte einen Wochentag auswählen.")
    if frequency == "none" and not on_usb:
        raise ValueError("Bitte einen Zeitplan oder den USB-Anschluss als Auslöser auswählen.")
    if on_usb and not any(transfer.usb_volume(selected[key]) for key in ("sourceVolume", "targetVolume")):
        raise ValueError("Für den Anschluss-Auslöser muss ein USB-Volume beteiligt sein.")
    return {"label": label, "enabled": enabled, "onUsb": on_usb, "frequency": frequency,
            "time": clock if frequency in ("daily", "weekly") else None, "weekday": weekday if frequency == "weekly" else None}


def make_saved_run(identity, job, trigger):
    fields = {key: job[key] for key in ("sourceVolume", "targetVolume", "mode", "source", "target", "folders")}
    for key in ("verify", "copyStrategy", "conflictPolicy"):
        if key in job:
            fields[key] = job[key]
    return make_run(fields, trigger, identity=identity, label=job["label"])


def pending_job(data, identity):
    active = data["active"]
    return (active is not None and active["savedJob"] == identity
            or any(run["savedJob"] == identity for run in [*data["queue"], *data["paused"].values()]))


def change(fields):
    action = fields.get("action")
    identity = fields.get("id")
    if identity is not None and (not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{24}", identity)):
        raise ValueError("Ungültige Jobkennung.")
    with lock_state():
        data = state()
        recover_boot(data)
        old = data["jobs"].get(identity)
        if identity and not old:
            raise Conflict("Der Transferjob wurde inzwischen entfernt.")
        if action == "save":
            selected = transfer.definition(fields, confirmed=False)
            if old and selected["mode"] == "move" and "verify" in old:
                selected.setdefault("verify", old["verify"])
            changed = not old or any(old.get(key) != selected.get(key) for key in (
                "mode", "source", "target", "sourceVolume", "targetVolume", "folders", "copyStrategy", "conflictPolicy"
            )) or bool(old.get("verify")) != bool(selected.get("verify"))
            if transfer.needs_confirmation(selected) and changed and fields.get("confirmed") is not True:
                raise ValueError("Bitte die automatische Transferaktion mit Löschungen bestätigen.")
            if identity and changed and pending_job(data, identity):
                raise Conflict("Warte mit der Änderung, bis der laufende Auftrag beendet ist.")
            if not old and len(data["jobs"]) >= MAX_JOBS:
                raise Conflict("Es können höchstens 32 automatische Jobs eingerichtet werden.")
            settings = schedule_fields(fields, selected)
            data["jobs"][identity or secrets.token_hex(12)] = {**selected, **settings}
        elif action == "toggle" and old and type(fields.get("enabled")) is bool:
            old["enabled"] = fields["enabled"]
            if not old["enabled"]:
                data["queue"] = [run for run in data["queue"]
                                 if run["savedJob"] != identity or run["trigger"] == "manual"]
        elif action == "remove" and old:
            if pending_job(data, identity):
                raise Conflict("Warte mit dem Entfernen, bis der laufende Auftrag beendet ist.")
            del data["jobs"][identity]
            data["calendar"].pop(identity, None)
            data["last"].pop(identity, None)
        elif action == "run" and old:
            if pending_job(data, identity):
                raise Conflict("Dieser Transferjob wartet bereits oder läuft.")
            if len(data["queue"]) >= MAX_QUEUE:
                raise Conflict("Die Warteschlange für Ordnertransfers ist voll.")
            data["queue"].append(make_saved_run(identity, old, "manual"))
        else:
            raise ValueError("Unbekannte Aktion für Transferjobs.")
        store(data)
    if action == "run":
        kick()
    return job_status(data)


def uses_usb(job):
    return any(transfer.usb_volume(job[key]) for key in ("sourceVolume", "targetVolume"))


def cancel_usb_waiting():
    with lock_state():
        data = state()
        changed = recover_boot(data)
        for run in data["queue"][:]:
            if uses_usb(run):
                data["queue"].remove(run)
                result(data, run, "cancelled")
                changed = True
        for identity, run in list(data["paused"].items()):
            if uses_usb(run):
                del data["paused"][identity]
                result(data, run, "cancelled")
                changed = True
        if changed:
            store(data)


def mounted_usb(job):
    return all(not transfer.usb_volume(volume) or usb.mountpoint(volume)
               for volume in (job["sourceVolume"], job["targetVolume"]))


def enqueue_automatic(data, identity, job, trigger):
    if pending_job(data, identity):
        return
    run = make_saved_run(identity, job, trigger)
    if uses_usb(job) and usb_operations.ejecting():
        result(data, run, "cancelled")
    elif not mounted_usb(job):
        result(data, run, "skipped", "Ein USB-Volume ist nicht eingebunden.")
    elif len(data["queue"]) >= MAX_QUEUE:
        result(data, run, "skipped", "Die Warteschlange für Ordnertransfers ist voll.")
    else:
        data["queue"].append(run)


def tick(now=None):
    now = datetime.now(ZONE) if now is None else now
    clock = now.strftime("%H:%M")
    occurrence = now.strftime("%Y-%m-%d %H:%M")
    with lock_state():
        data = state()
        changed = recover_boot(data)
        for identity, job in data["jobs"].items():
            if (not job["enabled"] or job["frequency"] == "none"
                    or job["frequency"] != "minutely" and job["time"] != clock
                    or job["frequency"] == "weekly" and job["weekday"] != now.weekday()
                    or data["calendar"].get(identity) == occurrence):
                continue
            data["calendar"][identity] = occurrence
            enqueue_automatic(data, identity, job, "schedule")
            changed = True
        if changed:
            store(data)
    if data["queue"] or data["active"]:
        kick()


def usb_attached(volumes):
    if not volumes:
        return
    with lock_state():
        data = state()
        changed = recover_boot(data)
        for identity, job in data["jobs"].items():
            if job["enabled"] and job["onUsb"] and any(touches(job, volume) for volume in volumes):
                if mounted_usb(job):
                    enqueue_automatic(data, identity, job, "usb")
                    changed = True
        if changed:
            store(data)
    if data["queue"]:
        kick()


def prepare(run):
    for volume in (run["sourceVolume"], run["targetVolume"]):
        if cloud.is_cloud(volume):
            cloud.Remote(volume).raw_list(())
        else:
            with transfer.volume_root(volume):
                pass


def progress(run):
    with lock_state():
        data = state()
        requested = data.get("requested", {})
        if requested.get("id") == run["id"]:
            raise transfer.TransferControl(requested["action"])
        active = data["active"]
        if (active and (active["id"], active["completed"]) == (run["id"], run["completed"])
                and "progress" in run):
            save(RUNTIME / "progress.json", {"id": run["id"], "completed": run["completed"],
                                             "progress": run["progress"]})
            return
        data["active"] = run
        store(data)


def execute_run(run):
    with ExitStack() as stack:
        report = None
        finish, error = "done", None
        try:
            # Let any file mutation that started before this run finish before opening the volumes.
            with locked(wait=True):
                pass
            if run["trigger"] != "manual":
                try:
                    prepare(run)
                except (Conflict, OSError, subprocess.SubprocessError) as exc:
                    return "skipped", str(exc) if isinstance(exc, Conflict) else "Ein Speicher ist nicht verfügbar."
            if run.get("verify"):
                report = stack.enter_context(transfer_report.create(run))
                transfer.execute(run, progress, report)
            else:
                transfer.execute(run, progress)
            if run["missing"] == len(run["folders"]):
                message = ("Keiner der ausgewählten Ordner ist auf einem der Speicher vorhanden."
                           if run["mode"] == "bisync" else "Keiner der ausgewählten Quellordner ist vorhanden.")
                finish, error = "skipped", message
        except transfer.TransferControl as exc:
            if run["completed"] == len(run["folders"]):
                finish = "done"
            elif str(exc) == "pause":
                finish = "paused"
            else:
                finish = "cancelled"
                if run.get("resume"):
                    try:
                        remove_partial(run)
                    except (Conflict, OSError):
                        finish, error = "failed", "Der Zwischenordner konnte nicht sicher entfernt werden."
        except usb_operations.Interrupted:
            finish = "cancelled"
        except (Conflict, OSError, subprocess.SubprocessError, EOFError, RecursionError, ValueError) as exc:
            finish = "conflict" if run.get("conflicts") else "failed"
            if isinstance(exc, (Conflict, EOFError, ValueError)):
                error = str(exc)
            elif isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
                error = "Ein Speicher hat nicht genug freien Platz."
            else:
                error = "Der Transferdienst konnte den Ordner nicht übertragen."
            print("PelicanNAS-Ordnertransfer:", error, file=sys.stderr)
        if report is not None:
            report.record({"state": finish, "completedFolders": run["completed"], "error": error})
            report.sync()
        return finish, error


def worker():
    with lock_state():
        data = state()
        changed = recover_boot(data)
        if data["active"]:
            run = with_live_progress(data["active"])
            if run.get("canControl"):
                run.update(state="paused", resume=True)
                data["paused"][run["id"]] = run
            else:
                result(data, run, "interrupted", "Der Kopierdienst wurde unterbrochen.")
            data["active"] = None
            data["requested"] = {}
            changed = True
        if changed:
            store(data)
    while True:
        with lock_state():
            data = state()
            if not data["queue"]:
                return
            run = data["queue"].pop(0)
            run.update(state="running")
            run.setdefault("started", int(time.time()))
            data["requested"] = {}
            data["active"] = run
            store(data)
        try:
            with usb_operations.operation() if uses_usb(run) else nullcontext():
                finish, error = execute_run(run)
        except (usb_operations.Ejecting, usb_operations.Interrupted):
            finish, error = "cancelled", None
        except OSError:
            finish, error = "failed", "Der Hashbericht konnte nicht gespeichert werden."
        with lock_state():
            data = state()
            if finish == "paused":
                run.update(state="paused", resume=True)
                data["paused"][run["id"]] = run
            else:
                result(data, run, finish, error)
            data["active"] = None
            data["requested"] = {}
            store(data)
            try:
                transfer_report.prune(data)
            except OSError as exc:
                print("PelicanNAS-Ordnertransfer: Hashberichte konnten nicht aufgeräumt werden.", exc, file=sys.stderr)
            (RUNTIME / "progress.json").unlink(missing_ok=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "tick":
        tick()
    else:
        worker()
