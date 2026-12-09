"""Reconcile transfer folders against their last recorded state."""

import hashlib
import secrets
import json
import os
import subprocess
import unicodedata
from contextlib import ExitStack

import cloud
import cloud_files
import file_manager
import transfer
import transfer_conflicts as conflicts
from cloud_transfer import CloudFolder, file_hash, open_folder, read_bytes, same_version, transfer_file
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


def update_child(children, name, value):
    if value is None:
        children.pop(name, None)
    else:
        children[name] = value


def regular(entry):
    return entry is not None and not (entry["folder"] or entry["special"])


def versions(entries):
    return [version(entry) if entry and not entry["special"] else None for entry in entries]


def modified(folder, entry):
    if isinstance(folder, CloudFolder):
        stamp = entry["signature"][-2]
        if not stamp or stamp.startswith("2000-01-01T00:00:00"):
            return 0, 1000
        precise = folder.remote.connection["provider"] == "drive" and "." in stamp
        return entry["time"], 1 if precise else 1000
    return entry["time"], 1


def available_hashes(folder, entry):
    return entry["signature"][-1] if isinstance(folder, CloudFolder) else None


def local_hash(folder, name, entry, label, algorithm):
    if label == "QuickXorHash":
        with folder.read(name, entry) as source:
            result = subprocess.run(cloud.arguments("/dev/null", "hashsum", "quickxor", "-"),
                                    stdin=source, capture_output=True, check=True, env=cloud.rclone_environment())
        return result.stdout.partition(b" ")[0].decode()
    digest = hashlib.new(algorithm, usedforsecurity=False)
    with folder.read(name, entry) as source:
        read_bytes(source, entry["size"], digest=digest)
    return digest.hexdigest()


def compare_files(folders, name, entries, *, initial):
    if entries[0]["size"] != entries[1]["size"]:
        return False
    hashes = [available_hashes(folder, entry) for folder, entry in zip(folders, entries)]
    if hashes == [None, None]:
        return file_hash(folders[0], name, entries[0]) == file_hash(folders[1], name, entries[1])
    for label, algorithm in (("SHA-256", "sha256"), ("SHA-1", "sha1"), ("MD5", "md5"), ("QuickXorHash", None)):
        values = [item.get(label) if item is not None else None for item in hashes]
        if all(value or item is None for value, item in zip(values, hashes)):
            for side in (0, 1):
                if hashes[side] is None:
                    values[side] = local_hash(folders[side], name, entries[side], label, algorithm)
            return values[0].lower() == values[1].lower()
    if initial:
        left, right = (modified(folder, entry) for folder, entry in zip(folders, entries))
        precision = max(left[1], right[1])
        if left[0] and right[0] and left[0] // precision == right[0] // precision:
            return True
    return None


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


def local_identity(volume, folder):
    if volume == "sata":
        filesystem = transfer.SATA_DATA.read_text().split()[1]
    else:
        filesystem = transfer.usb.volumes()[volume]["fsUuid"]
    return filesystem, os.fstat(folder.fd).st_ino


def cloud_identity(volume, folder):
    path = (*folder.remote.root, *folder.path)
    if not path:
        return path, None
    outer = cloud.Remote(volume, connection={**folder.remote.connection, "root": ""})
    outer.require_directory(path[:-1])
    item = outer.item(path)
    if not item or not item["IsDir"] or cloud.unsupported(item):
        raise Conflict("Der Cloud-Ordner ist nicht verfügbar.")
    return path, item.get("ID")


