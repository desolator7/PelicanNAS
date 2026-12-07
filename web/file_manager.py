"""Operate on the registered USB volumes and the data subvolume of SATA 1."""

import errno
import heapq
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
import zipfile
from contextlib import ExitStack, contextmanager

import access
import cloud
import snapshots
import transfer
import transfer_jobs
import usb
import usb_operations
from file_stream import ChunkedArchive, copy_bytes, message, read_message
from nas_common import Conflict, locked
from snapshots import replication_shared

PAGE = 50
VERSION_PAGE = 30
TRASH_ID = re.compile(r"[0-9]{13}-[0-9a-f]{24}")
TRASH_RECORD = "original.json"
TRASH_ITEM = "item"
TRASH_ACTIONS = {"trash-list", "restore", "purge"}
ENTRY_READ_ERRORS = {errno.EIO, errno.EINVAL, errno.ESTALE, errno.EUCLEAN, errno.EACCES, errno.EPERM}


def filename(name):
    if (not isinstance(name, str) or name in {"", ".", ".."} or "/" in name
            or transfer.internal_name(name)
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise ValueError("Ungültiger Datei- oder Ordnername.")
    if len(name.encode("utf-8")) > 255:
        raise ValueError("Der Datei- oder Ordnername ist zu lang.")
    return name


def trash_id(value):
    if not isinstance(value, str) or not TRASH_ID.fullmatch(value):
        raise ValueError("Ungültige Papierkorbkennung.")
    return value


def selection(request, *, validate=filename):
    names = request.get("names")
    if not isinstance(names, list) or not 1 <= len(names) <= PAGE:
        raise ValueError(f"Bitte 1 bis {PAGE} Einträge auswählen.")
    names = list(map(validate, names))
    if len(set(names)) != len(names):
        raise ValueError("Die Auswahl enthält doppelte Einträge.")
    return names


def path_parts(path):
    if not isinstance(path, str) or len(path.encode("utf-8")) > 4096:
        raise ValueError("Ungültiger Ordnerpfad.")
    return tuple(map(filename, path.split("/"))) if path else ()


def volume_root(volume):
    transfer.validate_volume(volume)
    return transfer.volume_root(volume)


@contextmanager
def open_path(root, mount, parts, ancestors=None):
    with ExitStack() as stack:
        parent = root
        if ancestors is not None:
            ancestors.append(os.fstat(parent))
        for part in parts:
            parent = stack.enter_context(transfer.directory(parent, part, mount))
            if ancestors is not None:
                ancestors.append(os.fstat(parent))
        yield parent


def protected_names(volume, parts):
    if volume == "sata":
        container = "shares"
        top = {"shares", "backups"}
    elif usb.volumes()[volume]["filesystem"] in usb.FORMAT_FILESYSTEMS:
        container = "pelican-shares"
        top = {container}
    else:
        return set()
    if not parts:
        return top
    if parts == (container,):
        return {name for name, share in access.config()["shares"].items() if share["source"] == volume}
    return set()


@contextmanager
def entry(parent, name, mount, *, ordinary=True):
    try:
        with transfer.opened(name, os.O_PATH | os.O_NOFOLLOW, parent=parent) as fd:
            transfer.require_mount(fd, mount)
            info = os.fstat(fd)
            if ordinary and not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise Conflict("Nur reguläre Dateien und Ordner werden unterstützt.")
            yield fd, info
    except FileNotFoundError:
        raise Conflict(f"„{name}“ ist nicht mehr verfügbar.") from None


def ordinary_names(parent, cursor, query):
    with os.scandir(parent) as entries:
        for item in entries:
            if item.name <= cursor or query not in item.name.casefold():
                continue
            try:
                filename(item.name)
                if item.is_dir(follow_symlinks=False) or item.is_file(follow_symlinks=False):
                    yield item.name
            except ValueError:
                continue
            except OSError as exc:
                # Some filesystems need to look up metadata to determine an entry's type.
                if exc.errno not in ENTRY_READ_ERRORS:
                    raise
                yield item.name


def name_filter(request):
    query = request.get("q", "")
    if not isinstance(query, str) or len(query) > 255:
        raise ValueError("Ungültiger Namensfilter.")
    return query.casefold()


def list_files(parent, mount, protected, request):
    cursor = request.get("after", "")
    if cursor:
        filename(cursor)
    names = heapq.nsmallest(PAGE + 1, ordinary_names(parent, cursor, name_filter(request)))
    entries = []
    device = os.fstat(parent).st_dev
    for name in names[:PAGE]:
        try:
            with entry(parent, name, mount) as (_, info):
                is_folder = stat.S_ISDIR(info.st_mode)
                entries.append({"name": name, "folder": is_folder,
                                "size": None if is_folder else info.st_size,
                                "modified": int(info.st_mtime * 1000),
                                "protected": name in protected or info.st_dev != device})
        except Conflict:
            continue
        except OSError as exc:
            if exc.errno not in ENTRY_READ_ERRORS:
                raise
            entries.append({"name": name, "error": entry_read_error(exc)})
    return {"entries": entries, "next": names[PAGE - 1] if len(names) > PAGE else None,
            "readOnly": bool(os.fstatvfs(parent).f_flag & os.ST_RDONLY)}


def check_change(name, info, parent, protected):
    if name in protected or info.st_dev != os.fstat(parent).st_dev:
        raise Conflict(f"„{name}“ ist ein verwalteter Ordner oder ein eigenes Subvolume.")


def same_entry(parent, name, info):
    current = transfer.entry_info(parent, name)
    if current is None or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
        raise Conflict(f"„{name}“ wurde während der Aktion geändert.")


def remove_tree(parent, name, mount, device, *, verify_only=False):
    with entry(parent, name, mount, ordinary=False) as (fd, info):
        if info.st_dev != device:
            raise Conflict(f"„{name}“ liegt in einem eigenen Subvolume.")
        if stat.S_ISDIR(info.st_mode):
            with transfer.opened(transfer.proc_fd(fd), os.O_RDONLY | os.O_DIRECTORY) as folder:
                with os.scandir(folder) as entries:
                    for child in entries:
                        if transfer.internal_name(child.name):
                            raise Conflict("Der Ordner enthält einen PelicanNAS-Systemordner.")
                        remove_tree(folder, child.name, mount, device, verify_only=verify_only)
            if not verify_only:
                same_entry(parent, name, info)
                os.rmdir(name, dir_fd=parent)
        elif not verify_only:
            same_entry(parent, name, info)
            os.unlink(name, dir_fd=parent)


def stage_name():
    return transfer.STAGING_PREFIX + secrets.token_hex(12)


def bulk(names, operation, result_key):
    completed, errors = [], []
    for name in names:
        try:
            completed.append(operation(name))
        except (Conflict, OSError, RecursionError) as exc:
            errors.append({"name": name, "error": error_message(exc)})
    return {result_key: completed, "errors": errors}


@contextmanager
def open_trash(root, mount, *, create=False):
    name = transfer.TRASH_DIRECTORY
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=root)
        except FileExistsError:
            pass
        else:
            os.fsync(root)
    if not create and transfer.entry_info(root, name) is None:
        yield None
        return
    with transfer.directory(root, name, mount) as trash:
        info = os.fstat(trash)
        if info.st_dev != os.fstat(root).st_dev or info.st_uid != os.geteuid() or info.st_mode & 0o007:
            raise Conflict("Der Papierkorb kann auf diesem Datenträger nicht sicher geöffnet werden.")
        yield trash


