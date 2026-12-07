"""Browse storage and perform guarded background folder transfers."""

import ctypes
import errno
import fcntl
import hashlib
import heapq
import os
import secrets
import shutil
import stat
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

import cloud
import usb
from access import SATA
from nas_common import Conflict, output
from snapshots import REPLICATION_LOCK

UNIT = "pelican-transfer.service"
STAGING_PREFIX = ".pelican-transfer-"
TRASH_DIRECTORY = ".pelican-trash"
SATA_DATA = Path("/etc/pelicannas/storage/data")
CONFIRMED_MODES = {"move", "bisync"}
PAGE = 50
MAX_FOLDERS = 24
LIBC = ctypes.CDLL(None, use_errno=True)

class TransferControl(Exception):
    """A user requested a pause or cancellation at a transfer checkpoint."""


def internal_name(name):
    normalized = name.casefold()
    return normalized == TRASH_DIRECTORY or normalized.startswith(STAGING_PREFIX)


def folder_name(name):
    if (not isinstance(name, str) or name in {"", ".", ".."} or "/" in name
            or internal_name(name) or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise ValueError("Ungültiger Ordnername.")
    if len(name.encode("utf-8")) > 255:
        raise ValueError("Der Ordnername ist zu lang.")
    return name


def relative_path(path):
    if not isinstance(path, str) or len(path.encode("utf-8")) > 2048:
        raise ValueError("Ungültiger Ordnerpfad.")
    return tuple(map(folder_name, path.split("/"))) if path else ()


def usb_volume(volume):
    return isinstance(volume, str) and any(usb.valid_uuid(fs, volume) for fs in usb.MOUNT_FILESYSTEMS)


def validate_volume(volume):
    if volume == "sata":
        return volume
    if cloud.is_cloud(volume):
        cloud.registered(volume)
    elif usb_volume(volume):
        if volume not in usb.volumes():
            raise Conflict("Das USB-Volume ist nicht mehr registriert.")
    else:
        raise ValueError("Bitte einen Speicher auswählen.")
    return volume


def route(request, *, distinct=True):
    if "sourceVolume" in request or "targetVolume" in request:
        source, target = request.get("sourceVolume"), request.get("targetVolume")
    else:
        direction = request.get("direction")
        volume = request.get("volume")
        if direction not in ("import", "export"):
            raise ValueError("Bitte Import oder Export auswählen.")
        if not usb_volume(volume):
            raise ValueError("Bitte ein USB-Volume auswählen.")
        source, target = (volume, "sata") if direction == "import" else ("sata", volume)
    source = validate_volume(source)
    target = validate_volume(target)
    if distinct and source == target:
        raise ValueError("Quelle und Ziel müssen unterschiedliche Speicher sein.")
    return source, target


def mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}") as info:
        return next(line.split()[1] for line in info if line.startswith("mnt_id:"))


