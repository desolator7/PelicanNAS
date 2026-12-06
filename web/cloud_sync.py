"""Reconcile local and cloud folders against their last common state."""

import hashlib
import json
import os
import unicodedata
from contextlib import ExitStack

import cloud
import cloud_files
import file_manager
import transfer
from cloud_transfer import CloudFolder, file_hash, open_folder, same_version, transfer_file
from nas_common import Conflict, atomic_write, load


def version(entry):
    if "info" in entry:
        # The mount device number can change when a storage volume is unlocked again.
        return list(entry["signature"][1:])
    return list(entry["signature"])


def directory_id(entry):
    return entry["info"].st_ino if "info" in entry else entry["signature"][1]


def case_collisions(names):
    seen = {}
    blocked = set()
    for name in names:
        key = unicodedata.normalize("NFC", name).casefold()
        if key in seen:
            blocked.update((seen[key], name))
        else:
            seen[key] = name
    return blocked


def check_current(folder, name, entry):
    if entry is not None:
        same_version(folder, name, entry)
    elif folder.describe(name) is not None:
        raise Conflict(f"„{name}“ wurde während des Abgleichs angelegt.")


def unchanged_tree(folder, name, entry, previous, side):
    if entry["special"]:
        return False
    if not entry["folder"]:
        return "files" in previous and version(entry) == previous["files"][side]
    if "children" not in previous or directory_id(entry) != previous["dirs"][side]:
        return False
    with folder.child(name) as child:
        entries = child.entries()
        children = previous["children"]
        return (entries.keys() == children.keys()
                and all(item is not None and unchanged_tree(child, key, item, children[key], side)
                        for key, item in entries.items()))


class Sync:
    def __init__(self, job, local_volume, local_path, local_root):
        self.job = job
        self.local_volume = local_volume
        self.local_path = local_path
        self.local_root = local_root
        self.conflicts = 0
        self.examples = []

    def conflict(self, path, reason, previous):
        self.conflicts += 1
        if len(self.examples) < 4:
            self.examples.append(f"„{'/'.join(path)}“ ({reason})")
        return previous

    def trash(self, folder, path, entry):
        name = path[-1]
        same_version(folder, name, entry)
        if isinstance(folder, CloudFolder):
            cloud_files.trash(folder.remote, folder.path, name)
        else:
            parent = (*self.local_path, *path[:-1])
            protected = file_manager.protected_names(self.local_volume, parent)
            with file_manager.open_trash(self.local_root, folder.mount, create=True) as trash:
                file_manager.put_in_trash(folder.fd, trash, name, folder.mount, parent, protected)

    def copy(self, parents, entries, name, side):
        source, target = parents[side], parents[1 - side]
        entry, old = entries[side], entries[1 - side]
        expected = transfer_file(source, target, name, entry, old, verify=True, merge=True)
        written = target.describe(name)
        if (written is None or written["folder"] or written["special"]
                or written["size"] != entry["size"] or file_hash(target, name, written) != expected):
            raise Conflict(f"„{name}“ konnte nach dem Abgleich nicht überprüft werden.")
        values = [None, None]
        values[side], values[1 - side] = version(entry), version(written)
        return {"files": values}

    def reconcile(self, parents, entries, path, previous):
        name = path[-1]
        left, right = entries
        if left is None and right is None:
            return None
        for entry in entries:
            if entry is not None and entry["special"]:
                if left is not None and right is not None and left["special"] != right["special"]:
                    return self.conflict(path, "Link oder Spezialdatei belegt den Namen", previous)
                self.job["skipped"] += 1
                return previous
        if left is None or right is None:
            side = int(left is None)
            current, entry = parents[side], entries[side]
            if previous is not None:
                if unchanged_tree(current, name, entry, previous, side):
                    check_current(parents[1 - side], name, None)
                    self.trash(current, path, entry)
                    return None
                if entry["folder"] or "children" in previous:
                    return self.conflict(path, "Ordner gelöscht und auf der anderen Seite verändert", previous)
            if not entry["folder"]:
                return self.copy(parents, entries, name, side)
            parents[1 - side].mkdir(name)
            entries[1 - side] = parents[1 - side].describe(name)
            left, right = entries
            if left is None or right is None:
                raise Conflict(f"„{name}“ wurde während des Abgleichs entfernt.")
        if left["folder"] != right["folder"]:
            return self.conflict(path, "Datei und Ordner haben denselben Namen", previous)
        if left["folder"]:
            return self.directory(parents, entries, path, previous)
        current = [version(left), version(right)]
        if previous is not None and "files" in previous:
            changed = [side for side in (0, 1) if current[side] != previous["files"][side]]
            if not changed:
                return previous
            if len(changed) == 1:
                return self.copy(parents, entries, name, changed[0])
        if (left["size"] == right["size"]
                and file_hash(parents[0], name, left) == file_hash(parents[1], name, right)):
            return {"files": current}
        return self.conflict(path, "unterschiedliche Dateiversionen", previous)

    def directory(self, parents, entries, path, previous):
        name = path[-1]
        old = previous.get("children", {}) if previous else {}
        identities = [directory_id(entry) for entry in entries]
        if previous and "dirs" in previous and identities != previous["dirs"]:
            # A replacement directory may contain only part of the old tree.
            # Build a new common state here rather than inferring deletions.
            old = {}
        with ExitStack() as stack:
            for parent, entry in zip(parents, entries):
                check_current(parent, name, entry)
            folders = [stack.enter_context(parent.child(name)) for parent in parents]
            lists = [folder.entries() for folder in folders]
            names = lists[0].keys() | lists[1].keys()
            blocked = case_collisions(names)
            result = {}
            for child in sorted(names | old.keys()):
                child_path = (*path, child)
                before = old.get(child)
                if transfer.internal_name(child):
                    continue
                if child in blocked:
                    after = self.conflict(child_path, "Name kollidiert bei Groß-/Kleinschreibung oder Unicode", before)
                elif not transfer.available_name(child):
                    self.job["skipped"] += 1
                    after = before
                else:
                    after = self.reconcile(folders, [items.get(child) for items in lists], child_path, before)
                if after is not None:
                    result[child] = after
        return {"dirs": identities, "children": result}