def new_trash_id():
    return f"{time.time_ns() // 10**6:013d}-{secrets.token_hex(12)}"


def write_trash_record(slot, name, parts, **extra):
    record = {"name": name, "path": "/".join(parts), **extra}
    with transfer.opened(TRASH_RECORD, os.O_WRONLY | os.O_CREAT | os.O_EXCL, parent=slot, mode=0o600) as fd:
        with os.fdopen(fd, "wb", closefd=False) as out:
            out.write(message(record))
        os.fsync(fd)


def put_in_trash(parent, trash, name, mount, parts, protected):
    with entry(parent, name, mount) as (_, info):
        check_change(name, info, parent, protected)
        if info.st_dev != os.fstat(trash).st_dev:
            raise Conflict("Der Eintrag liegt in einem anderen Btrfs-Subvolume als der Papierkorb.")
        item_id = new_trash_id()
        with transfer.staging(trash, item_id, mount) as slot:
            try:
                write_trash_record(slot, name, parts)
                os.fsync(slot)
                os.fsync(trash)
                same_entry(parent, name, info)
                transfer.rename_new(parent, name, slot, TRASH_ITEM)
                os.fsync(slot)
                os.fsync(parent)
            except BaseException:
                if transfer.entry_info(slot, TRASH_ITEM) is None and transfer.entry_info(slot, TRASH_RECORD):
                    os.unlink(TRASH_RECORD, dir_fd=slot)
                raise
    return name