@contextmanager
def opened(path, flags, *, parent=None, mode=0o666):
    fd = os.open(path, flags, mode, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def require_mount(fd, expected):
    if mount_id(fd) != expected:
        raise Conflict("Der Ordner liegt auf einem anderen eingehängten Dateisystem.")


@contextmanager
def volume_root(volume):
    sata = volume == "sata"
    if sata:
        values = SATA_DATA.read_text().split()
        if len(values) != 2:
            raise Conflict("Die Speicherkennung für SATA 1 ist ungültig.")
        root, filesystem, uuid = SATA, "btrfs", values[1]
    else:
        entry = usb.volumes().get(volume)
        if not entry:
            raise Conflict("Das USB-Volume ist nicht registriert.")
        filesystem = entry["filesystem"]
        if filesystem in usb.COMPATIBLE_FILESYSTEMS:
            filesystem, _ = usb.COMPATIBLE_FILESYSTEMS[filesystem]
        root, uuid = usb.ROOT / volume, entry["fsUuid"]
    actual = output("findmnt", "-nro", "ID,FSTYPE,UUID", "--mountpoint", str(root), check=False).split()
    if len(actual) != 3 or actual[1] != filesystem or actual[2].lower() != uuid.lower():
        raise Conflict("SATA 1 ist nicht eingehängt." if sata else "Das USB-Volume ist nicht eingebunden.")
    with opened(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW) as disk:
        require_mount(disk, actual[0])
        if sata:
            with directory(disk, "storage", actual[0]) as data:
                yield data, actual[0]
        else:
            yield disk, actual[0]


@contextmanager
def directory(parent, name, mount):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except (FileNotFoundError, NotADirectoryError):
        raise Conflict(f"Der Ordner „{name}“ ist nicht verfügbar.") from None
    try:
        require_mount(fd, mount)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def location(volume, path):
    with ExitStack() as stack:
        root, mount = stack.enter_context(volume_root(volume))
        for name in relative_path(path):
            root = stack.enter_context(directory(root, name, mount))
        yield root, mount


def child_folders(fd, mount, cursor):
    with os.scandir(fd) as entries:
        for entry in entries:
            if entry.name <= cursor or not entry.is_dir(follow_symlinks=False):
                continue
            try:
                folder_name(entry.name)
                with directory(fd, entry.name, mount):
                    yield entry.name
            except (Conflict, ValueError):
                continue


def status(request):
    if not request:
        import transfer_jobs

        return transfer_jobs.current()
    source, target = route(request, distinct=False)
    side = request.get("side")
    if side not in ("source", "target"):
        raise ValueError("Ungültige Ordnerauswahl.")
    volume = source if side == "source" else target
    cursor = request.get("after", "")
    if cursor:
        folder_name(cursor)
    path = request.get("path", "")
    if cloud.is_cloud(volume):
        remote = cloud.Remote(volume)
        parts = cloud.path_parts(path)
        remote.require_directory(parts)
        names = heapq.nsmallest(PAGE + 1, (name for name, item in remote.entries(parts).items()
                                            if name > cursor and item.get("IsDir") and not cloud.unsupported(item)
                                            and available_name(name)))
    else:
        with location(volume, path) as (fd, mount):
            names = heapq.nsmallest(PAGE + 1, child_folders(fd, mount, cursor))
    return {"folders": names[:PAGE], "next": names[PAGE - 1] if len(names) > PAGE else None}


def available_name(name):
    try:
        folder_name(name)
    except ValueError:
        return False
    return True


def check_eject(volume):
    import transfer_jobs

    if transfer_jobs.busy(volume, queued=True):
        raise Conflict("Warte mit dem Auswerfen, bis der Ordnertransfer beendet ist.")


def entry_info(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def check_targets(target, names, mode):
    for name in names:
        info = entry_info(target, name)
        if info and (mode != "sync" or not stat.S_ISDIR(info.st_mode)):
            raise Conflict(f"„{name}“ existiert bereits im Ziel.")


def new_targets(job, names, exists):
    remaining = []
    for name in names:
        if not exists(name):
            remaining.append(name)
        elif job.get("conflictPolicy") == "skip":
            job.setdefault("skippedFolders", []).append(name)
        else:
            raise Conflict(f"„{name}“ existiert bereits im Ziel.")
    return remaining


def reconcile_mode(job):
    return job["mode"] == "bisync" or job.get("copyStrategy") in ("merge", "mirror")


def needs_confirmation(job):
    return job["mode"] in CONFIRMED_MODES or job.get("copyStrategy") == "mirror"


def require_writable(fd):
    if os.fstatvfs(fd).f_flag & os.ST_RDONLY:
        raise Conflict("Für diese Aktion muss der Datenträger schreibbar eingehängt sein.")


def definition(request, *, confirmed=True):
    source_volume, target_volume = route(request)
    mode, names = request.get("mode"), request.get("folders")
    if mode not in ("copy", "sync", "move", "bisync"):
        raise ValueError("Bitte eine gültige Transferaktion auswählen.")
    if mode == "bisync":
        if cloud.is_cloud(source_volume) == cloud.is_cloud(target_volume):
            raise ValueError("Für den 2-Wege-Sync sind ein lokaler Speicher und ein Cloud-Speicher erforderlich.")
        remote = source_volume if cloud.is_cloud(source_volume) else target_volume
        if cloud.registered(remote)["readOnly"]:
            raise Conflict("Für den 2-Wege-Sync muss die Cloud-Verbindung schreibbar sein.")
    strategy = request.get("copyStrategy", "new")
    if strategy not in ("new", "merge", "mirror") or strategy != "new" and mode != "copy":
        raise ValueError("Ungültiges Kopierverhalten.")
    if strategy == "mirror":
        policies = ("report", "source")
    elif mode == "bisync" or strategy == "merge":
        policies = ("report", "source", "target", "newer")
    elif mode in ("copy", "move"):
        policies = ("stop", "skip")
    else:
        policies = ("stop",)
    policy = request.get("conflictPolicy", policies[0])
    if policy not in policies:
        raise ValueError("Ungültige Konfliktregel.")
    if confirmed and needs_confirmation({"mode": mode, "copyStrategy": strategy}) and request.get("confirmed") is not True:
        raise ValueError("Bitte die Transferaktion mit Löschungen bestätigen.")
    verify = request.get("verify", False)
    if type(verify) is not bool or verify and mode != "move":
        raise ValueError("Ein Hashbericht ist für 1-Weg-Verschieben verfügbar.")
    if not isinstance(names, list) or not 1 <= len(names) <= MAX_FOLDERS:
        raise ValueError(f"Bitte 1 bis {MAX_FOLDERS} Ordner auswählen.")
    names = list(map(folder_name, names))
    if len(set(names)) != len(names):
        raise ValueError("Ordner wurden mehrfach ausgewählt.")
    source, target = request.get("source"), request.get("target")
    relative_path(source)
    relative_path(target)
    fields = {"sourceVolume": source_volume, "targetVolume": target_volume, "mode": mode,
              "source": source, "target": target, "folders": names}
    if mode == "move" and "verify" in request:
        fields["verify"] = verify
    if strategy != "new":
        fields["copyStrategy"] = strategy
    if policy != policies[0]:
        fields["conflictPolicy"] = policy
    return fields


def start(request):
    import transfer_jobs

    action = request.get("action")
    if action in ("pause", "resume", "cancel"):
        return transfer_jobs.control_run(action, request.get("id"), request.get("confirmed") is True)
    if action == "mkdir":
        _, volume = route(request, distinct=False)
        if transfer_jobs.busy(volume):
            raise Conflict("Auf diesem Speicher läuft bereits ein Ordnertransfer.")
        name = folder_name(request.get("name"))
        if cloud.is_cloud(volume):
            remote = cloud.Remote(volume)
            parts = cloud.path_parts(request.get("target"))
            remote.require_directory(parts)
            remote.mkdir((*parts, cloud.name(name)), new=True)
        else:
            with location(volume, request.get("target")) as (target, _):
                require_writable(target)
                try:
                    os.mkdir(name, mode=0o777, dir_fd=target)
                except FileExistsError:
                    raise Conflict(f"„{name}“ existiert bereits im Ziel.") from None
        return {"name": name}
    if action != "start":
        raise ValueError("Unbekannte Transferaktion.")
    job = definition(request)
    if "sourceVolume" not in request:
        job.update(direction=request["direction"], volume=request["volume"])
    return transfer_jobs.submit(job)


def _rename_at(source, name, target, new_name, flags):
    if LIBC.renameat2(source, os.fsencode(name), target, os.fsencode(new_name), flags):
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise Conflict(f"„{new_name}“ existiert bereits.") from None
        raise OSError(code, os.strerror(code), new_name)


def rename_new(source, name, target, new_name):
    _rename_at(source, name, target, new_name, 1)  # RENAME_NOREPLACE


def exchange_entries(source, name, target, new_name):
    _rename_at(source, name, target, new_name, 2)  # RENAME_EXCHANGE


def proc_fd(fd):
    return f"/proc/self/fd/{fd}"


def version(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def copy_file(source, info, target, name, mount, merge, on_hash=None):
    old = entry_info(target, name)
    if old:
        if not merge or not stat.S_ISREG(old.st_mode):
            raise Conflict(f"Am Ziel kollidiert ein Eintrag mit der Datei „{name}“.")
        if (old.st_size, old.st_mtime_ns) == (info.st_size, info.st_mtime_ns):
            return
    staging_area = staging(target, STAGING_PREFIX + secrets.token_hex(8), mount) if merge else nullcontext(target)
    with staging_area as stage:
        try:
            with opened(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, parent=stage) as dest:
                shutil.copyfile(proc_fd(source), proc_fd(dest))
                if on_hash is not None:
                    with open(proc_fd(source), "rb") as incoming, open(proc_fd(dest), "rb") as outgoing:
                        expected = hashlib.file_digest(incoming, "sha256").hexdigest()
                        actual = hashlib.file_digest(outgoing, "sha256").hexdigest()
                    on_hash(expected, actual)
                    if expected != actual:
                        raise Conflict(f"Die Überprüfung von „{name}“ ist fehlgeschlagen.")
                if version(os.fstat(source)) != version(info):
                    raise Conflict(f"„{name}“ wurde während des Transfers geändert.")
                os.utime(dest, ns=(info.st_atime_ns, info.st_mtime_ns))
                if old:
                    preserve_permissions(target, name, old, dest)
                if not merge:
                    return
                if old:
                    os.replace(name, name, src_dir_fd=stage, dst_dir_fd=target)
                else:
                    rename_new(stage, name, target, name)
        finally:
            if merge:
                try:
                    os.unlink(name, dir_fd=stage)
                except FileNotFoundError:
                    pass


def preserve_permissions(target, name, old, dest):
    with opened(name, os.O_PATH | os.O_NOFOLLOW, parent=target) as previous:
        if version(os.fstat(previous)) != version(old):
            raise Conflict(f"Die Zieldatei „{name}“ wurde während des Transfers geändert.")
        initial = os.fstat(dest)
        if (initial.st_uid, initial.st_gid) != (old.st_uid, old.st_gid):
            os.fchown(dest, old.st_uid, old.st_gid)
        permissions = stat.S_IMODE(old.st_mode) & 0o777
        if stat.S_IMODE(initial.st_mode) != permissions:
            os.fchmod(dest, permissions)
        try:
            acl = os.getxattr(proc_fd(previous), "system.posix_acl_access")
        except OSError as exc:
            if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                raise
            try:
                os.removexattr(dest, "system.posix_acl_access")
            except OSError as remove_error:
                if remove_error.errno not in (errno.ENODATA, errno.ENOTSUP):
                    raise
        else:
            os.setxattr(dest, "system.posix_acl_access", acl)


@contextmanager
def target_folder(parent, name, mount, merge):
    try:
        os.mkdir(name, mode=0o777, dir_fd=parent)
    except FileExistsError:
        if not merge:
            raise Conflict(f"„{name}“ existiert bereits im Ziel.") from None
    with directory(parent, name, mount) as child:
        yield child


def walk(source, source_mount, target, target_mount, *, merge=False, digest=None, top=True,
         report=None, path=()):
    """Copy regular data, or recheck the metadata of a source about to be removed."""
    info = os.fstat(source)
    if digest is not None:
        # Moving the top-level directory to its private holding area changes its ctime.
        signature = version(info)[:-1] if top else version(info)
        digest.update(repr(signature).encode())
    skipped = 0
    for name in sorted(os.listdir(source)):
        if internal_name(name):
            if digest is not None:
                raise Conflict("Der Quellordner enthält einen PelicanNAS-Systemordner.")
            skipped += 1
            continue
        with opened(name, os.O_PATH | os.O_NOFOLLOW, parent=source) as entry:
            item = os.fstat(entry)
            if digest is not None:
                digest.update(repr(os.fsencode(name)).encode())
            if stat.S_ISDIR(item.st_mode):
                require_mount(entry, source_mount)
                if digest is not None and item.st_dev != info.st_dev:
                    raise Conflict("Verschieben eines eingebetteten Btrfs-Subvolumes wird nicht unterstützt.")
                with opened(proc_fd(entry), os.O_RDONLY | os.O_DIRECTORY) as child:
                    with ExitStack() as stack:
                        new = None if target is None else stack.enter_context(
                            target_folder(target, name, target_mount, merge))
                        skipped += walk(child, source_mount, new, target_mount,
                                        merge=merge, digest=digest, top=False, report=report, path=(*path, name))
            elif stat.S_ISREG(item.st_mode):
                require_mount(entry, source_mount)
                if digest is not None:
                    digest.update(repr(version(item)).encode())
                if target is not None:
                    def on_hash(expected, actual):
                        report.file((*path, name), item.st_size, expected, actual)

                    copy_file(entry, item, target, name, target_mount, merge,
                              on_hash if report is not None else None)
            elif digest is not None:
                raise Conflict(f"„{name}“ ist ein Link oder eine Spezialdatei. Der Quellordner kann nicht verschoben werden.")
            else:
                skipped += 1
    if version(os.fstat(source)) != version(info):
        raise Conflict("Der Quellordner wurde während des Transfers geändert.")
    if target is not None:
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
    return skipped


@contextmanager
def staging(parent, name, mount, *, reuse=False):
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        if not reuse:
            raise
    with directory(parent, name, mount) as stage:
        info = os.fstat(stage)
        # exFAT and NTFS3 use the group permissions configured at mount time.
        if info.st_uid != os.geteuid() or info.st_mode & 0o007:
            raise Conflict("Der temporäre Ordner ist nicht sicher zugreifbar.")
        try:
            yield stage
        finally:
            current = entry_info(parent, name)
            if current and current.st_ino == info.st_ino and current.st_dev == info.st_dev:
                try:
                    os.rmdir(name, dir_fd=parent)
                except OSError as exc:
                    if exc.errno != errno.ENOTEMPTY:
                        raise


def remove_source(parent, name, source, mount, stage_name, original):
    if os.fstat(parent).st_dev != os.fstat(source).st_dev:
        raise Conflict("Ein Btrfs-Subvolume kann hier nicht verschoben werden.")
    with staging(parent, stage_name, mount) as holding:
        rename_new(parent, name, holding, name)
        try:
            with directory(holding, name, mount) as moved:
                current = hashlib.sha256()
                walk(moved, mount, None, None, digest=current)
                if current.digest() != original.digest():
                    raise Conflict("Die Quelle wurde während des Verschiebens geändert.")
            shutil.rmtree(name, dir_fd=holding)
        except BaseException:
            try:
                rename_new(holding, name, parent, name)
            except (Conflict, OSError) as exc:
                raise Conflict(f"Der restliche Quellordner liegt unter „{stage_name}/{name}“.") from exc
            raise


def transfer_folder(job, name, source_parent, source_mount, target, target_mount, hash_report=None):
    mode = job["mode"]
    with directory(source_parent, name, source_mount) as source:
        if mode == "sync":
            with target_folder(target, name, target_mount, True) as dest:
                return walk(source, source_mount, dest, target_mount, merge=True)
        digest = hashlib.sha256() if mode == "move" else None
        if digest is not None and os.fstat(source_parent).st_dev != os.fstat(source).st_dev:
            raise Conflict("Ein Btrfs-Subvolume kann hier nicht verschoben werden.")
        stage_name = STAGING_PREFIX + job["id"]
        with staging(target, stage_name, target_mount) as stage:
            try:
                with target_folder(stage, name, target_mount, False) as dest:
                    skipped = walk(source, source_mount, dest, target_mount, digest=digest,
                                   report=hash_report, path=(name,))
                if hash_report is not None:
                    hash_report.sync()
                rename_new(stage, name, target, name)
            finally:
                if entry_info(stage, name):
                    shutil.rmtree(name, dir_fd=stage)
        if digest is not None:
            if LIBC.syncfs(target):
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code))
            try:
                remove_source(source_parent, name, source, source_mount, stage_name, digest)
            except (Conflict, OSError) as exc:
                raise Conflict(f"„{name}“ wurde kopiert. Entfernen der Quelle fehlgeschlagen: {exc}") from exc
        return skipped


def check_local_pair(source, source_mount, target, target_mount, mode):
    if source_mount == target_mount or os.fstat(source).st_dev == os.fstat(target).st_dev:
        raise Conflict("Quelle und Ziel müssen auf unterschiedlichen Datenträgern liegen.")
    require_writable(target)
    if mode == "move":
        require_writable(source)


def transfer_local(job, progress, hash_report=None):
    with location(job["sourceVolume"], job["source"]) as (source, source_mount):
        with location(job["targetVolume"], job["target"]) as (target, target_mount):
            check_local_pair(source, source_mount, target, target_mount, job["mode"])
            names = []
            for name in job["folders"]:
                info = entry_info(source, name)
                if info is None and job.get("savedJob"):
                    job["missing"] += 1
                else:
                    with directory(source, name, source_mount):
                        names.append(name)
            if not names:
                return
            with ExitStack() as stack:
                if job.get("dated"):
                    target = stack.enter_context(target_folder(target, job["dated"], target_mount, False))
                if job["mode"] == "sync":
                    check_targets(target, names, job["mode"])
                else:
                    names = new_targets(job, names, lambda name: entry_info(target, name))
                for name in names:
                    job["skipped"] += transfer_folder(job, name, source, source_mount, target, target_mount, hash_report)
                    job["completed"] += 1
                    progress(job)


def execute(job, progress, hash_report=None):
    with ExitStack() as stack:
        if job["targetVolume"] == "sata" or (job["sourceVolume"] == "sata" and needs_confirmation(job)):
            lock = stack.enter_context(open(REPLICATION_LOCK, "a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Conflict("Auf SATA 1 läuft eine Replikation oder Wiederherstellung.") from None
        if reconcile_mode(job):
            import cloud_sync

            cloud_sync.execute(job, progress)
        elif any(cloud.is_cloud(job[key]) for key in ("sourceVolume", "targetVolume")):
            import cloud_transfer

            cloud_transfer.execute(job, progress, hash_report)
        else:
            transfer_local(job, progress, hash_report)