def cloud_tree(folder, name):
    root = (name,)
    listings = {root: {}}
    for item in folder.remote.raw_list((*folder.path, name), recursive=True, hashes=True):
        parts = tuple(item["Path"].split("/"))
        if parts[-1] != item["Name"] or any(part in {"", ".", ".."} for part in parts):
            raise Conflict("Die Cloud hat einen ungültigen Ordnerbestand geliefert.")
        path = (*root, *parts)
        siblings = listings.setdefault(path[:-1], {})
        if parts[-1] in siblings:
            item = {"ambiguous": True}
        elif item["IsDir"]:
            listings.setdefault(path, {})
        siblings[parts[-1]] = folder.convert(item)
    for path in listings.keys() - {root}:
        entry = listings.get(path[:-1], {}).get(path[-1])
        if not entry or not (entry["folder"] or entry.get("ambiguous")):
            raise Conflict("Die Cloud hat einen unvollständigen Ordnerbestand geliefert.")
    return listings


def save_state(path, node, previous):
    if node != previous:
        if node is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write(path, json.dumps(node, separators=(",", ":"), sort_keys=True))


class Sync:
    def __init__(self, job, stack):
        from transfer_jobs import DIRECTORY

        self.job = job
        self.two_way = job["mode"] == "bisync"
        self.mirror = job.get("copyStrategy") == "mirror"
        self.first = int(self.two_way and cloud.is_cloud(job["sourceVolume"]))
        keys = ("target", "source") if self.first else ("source", "target")
        self.paths = [transfer.relative_path(job[key]) for key in keys]
        self.volumes = [job[f"{key}Volume"] for key in keys]
        self.parents = [stack.enter_context(open_folder(volume, "/".join(path), hashes=True))
                        for volume, path in zip(self.volumes, self.paths)]
        self.parents[1].writable()
        if self.two_way:
            self.parents[0].writable()
        if all(not isinstance(folder, CloudFolder) for folder in self.parents):
            source, target = self.parents
            transfer.check_local_pair(source.fd, source.mount, target.fd, target.mount, "copy")
        self.roots = [None, None]
        identities = []
        for side, (folder, volume) in enumerate(zip(self.parents, self.volumes)):
            if isinstance(folder, CloudFolder):
                identities.append(cloud_identity(volume, folder))
            else:
                identities.append(local_identity(volume, folder))
                if self.two_way or side == 1:
                    fd, _ = stack.enter_context(transfer.volume_root(volume))
                    transfer.require_mount(fd, folder.mount)
                    self.roots[side] = fd
        if self.two_way:
            filesystem, inode = identities[0]
            cloud_path, cloud_parent = identities[1]
            # Continue using the canonical local/cloud keys of existing sync pairs.
            directory = conflicts.key([self.volumes[0], filesystem, self.paths[0], inode,
                                       self.volumes[1], cloud_path, cloud_parent])
        else:
            directory = conflicts.key(["one-way", self.volumes, self.paths, identities])
        self.directory = DIRECTORY / "sync" / directory
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.total_conflicts = 0
        self.examples = []

    def begin(self, name):
        self.rows = []
        self.deletions = []
        self.source_directories = {}
        self.cloud_snapshot = {}
        self.cloud_top = None
        self.context = conflicts.key([self.directory.name, name])
        return self.directory / (hashlib.sha256(name.encode()).hexdigest() + ".json")

    def check_cloud_parent(self, path):
        # A collected listing is suitable for comparison. Check the directory
        # identities against OneDrive again before applying a change.
        if not self.cloud_snapshot:
            return
        folder = self.parents[1]
        for depth, name in enumerate(path[:-1], 1):
            parent = path[:depth]
            if parent not in self.cloud_snapshot:
                break
            expected = self.cloud_top if depth == 1 else self.cloud_snapshot[parent[:-1]][name]
            current = folder.remote.item((*folder.path, *parent))
            if (not current or not current["IsDir"] or cloud.unsupported(current)
                    or current.get("ID") != directory_id(expected)):
                raise Conflict(f"Der Cloud-Ordner „{name}“ wurde während des Abgleichs geändert.")

    def conflict_row(self, path, reason, entries, choices=()):
        ui_entries = entries[::-1] if self.first else entries
        return conflicts.row(self.context, self.job, path, ui_entries, versions(ui_entries), reason, list(choices))

    def conflict(self, path, reason, entries, previous, choices=()):
        row = self.conflict_row(path, reason, entries, choices)
        self.rows.append(row)
        if len(self.examples) < 4:
            self.examples.append(row)
        self.total_conflicts += 1
        return previous

    def protected(self, side, path):
        return file_manager.protected_names(self.volumes[side], (*self.paths[side], *path[:-1]))

    def restorable_path(self, side, path):
        relative = "/".join((*self.paths[side], *path[:-1]))
        try:
            transfer.relative_path(relative)
        except ValueError:
            return False
        return True

    def trash(self, folder, path, entry, side):
        name = path[-1]
        if not self.restorable_path(side, path):
            raise Conflict("Der Pfad ist zu lang, um den Eintrag aus dem Papierkorb wiederherzustellen.")
        same_version(folder, name, entry)
        if isinstance(folder, CloudFolder):
            cloud_files.trash(folder.remote, folder.path, name,
                              before_move=lambda: same_version(folder, name, entry))
        else:
            parent = (*self.paths[side], *path[:-1])
            with file_manager.open_trash(self.roots[side], folder.mount, create=True) as trash:
                file_manager.put_in_trash(folder.fd, trash, name, folder.mount, parent, self.protected(side, path))

    def publish_archived(self, target, stage, path, entry, side):
        name = path[-1]
        same_version(target, name, entry)
        if not isinstance(target, CloudFolder):
            def write_replacement(slot, filename):
                transfer.rename_new(stage.fd, name, slot, filename)

            return file_manager.replace_file_with_archive(
                write_replacement, self.roots[side], target.fd, (*self.paths[side], *path[:-1]), name,
                target.mount, entry["signature"], self.protected(side, path))

        item_id = file_manager.new_trash_id()
        archived = False
        try:
            cloud_files.trash(target.remote, target.path, name, item_id=item_id,
                              before_move=lambda: same_version(target, name, entry))
            archived = True
            target.publish(stage, name, None)
        except (Conflict, OSError, subprocess.SubprocessError) as exc:
            try:
                if archived or target.describe(name) is None:
                    cloud_files.restore_or_purge(target.remote, item_id, "restore")
            except (Conflict, OSError, subprocess.SubprocessError):
                raise Conflict(f"„{name}“ konnte nicht ersetzt werden. Prüfe den Papierkorbeintrag ({item_id}).") from exc
            raise

    def copy(self, parents, entries, path, side, *, archive=False):
        self.check_cloud_parent(path)
        name = path[-1]
        source, target = parents[side], parents[1 - side]
        entry, old = entries[side], entries[1 - side]

        def publish(stage):
            check_current(source, name, entry)
            self.publish_archived(target, stage, path, old, 1 - side)

        transfer_file(source, target, name, entry, old, verify=False, merge=True, publish=publish if archive else None)
        written = target.describe(name)
        if not regular(written) or written["size"] != entry["size"]:
            raise Conflict(f"„{name}“ konnte nach dem Abgleich nicht überprüft werden.")
        values = [None, None]
        values[side], values[1 - side] = version(entry), version(written)
        return {"files": values}

    def choose_side(self, parents, entries, policy):
        if policy == "source":
            return self.first
        if policy == "target":
            return 1 - self.first
        if policy == "newer":
            left, right = (modified(folder, entry) for folder, entry in zip(parents, entries))
            if left[0] and right[0] and abs(left[0] - right[0]) >= max(left[1], right[1]):
                return int(left[0] < right[0])
        return None

    def decide(self, parents, entries, path, side):
        if not self.two_way and side == 1:
            return {"files": versions(entries), "keptTarget": True}
        return self.copy(parents, entries, path, side, archive=True)

    def can_replace(self, parents, entries, path, side):
        target = 1 - side
        if not self.two_way and side == 1:
            return True
        if not self.restorable_path(target, path):
            return False
        if isinstance(parents[target], CloudFolder):
            return True
        return (path[-1] not in self.protected(target, path)
                and entries[target]["info"].st_dev == os.fstat(self.roots[target]).st_dev)

    def file_conflict(self, parents, entries, path, previous, reason):
        choices = [choice for choice, side in (("source", self.first), ("target", 1 - self.first))
                   if (not self.mirror or side == 0) and self.can_replace(parents, entries, path, side)]
        winner = self.choose_side(parents, entries, self.job.get("conflictPolicy"))
        if winner is not None and self.can_replace(parents, entries, path, winner):
            self.job["resolvedConflicts"] = self.job.get("resolvedConflicts", 0) + 1
            return self.decide(parents, entries, path, winner)
        return self.conflict(path, reason, entries, previous, choices)

    def regular_files(self, parents, entries, path, previous):
        current = versions(entries)
        if previous is not None and "files" in previous:
            changed = [side for side in (0, 1) if current[side] != previous["files"][side]]
            if not changed and not (self.mirror and previous.get("keptTarget")):
                return previous
            if len(changed) == 1 and (self.two_way or changed == [0]):
                return self.copy(parents, entries, path, changed[0])
        equal = compare_files(parents, path[-1], entries, initial=previous is None or "files" not in previous)
        if equal:
            return {"files": current}
        reason = "gemeinsame Dateiversion nicht belegbar" if equal is None else "unterschiedliche Dateiversionen"
        return self.file_conflict(parents, entries, path, previous, reason)

    def reconcile(self, parents, entries, path, previous, checkpoint):
        left, right = entries
        if left is None and right is None:
            return None
        if any(entry and entry["special"] for entry in entries):
            if self.mirror or any(entry and entry.get("ambiguous") for entry in entries) or left and right:
                return self.conflict(path, "Link, Spezialdatei oder mehrdeutiger Name", entries, previous)
            self.job["skipped"] += 1
            return previous
        name = path[-1]
        if not self.two_way and left is None:
            if self.mirror:
                try:
                    snapshot = self.deletion_tree(parents[1], path, right)
                except Conflict as exc:
                    return self.conflict(path, str(exc), entries, previous)
                self.deletions.append((path, snapshot))
            return None
        if left is None or right is None:
            side = int(left is None)
            current, entry = parents[side], entries[side]
            if self.two_way and previous is not None:
                if unchanged_tree(current, name, entry, previous, side):
                    self.check_cloud_parent(path)
                    check_current(parents[1 - side], name, None)
                    self.trash(current, path, entry, side)
                    return None
                if entry["folder"] or "children" in previous:
                    return self.conflict(path, "Ordner gelöscht und auf der anderen Seite verändert", entries, previous)
            if not entry["folder"]:
                return self.copy(parents, entries, path, side)
            self.check_cloud_parent(path)
            if self.cloud_snapshot and isinstance(current, CloudFolder):
                check_current(current, name, entry)
            parents[1 - side].mkdir(name)
            entries[1 - side] = parents[1 - side].describe(name)
            left, right = entries
            if left is None or right is None:
                raise Conflict(f"„{name}“ wurde während des Abgleichs entfernt.")
        if left["folder"] != right["folder"]:
            return self.conflict(path, "Datei und Ordner haben denselben Namen", entries, previous)
        if left["folder"]:
            return self.match_directory(parents, entries, path, previous, checkpoint)
        return self.regular_files(parents, entries, path, previous)

    def match_directory(self, parents, entries, path, previous, checkpoint):
        name = path[-1]
        identities = [directory_id(entry) for entry in entries]
        old = previous["children"] if previous and previous.get("dirs") == identities else {}
        if self.mirror:
            self.source_directories[path] = entries[0]["signature"]
        snapshot = self.cloud_snapshot.get(path)
        with ExitStack() as stack:
            check_current(parents[0], name, entries[0])
            if snapshot is None:
                check_current(parents[1], name, entries[1])
            folders = [stack.enter_context(parent.child(name)) for parent in parents]
            lists = [folders[0].entries(), folders[1].entries() if snapshot is None else snapshot]
            names = lists[0].keys() | lists[1].keys()
            blocked = case_collisions(names)
            children = old.copy()
            result = {"dirs": identities, "children": children}
            checkpoint(result)
            for child in sorted(names | old.keys()):
                if transfer.internal_name(child):
                    continue
                child_path = (*path, child)
                before = old.get(child)
                items = [listing.get(child) for listing in lists]
                if child in blocked:
                    after = self.conflict(child_path, "Name kollidiert bei Groß-/Kleinschreibung oder Unicode", items, before)
                elif not transfer.available_name(child):
                    after = self.conflict(child_path, "Name kann nicht sicher übertragen werden", items, before) if self.mirror else before
                    self.job["skipped"] += 1
                else:
                    if any(child in listing and listing[child] is None for listing in lists):
                        raise Conflict(f"„{child}“ wurde während des Abgleichs entfernt.")

                    def checkpoint_child(value):
                        update_child(children, child, value)

                    after = self.reconcile(folders, items, child_path, before, checkpoint_child)
                update_child(children, child, after)
        return result

    def deletion_tree(self, target, path, entry):
        name = path[-1]
        if entry is None or entry["special"] or not transfer.available_name(name) or not self.restorable_path(1, path):
            raise Conflict(f"„{'/'.join(path)}“ kann nicht sicher in den Papierkorb gelegt werden.")
        if not isinstance(target, CloudFolder):
            if name in self.protected(1, path) or entry["info"].st_dev != os.fstat(self.roots[1]).st_dev:
                raise Conflict(f"„{'/'.join(path)}“ ist ein verwalteter Eintrag oder liegt in einem anderen Subvolume.")
            with file_manager.entry(target.fd, name, target.mount):
                pass
        check_current(target, name, entry)
        children = None
        if entry["folder"]:
            with target.child(name) as child:
                items = child.entries()
                if case_collisions(items):
                    raise Conflict(f"„{'/'.join(path)}“ enthält mehrdeutige Namen.")
                children = {key: self.deletion_tree(child, (*path, key), item) for key, item in items.items()}
        return entry["signature"], children

    def open_path(self, stack, side, path, state):
        folder = self.parents[side]
        for index, name in enumerate(path):
            if index:
                state = state["children"].get(name)
            entry = folder.describe(name)
            if (not entry or not entry["folder"] or entry["special"] or not state
                    or state.get("dirs", [None, None])[side] != directory_id(entry)):
                raise Conflict(f"Der Ordner „{name}“ ist nicht mehr verfügbar oder wurde ersetzt.")
            if self.mirror and side == 0 and self.source_directories.get(path[:index + 1], entry["signature"]) != entry["signature"]:
                raise Conflict(f"Der Quellordner „{name}“ wurde vor dem Spiegeln geändert.")
            folder = stack.enter_context(folder.child(name))
            if "info" in entry and not os.path.samestat(os.fstat(folder.fd), entry["info"]):
                raise Conflict(f"Der Ordner „{name}“ wurde während des Abgleichs geändert.")
        return folder

    def delete_extras(self, result):
        for apply in (False, True):
            for path, snapshot in self.deletions:
                with ExitStack() as stack:
                    source, target = [self.open_path(stack, side, path[:-1], result) for side in (0, 1)]
                    name = path[-1]
                    check_current(source, name, None)
                    if name in case_collisions(source.entries().keys() | {name}):
                        raise Conflict(f"Der Name „{name}“ kollidiert mit einem neuen Quelleintrag.")
                    entry = target.describe(name)
                    if self.deletion_tree(target, path, entry) != snapshot:
                        raise Conflict(f"„{'/'.join(path)}“ wurde vor dem Spiegeln geändert.")
                    if apply:
                        self.trash(target, path, entry, 1)

    def run_folder(self, name, entries, blocked):
        state = self.begin(name)
        previous = load(state, None)
        result = previous
        complete = False

        def checkpoint(node):
            nonlocal result
            result = node

        try:
            if (self.two_way and self.parents[1].remote.connection["provider"] == "onedrive"
                    and name not in blocked and all(entry and entry["folder"] and not entry["special"] for entry in entries)):
                self.cloud_snapshot = cloud_tree(self.parents[1], name)
                self.cloud_top = entries[1]
            for parent, entry in zip(self.parents, entries):
                if not entry or not entry["special"]:
                    check_current(parent, name, entry)
            if name in blocked:
                self.conflict((name,), "Ordnername kollidiert mit einem anderen Eintrag", entries, previous)
            elif any(entry and (not entry["folder"] or entry["special"]) for entry in entries):
                self.conflict((name,), "ausgewählter Ordner ist durch einen anderen Eintrag belegt", entries, previous)
            elif entries[0] is None and (not self.two_way or entries[1] is None and previous is None):
                self.job["missing"] += 1
                return
            else:
                result = self.reconcile(self.parents, entries, (name,), previous, checkpoint)
                if self.mirror and not self.rows:
                    self.delete_extras(result)
            complete = True
        finally:
            save_state(state, result, previous)
            conflicts.record(self.context, self.rows, complete=complete)
        if not self.rows:
            self.job["completed"] += 1

    def resolve(self, decision):
        row = conflicts.lookup(decision["id"], decision["revision"])
        path = row["path"]
        state = self.begin(path[0])
        if row["context"] != self.context:
            raise Conflict(conflicts.STALE)
        node = load(state, None)
        name = path[-1]
        replacement = None
        with ExitStack() as stack:
            folders = [self.open_path(stack, side, tuple(path[:-1]), node) for side in (0, 1)]
            entries = [folder.describe(name) for folder in folders]
            sides = [self.first, 1 - self.first]
            if all(map(regular, entries)):
                choices = [choice for choice, side in zip(("source", "target"), sides)
                           if (not self.mirror or side == 0) and self.can_replace(folders, entries, path, side)]
                replacement = self.conflict_row(path, row["reason"], entries, choices)
            if not replacement or replacement["revision"] != row["revision"]:
                conflicts.replace(row, replacement)
                raise Conflict(conflicts.STALE)
            target = node
            for segment in path[1:-1]:
                target = target.get("children", {}).get(segment) if target else None
            if not target or "children" not in target or decision["choice"] not in replacement["choices"]:
                raise Conflict(conflicts.STALE)
            resolved = self.decide(folders, entries, path, self.first if decision["choice"] == "source" else 1 - self.first)
            target["children"][name] = resolved
            atomic_write(state, json.dumps(node, separators=(",", ":"), sort_keys=True))
        conflicts.replace(row)
        self.job["completed"] = 1


def execute(job, progress):
    with ExitStack() as stack:
        sync = Sync(job, stack)
        if job.get("resolution"):
            sync.resolve(job["resolution"])
            progress(job)
            return
        lists = [parent.entries() for parent in sync.parents]
        blocked = case_collisions(lists[0].keys() | lists[1].keys())
        for name in job["folders"]:
            entries = [items.get(name) for items in lists]
            sync.run_folder(name, entries, blocked)
            progress(job)
        if sync.total_conflicts:
            job["conflicts"] = sync.total_conflicts
            label = "Ein offener Konflikt" if sync.total_conflicts == 1 else f"{sync.total_conflicts} offene Konflikte"
            examples = ", ".join(f"„{'/'.join(row['path'])}“" for row in sync.examples)
            raise Conflict(f"{label}. {examples}. Details unter „Transferkonflikte“.")