def trash_record(slot, mount):
    try:
        with entry(slot, TRASH_RECORD, mount) as (fd, info):
            if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
                raise ValueError
            with open(transfer.proc_fd(fd), "rb") as record:
                fields = json.loads(record.read(16385))
            if "replacementInode" in fields:
                # This slot holds the staged snapshot until the atomic exchange.
                item = transfer.entry_info(slot, TRASH_ITEM)
                if item is None or item.st_ino == fields["replacementInode"]:
                    raise Conflict("Der Papierkorbeintrag ist noch nicht verfügbar.")
            return filename(fields["name"]), path_parts(fields["path"])
    except (KeyError, TypeError, ValueError):
        raise Conflict("Der ursprüngliche Pfad des Papierkorbeintrags ist ungültig.") from None


def trashed_entries(trash, mount, cursor, query):
    with os.scandir(trash) as entries:
        for item in entries:
            item_id = item.name
            if not TRASH_ID.fullmatch(item_id) or (cursor and item_id >= cursor):
                continue
            try:
                with transfer.directory(trash, item_id, mount) as slot:
                    name, parts = trash_record(slot, mount)
                    if query not in name.casefold():
                        continue
                    with entry(slot, TRASH_ITEM, mount) as (_, info):
                        folder = stat.S_ISDIR(info.st_mode)
                        yield item_id, {"id": item_id, "name": name, "path": "/".join(parts),
                                        "folder": folder, "size": None if folder else info.st_size,
                                        "modified": int(item_id.split("-", 1)[0])}
            except Conflict:
                continue


def list_trash(root, mount, request):
    cursor = request.get("after", "")
    if cursor:
        trash_id(cursor)
    query = name_filter(request)
    with open_trash(root, mount) as trash:
        entries = [] if trash is None else heapq.nlargest(PAGE + 1, trashed_entries(trash, mount, cursor, query))
    return {"entries": [item for _, item in entries[:PAGE]],
            "next": entries[PAGE - 1][0] if len(entries) > PAGE else None,
            "readOnly": bool(os.fstatvfs(root).f_flag & os.ST_RDONLY)}


def recover_or_purge(root, trash, item_id, mount, volume, action):
    with transfer.directory(trash, item_id, mount) as slot:
        slot_info = os.fstat(slot)
        name, parts = trash_record(slot, mount)
        try:
            with entry(slot, TRASH_ITEM, mount) as (_, info):
                if action == "restore":
                    with open_path(root, mount, parts) as target:
                        transfer.require_writable(target)
                        if name in protected_names(volume, parts):
                            raise Conflict("Der ursprüngliche Name gehört zu einem verwalteten Ordner.")
                        same_entry(slot, TRASH_ITEM, info)
                        transfer.rename_new(slot, TRASH_ITEM, target, name)
                        os.fsync(target)
                else:
                    remove_tree(slot, TRASH_ITEM, mount, slot_info.st_dev, verify_only=True)
                    remove_tree(slot, TRASH_ITEM, mount, slot_info.st_dev)
                os.fsync(slot)
        except (Conflict, OSError, RecursionError) as exc:
            raise Conflict(error_message(exc)) from exc
        try:
            same_entry(trash, item_id, slot_info)
            os.unlink(TRASH_RECORD, dir_fd=slot)
            os.rmdir(item_id, dir_fd=trash)
        except (Conflict, OSError) as exc:
            print(f"PelicanNAS Papierkorb {item_id}: {exc}", file=sys.stderr)
    return item_id