def state_directory(local_volume, local_path, local, cloud_volume, remote):
    from transfer_jobs import DIRECTORY

    if local_volume == "sata":
        filesystem = transfer.SATA_DATA.read_text().split()[1]
    else:
        filesystem = transfer.usb.volumes()[local_volume]["fsUuid"]
    cloud_path = (*remote.remote.root, *remote.path)
    cloud_parent = None
    if cloud_path:
        connection = {**remote.remote.connection, "root": ""}
        outer = cloud.Remote(cloud_volume, connection=connection)
        outer.require_directory(cloud_path)
        item = outer.item(cloud_path)
        if not item or not item["IsDir"] or cloud.unsupported(item):
            raise Conflict("Der Cloud-Ordner ist nicht verfügbar.")
        cloud_parent = item.get("ID")
    identity = [local_volume, filesystem, local_path, os.fstat(local.fd).st_ino,
                cloud_volume, cloud_path, cloud_parent]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    directory = DIRECTORY / "sync" / key
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def execute(job, progress):
    source_is_cloud = cloud.is_cloud(job["sourceVolume"])
    local_side, cloud_side = ("target", "source") if source_is_cloud else ("source", "target")
    local_volume, cloud_volume = job[f"{local_side}Volume"], job[f"{cloud_side}Volume"]
    local_path = transfer.relative_path(job[local_side])
    with ExitStack() as stack:
        local = stack.enter_context(open_folder(local_volume, job[local_side]))
        remote = stack.enter_context(open_folder(cloud_volume, job[cloud_side], hashes=True))
        local.writable()
        remote.writable()
        local_root, _ = stack.enter_context(transfer.volume_root(local_volume))
        transfer.require_mount(local_root, local.mount)
        directory = state_directory(local_volume, local_path, local, cloud_volume, remote)
        sync = Sync(job, local_volume, local_path, local_root)
        parents = (local, remote)
        lists = [parent.entries() for parent in parents]
        blocked = case_collisions(lists[0].keys() | lists[1].keys())
        for name in job["folders"]:
            before = sync.conflicts
            entries = [items.get(name) for items in lists]
            if name in blocked:
                sync.conflict((name,), "Ordnername kollidiert mit einem anderen Eintrag", None)
                continue
            if any(entry and (not entry["folder"] or entry["special"]) for entry in entries):
                sync.conflict((name,), "ausgewählter Ordner ist durch einen anderen Eintrag belegt", None)
                continue
            key = hashlib.sha256(name.encode()).hexdigest()
            state = directory / (key + ".json")
            previous = load(state, None)
            for parent, entry in zip(parents, entries):
                check_current(parent, name, entry)
            if not any(entries) and previous is None:
                job["missing"] += 1
            else:
                result = sync.reconcile(parents, entries, (name,), previous)
                if result != previous:
                    if result is None:
                        state.unlink(missing_ok=True)
                    else:
                        atomic_write(state, json.dumps(result, separators=(",", ":"), sort_keys=True))
                if sync.conflicts == before:
                    job["completed"] += 1
            progress(job)
        if sync.conflicts:
            details = ", ".join(sync.examples)
            raise Conflict(f"Konflikte: {sync.conflicts}. Betroffene Einträge bleiben erhalten. {details}.")