def change_trash(root, mount, volume, request):
    action = request["action"]
    if action == "purge" and request.get("confirmed") is not True:
        raise ValueError("Bitte das endgültige Löschen bestätigen.")
    item_ids = selection(request, validate=trash_id)
    with open_trash(root, mount) as trash:
        if trash is None:
            raise Conflict("Der Papierkorb ist leer.")
        return bulk(item_ids, lambda item: recover_or_purge(root, trash, item, mount, volume, action),
                    "restored" if action == "restore" else "purged")


def copy_entry(source, info, target, name, mount, *, source_mount=None):
    with transfer.staging(target, stage_name(), mount) as stage:
        try:
            skipped = 0
            if stat.S_ISDIR(info.st_mode):
                with transfer.opened(transfer.proc_fd(source), os.O_RDONLY | os.O_DIRECTORY) as folder:
                    with transfer.target_folder(stage, name, mount, False) as destination:
                        skipped = transfer.walk(folder, source_mount or mount, destination, mount)
            else:
                transfer.copy_file(source, info, stage, name, mount, False)
            transfer.rename_new(stage, name, target, name)
            return skipped
        finally:
            if transfer.entry_info(stage, name):
                remove_tree(stage, name, mount, os.fstat(stage).st_dev)


def place_entries(root, parent, mount, volume, protected, request):
    action = request["action"]
    names = selection(request)
    destination = path_parts(request.get("target"))
    target_protected = protected_names(volume, destination)
    ancestors = []
    with open_path(root, mount, destination, ancestors) as target:
        if os.path.samestat(os.fstat(parent), ancestors[-1]):
            raise Conflict("Wähle einen anderen Zielordner.")
        transfer.require_writable(target)
        skipped = 0

        def place(name):
            nonlocal skipped
            if name in target_protected or transfer.entry_info(target, name) is not None:
                raise Conflict("Im Ziel gibt es bereits einen Eintrag mit diesem Namen.")
            with entry(parent, name, mount) as (fd, info):
                if stat.S_ISDIR(info.st_mode) and any(os.path.samestat(info, ancestor) for ancestor in ancestors):
                    raise Conflict("Der Zielordner liegt im ausgewählten Ordner.")
                if action == "copy":
                    skipped += copy_entry(fd, info, target, name, mount)
                else:
                    check_change(name, info, parent, protected)
                    same_entry(parent, name, info)
                    transfer.rename_new(parent, name, target, name)
            return name

        result = bulk(names, place, "placed")
        return {**result, "skipped": skipped}


def changes(parent, mount, protected, request):
    action = request["action"]
    name = filename(request.get("name"))
    if name in protected:
        raise Conflict(f"„{name}“ ist ein verwalteter Ordner.")
    if action == "mkdir":
        os.mkdir(name, 0o777, dir_fd=parent)
    else:
        previous = filename(request.get("previous"))
        with entry(parent, previous, mount) as (_, info):
            check_change(previous, info, parent, protected)
            if name != previous:
                same_entry(parent, previous, info)
                transfer.rename_new(parent, previous, parent, name)
    return {"name": name}


def upload(parent, mount, protected, request, source, reply):
    name = filename(request.get("name"))
    length = request.get("length")
    if type(length) is not int or length < 0:
        raise ValueError("Ungültige Dateigröße.")
    if name in protected or transfer.entry_info(parent, name) is not None:
        raise Conflict(f"„{name}“ existiert bereits.")
    with transfer.staging(parent, stage_name(), mount) as stage:
        try:
            with transfer.opened(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, parent=stage) as fd:
                with os.fdopen(fd, "wb", closefd=False) as destination:
                    reply({"continue": True})
                    copy_bytes(source, destination, length)
                os.fsync(fd)
            transfer.rename_new(stage, name, parent, name)
        finally:
            try:
                os.unlink(name, dir_fd=stage)
            except FileNotFoundError:
                pass
    return {"name": name}


def archive_entry(archive, fd, info, name, mount):
    segment = name.rsplit("/", 1)[-1]
    if "\\" in segment or ":" in segment or not segment.rstrip(" ."):
        raise Conflict(f"„{segment}“ ist als ZIP-Pfad nicht geeignet.")
    item = zipfile.ZipInfo.from_file(transfer.proc_fd(fd), name, strict_timestamps=False)
    if stat.S_ISREG(info.st_mode):
        with open(transfer.proc_fd(fd), "rb") as source, archive.open(item, "w", force_zip64=True) as target:
            copy_bytes(source, target, info.st_size)
        return
    archive.open(item, "w").close()
    with transfer.opened(transfer.proc_fd(fd), os.O_RDONLY | os.O_DIRECTORY) as folder:
        with os.scandir(folder) as entries:
            for child in entries:
                if transfer.internal_name(child.name):
                    continue
                with entry(folder, child.name, mount, ordinary=False) as (child_fd, child_info):
                    if stat.S_ISDIR(child_info.st_mode) or stat.S_ISREG(child_info.st_mode):
                        filename(child.name)
                        archive_entry(archive, child_fd, child_info, f"{name}/{child.name}", mount)


def download(parent, mount, request, target, reply, *, archive_name="PelicanNAS.zip"):
    with ExitStack() as stack:
        entries = [(name, *stack.enter_context(entry(parent, name, mount))) for name in selection(request)]
        name, fd, info = entries[0]
        if len(entries) == 1 and stat.S_ISREG(info.st_mode):
            with open(transfer.proc_fd(fd), "rb") as source:
                reply({"name": name, "length": info.st_size})
                copy_bytes(source, target, info.st_size)
            return
        reply({"name": archive_name, "length": None})
        stream = ChunkedArchive(target)
        with zipfile.ZipFile(stream, "w") as archive:
            for name, fd, info in entries:
                archive_entry(archive, fd, info, name, mount)
        stream.finish()


@contextmanager
def snapshot_parent(generation, parts, mounts=None):
    snapshot, origin = snapshots.snapshot_root(generation, mounts)
    mountpoint = snapshot.parent.parent
    with ExitStack() as stack:
        disk = stack.enter_context(transfer.opened(mountpoint, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
        mount = transfer.mount_id(disk)
        store = stack.enter_context(transfer.directory(disk, snapshot.parent.name, mount))
        root = stack.enter_context(transfer.directory(store, snapshot.name, mount))
        parent = stack.enter_context(open_path(root, mount, parts))
        yield parent, mount, origin


def previous_versions(parts, name, after):
    if not isinstance(after, str) or (after and not snapshots.GENERATION.fullmatch(after)):
        raise ValueError("Ungültiger Wiederherstellungspunkt.")
    names, mounts = snapshots.version_candidates()
    remaining = [generation for generation in names if generation < after] if after else names
    page = remaining[:VERSION_PAGE]
    versions = []
    for generation in page:
        try:
            with snapshot_parent(generation, parts, mounts) as (parent, mount, origin):
                with entry(parent, name, mount) as (_, info):
                    folder = stat.S_ISDIR(info.st_mode)
                    versions.append({
                        "generation": generation, "createdAt": snapshots.generation_timestamp(generation),
                        "source": origin, "folder": folder, "size": None if folder else info.st_size,
                        "modified": info.st_mtime_ns // 10**6,
                    })
        except Conflict:
            continue
    return {"versions": versions, "next": page[-1] if len(remaining) > VERSION_PAGE else None,
            "mounts": mounts}


def replacement_target(parent, name, mount, protected):
    transfer.require_writable(parent)
    with entry(parent, name, mount) as (_, info):
        if not stat.S_ISREG(info.st_mode):
            raise Conflict("Am Originalpfad muss eine reguläre Datei vorhanden sein.")
        check_change(name, info, parent, protected)
        return info


def replace_file_with_archive(write_replacement, root, target, parts, name, mount, expected, protected):
    current = replacement_target(target, name, mount, protected)
    if transfer.version(current) != tuple(expected):
        raise Conflict("Die aktuelle Datei wurde seit der Bestätigung geändert. Öffne die Vorgängerversionen erneut.")

    item_id = new_trash_id()
    with open_trash(root, mount, create=True) as trash:
        if current.st_dev != os.fstat(trash).st_dev:
            raise Conflict("Die Datei liegt in einem anderen Btrfs-Subvolume als der Papierkorb.")
        with transfer.staging(trash, item_id, mount) as slot:
            exchanged = False
            replacement = None
            try:
                write_replacement(slot, TRASH_ITEM)
                with transfer.opened(TRASH_ITEM, os.O_WRONLY | os.O_NOFOLLOW, parent=slot) as staged:
                    transfer.preserve_permissions(target, name, current, staged)
                    os.fsync(staged)
                    replacement = os.fstat(staged)
                write_trash_record(slot, name, parts, replacementInode=replacement.st_ino)
                os.fsync(slot)
                os.fsync(trash)

                with open_path(root, mount, parts) as original_parent:
                    if not os.path.samestat(os.fstat(target), os.fstat(original_parent)):
                        raise Conflict("Der Zielordner wurde während der Wiederherstellung verschoben.")
                    latest = replacement_target(original_parent, name, mount, protected)
                    if transfer.version(latest) != tuple(expected):
                        raise Conflict("Die aktuelle Datei wurde während der Wiederherstellung geändert.")
                    transfer.exchange_entries(slot, TRASH_ITEM, original_parent, name)
                    exchanged = True
                    archived = transfer.entry_info(slot, TRASH_ITEM)
                    # The exchange changes ctime on both files.
                    if archived is None or transfer.version(archived)[:-1] != tuple(expected)[:-1]:
                        visible = transfer.entry_info(original_parent, name)
                        if visible and transfer.version(visible)[:-1] == transfer.version(replacement)[:-1]:
                            transfer.exchange_entries(slot, TRASH_ITEM, original_parent, name)
                            exchanged = False
                            raise Conflict("Die aktuelle Datei wurde beim Austausch geändert.")
                        raise Conflict("Die Datei wurde parallel geändert. Der ausgetauschte Stand liegt im Papierkorb.")
                    try:
                        os.fsync(slot)
                        os.fsync(original_parent)
                    except OSError as exc:
                        raise Conflict("Die Datei wurde ersetzt, aber das Dateisystem konnte die Änderung nicht bestätigen. "
                                       "Der bisherige Stand liegt im Papierkorb.") from exc
            finally:
                slot_item = transfer.entry_info(slot, TRASH_ITEM)
                if not exchanged and (replacement is None or slot_item is None or slot_item.st_ino == replacement.st_ino):
                    for child in (TRASH_ITEM, TRASH_RECORD):
                        if transfer.entry_info(slot, child) is not None:
                            os.unlink(child, dir_fd=slot)
    return item_id


def replace_snapshot_file(source, info, root, target, parts, name, mount, expected):
    if not stat.S_ISREG(info.st_mode):
        raise Conflict("Nur reguläre Dateien können durch eine Vorgängerversion ersetzt werden.")

    def write_replacement(slot, name):
        transfer.copy_file(source, info, slot, name, mount, False)

    return replace_file_with_archive(write_replacement, root, target, parts, name, mount, expected,
                                     protected_names("sata", parts))


def restore_snapshot_copy(generation, relative, job_id, replace_version=None):
    *parts, name = path_parts(relative)
    with locked(wait=True), snapshots.replication_shared(wait=True), ExitStack() as stack:
        if transfer_jobs.busy("sata"):
            raise Conflict("Auf SATA 1 läuft bereits ein Ordnertransfer.")
        root, target_mount = stack.enter_context(volume_root("sata"))
        target = stack.enter_context(open_path(root, target_mount, parts))
        transfer.require_writable(target)
        source, source_mount, origin = stack.enter_context(snapshot_parent(generation, parts))
        fd, info = stack.enter_context(entry(source, name, source_mount))
        if replace_version is not None:
            try:
                item_id = replace_snapshot_file(fd, info, root, target, parts, name, target_mount, replace_version)
            except OSError as exc:
                raise Conflict(error_message(exc)) from exc
            return {"name": name, "target": relative, "origin": origin, "trashId": item_id}
        stem, extension = (name, "") if stat.S_ISDIR(info.st_mode) else os.path.splitext(name)
        stamp = generation[len("pelican-"):len("pelican-") + 16]
        suffix = f" (Snapshot {stamp[:8]}-{stamp[9:15]}Z-{job_id[:8]})"
        if len(extension.encode("utf-8")) > 40:
            stem, extension = name, ""
        length = 255 - len((suffix + extension).encode("utf-8"))
        stem = stem.encode("utf-8")[:length].decode("utf-8", errors="ignore")
        restored = filename(stem + suffix + extension)
        if restored in protected_names("sata", parts):
            raise Conflict("Im Ziel gibt es bereits einen verwalteten Ordner mit diesem Namen.")
        try:
            skipped = copy_entry(fd, info, target, restored, target_mount, source_mount=source_mount)
        except (OSError, RecursionError) as exc:
            raise Conflict(error_message(exc)) from exc
        return {"name": restored, "target": "/".join((*parts, restored)), "origin": origin, "skipped": skipped}


def handle_versions(request, target, reply):
    action = request["action"]
    if action == "version-status":
        return snapshots.copy_job(request.get("id"))
    if request.get("volume") != "sata":
        raise ValueError("Vorgängerversionen sind für SATA 1 verfügbar.")
    parts = path_parts(request.get("path", ""))
    name = filename(request.get("name"))
    if len("/".join((*parts, name)).encode("utf-8")) > 4096:
        raise ValueError("Der Pfad ist zu lang.")
    with snapshots.replication_shared():
        if action == "versions":
            return previous_versions(parts, name, request.get("after", ""))
        generation = request.get("generation")
        with snapshot_parent(generation, parts) as (parent, mount, _):
            if action == "version-download":
                download(parent, mount, {"names": [name]}, target, reply, archive_name="PelicanNAS-Snapshot.zip")
                target.flush()
                return
            replace = request.get("replace", False)
            if type(replace) is not bool or (replace and request.get("confirmed") is not True):
                raise ValueError("Bitte das Ersetzen der aktuellen Datei bestätigen.")
            with entry(parent, name, mount) as (_, info):
                replace_version = None
                if replace:
                    if not stat.S_ISREG(info.st_mode):
                        raise Conflict("Nur reguläre Dateien können durch eine Vorgängerversion ersetzt werden.")
                    with volume_root("sata") as (root, target_mount):
                        with open_path(root, target_mount, parts) as target_dir:
                            current = replacement_target(target_dir, name, target_mount, protected_names("sata", parts))
                            replace_version = transfer.version(current)
                return snapshots.enqueue_restore(generation, copy_path="/".join((*parts, name)),
                                                 replace_version=replace_version)


def entry_read_error(exc):
    if exc.errno in (errno.EACCES, errno.EPERM):
        return "Das Dateisystem verweigert den Zugriff."
    return "Eintrag kann vom Datenträger nicht gelesen werden."


def error_message(exc):
    if isinstance(exc, (Conflict, EOFError)):
        return str(exc)
    if isinstance(exc, RecursionError):
        return "Der Ordner ist zu tief verschachtelt."
    if isinstance(exc, OSError):
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            return "Auf dem Ziel ist nicht genug Speicherplatz verfügbar."
        if exc.errno == errno.EEXIST:
            return "Ein Eintrag mit diesem Namen existiert bereits."
        if exc.errno == errno.EROFS:
            return "Der Datenträger ist schreibgeschützt."
        if exc.errno in (errno.EBUSY, errno.EXDEV):
            return "Der Eintrag liegt auf einem eigenen oder gerade verwendeten Dateisystem."
        if exc.errno == errno.EINVAL:
            return "Das Dateisystem hat die Aktion für diesen Eintrag abgewiesen."
        if exc.errno in ENTRY_READ_ERRORS:
            return entry_read_error(exc)
    return "Der Dateidienst konnte die Aktion nicht abschließen."


def handle_local(volume, request, source, target, reply, begin_download, stack, writes):
    action = request["action"]
    root, mount = stack.enter_context(volume_root(volume))
    if action in TRASH_ACTIONS:
        if action == "trash-list":
            result = list_trash(root, mount, request)
        else:
            transfer.require_writable(root)
            result = change_trash(root, mount, volume, request)
        return result
    parts = path_parts(request.get("path", ""))
    parent = stack.enter_context(open_path(root, mount, parts))
    if action == "download":
        download(parent, mount, request, target, begin_download)
        target.flush()
        return
    protected = protected_names(volume, parts)
    if writes:
        transfer.require_writable(parent)
    if action == "list":
        result = list_files(parent, mount, protected, request)
    elif action == "upload":
        result = upload(parent, mount, protected, request, source, reply)
    elif action in ("copy", "move"):
        result = place_entries(root, parent, mount, volume, protected, request)
    elif action == "delete":
        if request.get("confirmed") is not True:
            raise ValueError("Bitte das Verschieben in den Papierkorb bestätigen.")
        names = selection(request)
        trash = stack.enter_context(open_trash(root, mount, create=True))
        result = bulk(names, lambda name: put_in_trash(parent, trash, name, mount, parts, protected), "deleted")
    else:
        result = changes(parent, mount, protected, request)
    return result


def handle(source, target):
    downloading = False

    def reply(payload):
        target.write(message(payload))
        target.flush()

    def begin_download(payload):
        nonlocal downloading
        downloading = True
        reply(payload)

    try:
        request = read_message(source)
        action = request.get("action")
        if action in ("versions", "version-download", "version-restore", "version-status"):
            result = handle_versions(request, target, begin_download)
            if result is not None:
                reply({"data": result})
            return
        if action == "transfer-report":
            import transfer_report

            transfer_report.download(request.get("id"), target, begin_download)
            return
        if not isinstance(action, str) or action not in TRASH_ACTIONS | {
            "list", "download", "delete", "mkdir", "rename", "upload", "copy", "move"
        }:
            raise ValueError("Unbekannte Dateiaktion.")
        volume = request.get("volume")
        with ExitStack() as stack:
            if transfer.usb_volume(volume):
                stack.enter_context(usb_operations.operation())
            writes = action not in ("list", "download", "trash-list")
            if writes:
                stack.enter_context(locked())
                if transfer_jobs.busy(volume):
                    raise Conflict("Auf diesem Speicher läuft bereits ein Ordnertransfer.")
                if volume == "sata":
                    stack.enter_context(replication_shared())
            if cloud.is_cloud(volume):
                import cloud_files

                result = cloud_files.handle(volume, request, source, target, reply, begin_download)
            else:
                result = handle_local(volume, request, source, target, reply, begin_download, stack, writes)
        if result is not None:
            reply({"data": result})
    except (Conflict, ValueError, OSError, EOFError, RecursionError, subprocess.SubprocessError,
            usb_operations.Interrupted) as exc:
        if downloading:
            print(f"PelicanNAS download: {exc}", file=sys.stderr)
            return
        error = str(exc) if isinstance(exc, (ValueError, usb_operations.Interrupted)) else error_message(exc)
        if isinstance(exc, (Conflict, usb_operations.Interrupted)):
            status = 409
        else:
            status = 400 if isinstance(exc, (ValueError, EOFError)) else 503
        if status == 503:
            print(f"PelicanNAS file manager: {exc}", file=sys.stderr)
        try:
            reply({"error": error, "status": status})
        except OSError:
            pass


if __name__ == "__main__":
    handle(sys.stdin.buffer, sys.stdout.buffer)
