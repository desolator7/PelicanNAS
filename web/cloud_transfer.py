"""Stream folder transfers with a cloud endpoint through the existing transfer worker."""

import hashlib
import os
import secrets
import shutil
import stat
import time
from contextlib import ExitStack, contextmanager

import cloud
import transfer
from file_stream import BLOCK
from nas_common import Conflict


class LocalFolder:
    def __init__(self, fd, mount):
        self.fd = fd
        self.mount = mount

    def entries(self):
        return {name: self.describe(name) for name in sorted(os.listdir(self.fd))}

    def describe(self, name):
        info = transfer.entry_info(self.fd, name)
        if info is None:
            return None
        folder = stat.S_ISDIR(info.st_mode)
        return {"folder": folder, "size": info.st_size, "time": info.st_mtime_ns // 10**6,
                "signature": transfer.version(info), "info": info,
                "special": not (folder or stat.S_ISREG(info.st_mode))}

    @contextmanager
    def child(self, name):
        with transfer.directory(self.fd, name, self.mount) as fd:
            yield LocalFolder(fd, self.mount)

    @contextmanager
    def stage(self, name, *, reuse=False):
        with transfer.staging(self.fd, name, self.mount, reuse=reuse) as fd:
            if reuse and os.fstat(fd).st_mode & 0o077:
                raise Conflict("Der Zwischenordner des pausierten Transfers ist nicht privat.")
            preserve = reuse
            try:
                yield LocalFolder(fd, self.mount)
                preserve = False
            except transfer.TransferControl as exc:
                preserve = str(exc) == "pause"
                raise
            finally:
                if not preserve:
                    for remaining in os.listdir(fd):
                        remove_staged(fd, remaining)

    @contextmanager
    def read(self, name, entry):
        with transfer.opened(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, parent=self.fd) as fd:
            transfer.require_mount(fd, self.mount)
            if transfer.version(os.fstat(fd)) != entry["signature"]:
                raise Conflict(f"„{name}“ wurde während des Transfers geändert.")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                yield handle
            if transfer.version(os.fstat(fd)) != entry["signature"]:
                raise Conflict(f"„{name}“ wurde während des Transfers geändert.")

    @contextmanager
    def write(self, name, entry):
        with transfer.opened(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, parent=self.fd) as fd:
            with os.fdopen(fd, "wb", closefd=False) as handle:
                yield handle
            if entry["time"] > 0:
                stamp = entry["time"] * 10**6
                os.utime(fd, ns=(stamp, stamp))
            os.fsync(fd)

    def publish(self, stage, name, old):
        if old is None:
            transfer.rename_new(stage.fd, name, self.fd, name)
        else:
            with transfer.opened(name, os.O_RDWR | os.O_NOFOLLOW, parent=stage.fd) as fd:
                transfer.preserve_permissions(self.fd, name, old["info"], fd)
            os.replace(name, name, src_dir_fd=stage.fd, dst_dir_fd=self.fd)
        os.fsync(self.fd)

    def mkdir(self, name):
        os.mkdir(name, 0o777, dir_fd=self.fd)
        os.fsync(self.fd)

    def writable(self):
        transfer.require_writable(self.fd)

    def fingerprint(self):
        digest = hashlib.sha256()
        transfer.walk(self.fd, self.mount, None, None, digest=digest)
        return digest


class CloudFolder:
    def __init__(self, remote, path, *, hashes=False):
        self.remote = remote
        self.path = path
        self.hashes = hashes

    def convert(self, item):
        if item is None:
            return None
        if item.get("ambiguous"):
            if self.hashes:
                return {"folder": False, "special": True, "ambiguous": True}
            raise Conflict("In einem Cloud-Ordner sind mehrere Einträge mit demselben Namen vorhanden.")
        folder = item["IsDir"]
        modified = cloud.timestamp(item)
        signature = (folder, item.get("ID"), item["Size"], modified)
        if self.hashes:
            signature += (item.get("ModTime"), item.get("Hashes", {}))
        return {"folder": folder, "size": item["Size"], "time": modified,
                "signature": signature,
                "special": cloud.unsupported(item)}

    def entries(self):
        items = self.remote.entries(self.path, include_internal=True, hashes=self.hashes)
        return {name: self.convert(item) for name, item in items.items()}

    def describe(self, name):
        return self.convert(self.remote.item((*self.path, name), hashes=self.hashes))

    @contextmanager
    def child(self, name):
        yield CloudFolder(self.remote, (*self.path, name), hashes=self.hashes)

    @contextmanager
    def stage(self, name):
        path = (*self.path, name)
        self.remote.mkdir(path, new=True)
        try:
            yield CloudFolder(self.remote, path, hashes=self.hashes)
        finally:
            try:
                self.remote.discard(path)
            except Conflict:
                pass

    @contextmanager
    def read(self, name, entry):
        with self.remote.cat((*self.path, name)) as handle:
            yield handle
        current = self.describe(name)
        if current is None or current["signature"] != entry["signature"]:
            raise Conflict(f"„{name}“ wurde während des Transfers geändert.")

    @contextmanager
    def write(self, name, entry):
        path = (*self.path, name)
        with self.remote.put(path, entry["size"]) as handle:
            yield handle
        if entry["time"] > 0:
            self.remote.set_time(path, entry["time"])

    def publish(self, stage, name, old):
        if old:
            same_version(self, name, old)
        self.remote.move((*stage.path, name), (*self.path, name), replace=old is not None)

    def mkdir(self, name):
        self.remote.mkdir((*self.path, name), new=True)

    def writable(self):
        self.remote.writable()

    def fingerprint(self):
        result = {}
        for name, entry in self.entries().items():
            check_name(name, entry, strict=True)
            with self.child(name) as child:
                nested = child.fingerprint() if entry["folder"] else None
            result[name] = (entry["signature"], nested)
        return result


@contextmanager
def open_folder(volume, path, *, hashes=False):
    if cloud.is_cloud(volume):
        remote = cloud.Remote(volume)
        parts = cloud.path_parts(path)
        remote.require_directory(parts)
        yield CloudFolder(remote, parts, hashes=hashes)
    else:
        with transfer.location(volume, path) as (fd, mount):
            yield LocalFolder(fd, mount)


def check_name(name, entry, strict):
    if entry["special"] or not transfer.available_name(name):
        if strict:
            raise Conflict(f"„{name}“ ist ein Link, ein Systemeintrag oder eine Spezialdatei. Die Quelle bleibt erhalten.")
        return False
    return True


def same_version(folder, name, original):
    current = folder.describe(name)
    if current is None or current["signature"] != original["signature"]:
        raise Conflict(f"„{name}“ wurde während des Transfers geändert.")


def read_bytes(source, size, destination=None, digest=None):
    seen = 0
    while block := source.read(BLOCK):
        seen += len(block)
        if seen > size:
            raise Conflict("Die Dateigröße hat sich während des Transfers geändert.")
        if destination is not None:
            destination.write(block)
        if digest is not None:
            digest.update(block)
    if seen != size:
        raise Conflict("Eine Datei wurde unvollständig übertragen.")


def file_hash(folder, name, entry):
    digest = hashlib.sha256()
    with folder.read(name, entry) as incoming:
        read_bytes(incoming, entry["size"], digest=digest)
    return digest.digest()


def transfer_file(source, target, name, entry, old, verify, merge, on_hash=None, publish=None):
    stage_name = transfer.STAGING_PREFIX + secrets.token_hex(8)
    with ExitStack() as stack:
        stage = stack.enter_context(target.stage(stage_name)) if merge else target
        expected = hashlib.sha256() if verify else None
        with source.read(name, entry) as incoming, stage.write(name, entry) as outgoing:
            read_bytes(incoming, entry["size"], outgoing, expected)
        written = stage.describe(name)
        if not written or written["size"] != entry["size"]:
            raise Conflict(f"„{name}“ wurde unvollständig übertragen.")
        if verify:
            actual = file_hash(stage, name, written)
            if on_hash is not None:
                on_hash(expected.hexdigest(), actual.hex())
            if actual != expected.digest():
                raise Conflict(f"Die Überprüfung von „{name}“ ist fehlgeschlagen.")
        if publish is not None:
            publish(stage)
        elif merge:
            target.publish(stage, name, old)
    return expected.digest() if expected is not None else None


def copy_tree(source, target, *, merge, verify, hashes=None, parent=(), on_file=None, report=None):
    skipped = 0
    existing = target.entries() if merge else {}
    for name, entry in source.entries().items():
        if entry is None:
            raise Conflict(f"„{name}“ wurde während des Transfers entfernt.")
        if not check_name(name, entry, verify):
            skipped += 1
            continue
        old = existing.get(name)
        if old and (old["special"] or old["folder"] != entry["folder"]):
            raise Conflict(f"Am Ziel kollidiert ein Eintrag mit „{name}“.")
        if entry["folder"]:
            if old is None:
                target.mkdir(name)
            with source.child(name) as src, target.child(name) as dst:
                skipped += copy_tree(src, dst, merge=merge, verify=verify, hashes=hashes,
                                     parent=(*parent, name), on_file=on_file, report=report)
        elif (old is None or old["size"] != entry["size"] or not (old["time"] and entry["time"])
              or abs(old["time"] - entry["time"]) > 1000):
            def on_hash(expected, actual):
                report.file((*parent, name), entry["size"], expected, actual)

            digest = transfer_file(source, target, name, entry, old, verify, merge,
                                   on_hash if report is not None else None)
            if on_file is not None:
                on_file(entry["size"])
            if hashes is not None:
                hashes[(*parent, name)] = digest
    return skipped


def onedrive_manifest(source):
    manifest = {}
    for item in source.remote.raw_list(source.path, recursive=True):
        parts = tuple(item["Path"].split("/"))
        if not all(map(transfer.available_name, parts)) or cloud.unsupported(item):
            return None
        if parts in manifest:
            raise Conflict("Im OneDrive-Ordner gibt es mehrere Einträge mit demselben Pfad.")
        is_dir = item["IsDir"]
        manifest[parts] = (is_dir, item.get("ID"), None if is_dir else item["Size"],
                           None if is_dir else cloud.timestamp(item))
    return manifest


def verify_staged_folder(target, manifest):
    remaining = set(manifest)
    for folder, directories, files, fd in os.fwalk(".", dir_fd=target.fd, follow_symlinks=False):
        transfer.require_mount(fd, target.mount)
        parts = () if folder == "." else tuple(folder[2:].split("/"))
        for name in (*directories, *files):
            path = (*parts, name)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            expected = manifest.get(path)
            is_dir = stat.S_ISDIR(info.st_mode)
            if (not expected or is_dir != expected[0]
                    or not is_dir and (not stat.S_ISREG(info.st_mode) or info.st_size != expected[2])):
                raise Conflict("Der Zwischenordner stimmt nicht mit dem OneDrive-Ordner überein.")
            remaining.remove(path)
    if remaining:
        raise Conflict("Im Zwischenordner fehlen Dateien oder Unterordner.")


def remove_staged(fd, name):
    info = transfer.entry_info(fd, name)
    if info is not None:
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)


def keep_reusable(folder, manifest, parent=()):
    files = size = 0
    for name, item in folder.entries().items():
        path = (*parent, name)
        expected = manifest.get(path)
        if item and expected and not item["special"]:
            is_dir, _, length, modified = expected
            if is_dir and item["folder"]:
                with folder.child(name) as subfolder:
                    child_files, child_size = keep_reusable(subfolder, manifest, path)
                files += child_files
                size += child_size
                continue
            if (not is_dir and not item["folder"] and item["size"] == length
                    and modified > 0 and item["time"] == modified and item["info"].st_nlink == 1):
                files += 1
                size += length
                continue
        remove_staged(folder.fd, name)
    return files, size


def copy_onedrive(source, target, report, *, reuse=False):
    report("listing")
    manifest = onedrive_manifest(source)
    if manifest is None:
        if reuse and target.entries():
            # The individual transfer path cannot publish over files in a
            # partial target. Keep the saved work and report the obstacle.
            raise Conflict("Der pausierte Ordner enthält besondere Einträge. Der Zwischenordner bleibt erhalten.")
        # Preserve the individual transfer checks for special entries.
        started = last_report = time.monotonic()
        files = size = 0
        report("copying")

        def file_done(length):
            nonlocal files, size, last_report
            files += 1
            size += length
            now = time.monotonic()
            if now - last_report >= 2:
                report("copying", files, size, speed=int(size / (now - started)))
                last_report = now

        skipped = copy_tree(source, target, merge=False, verify=False, on_file=file_done)
        report("verifying", files, size)
        return skipped
    sizes = [item[2] for item in manifest.values() if not item[0]]
    total_files, total_bytes = len(sizes), sum(sizes)
    reused_files, reused_bytes = keep_reusable(target, manifest) if reuse else (0, 0)

    def report_stats(stats):
        report("copying", min(total_files, reused_files + int(stats.get("transfers", 0))),
               min(total_bytes, reused_bytes + int(stats.get("bytes", 0))), int(stats.get("speed", 0)),
               total_files=total_files, total_bytes=total_bytes, reused_files=reused_files, reused_bytes=reused_bytes)

    report_stats({})
    source.remote.copy_folder(source.path, target.fd, report_stats)
    report("verifying", total_files, total_bytes, total_files=total_files, total_bytes=total_bytes,
           reused_files=reused_files, reused_bytes=reused_bytes)
    if onedrive_manifest(source) != manifest:
        raise Conflict("Der OneDrive-Ordner wurde während des Transfers geändert.")
    verify_staged_folder(target, manifest)
    if transfer.LIBC.syncfs(target.fd):
        raise Conflict("Das Ziel konnte nicht sicher auf SATA 1 geschrieben werden.")
    return 0


def folder_progress(job, progress, name):
    previous = job.get("progress", {})
    previous_files, previous_bytes = previous.get("files", 0), previous.get("bytes", 0)
    already_reported = previous.get("folder") == name and previous.get("phase") != "published"
    if already_reported:
        previous_files -= previous["folderFiles"]
        previous_bytes -= previous["folderBytes"]

    def report(phase, files=0, size=0, speed=0, *, total_files=None, total_bytes=None, reused_files=0, reused_bytes=0):
        job["progress"] = {"phase": phase, "folder": name, "files": previous_files + files,
                           "bytes": previous_bytes + size, "speed": speed, "folderFiles": files,
                           "folderBytes": size, "folderTotalFiles": total_files, "folderTotalBytes": total_bytes,
                           "reusedFiles": reused_files, "reusedBytes": reused_bytes}
        progress(job)

    return report


def remove_cloud_tree(folder, manifest):
    # Delete only the entries present in the verified manifest. rmdir must fail
    # if another client added anything or the provider hides an unexportable item.
    for name, (signature, children) in manifest.items():
        same_version(folder, name, {"signature": signature})
        if children is not None:
            with folder.child(name) as child:
                remove_cloud_tree(child, children)
        folder.remote.remove((*folder.path, name), children is not None)


def verify_held_tree(folder, original, held, hashes, parent=()):
    if original.keys() != held.keys():
        raise Conflict("Die Quellordner haben sich während des Verschiebens geändert.")
    for name, (signature, children) in original.items():
        actual_signature, actual_children = held[name]
        if signature[0] != actual_signature[0] or (children is None and signature[2] != actual_signature[2]):
            raise Conflict(f"„{name}“ wurde während des Verschiebens geändert.")
        if children is None:
            if hashes is None:
                unchanged = actual_signature[3] == signature[3]
            else:
                current = {"signature": actual_signature, "size": signature[2]}
                unchanged = file_hash(folder, name, current) == hashes[(*parent, name)]
            if not unchanged:
                raise Conflict(f"„{name}“ wurde während des Verschiebens geändert.")
        else:
            with folder.child(name) as child:
                verify_held_tree(child, children, actual_children, hashes, (*parent, name))


def remove_cloud_source(parent, name, original, stage_name, hashes):
    remote = parent.remote
    holding = (*parent.path, stage_name)
    initial = (*parent.path, name)
    moved = (*holding, name)
    remote.mkdir(holding, new=True)
    try:
        remote.move(initial, moved)
        source = CloudFolder(remote, moved)
        held = source.fingerprint()
        verify_held_tree(source, original, held, hashes, (name,))
        remove_cloud_tree(source, held)
        remote.remove(moved, True)
    except Conflict as exc:
        try:
            if remote.item(moved) and not remote.item(initial):
                remote.move(moved, initial)
        except Conflict:
            pass
        raise Conflict(f"„{name}“ wurde kopiert. Die Quelle konnte nicht vollständig entfernt werden. "
                       f"Prüfe „{name}“ und den Ablageordner „{stage_name}“. {exc}") from exc
    finally:
        try:
            remote.remove(holding, True)
        except Conflict:
            pass


def transfer_folder(job, name, source, target, report=None, hash_report=None):
    merge = job["mode"] == "sync"
    move = job["mode"] == "move"
    verify = move and job.get("verify", True)
    stage_name = transfer.STAGING_PREFIX + job["id"]
    with source.child(name) as src:
        if move and isinstance(src, LocalFolder) and os.fstat(source.fd).st_dev != os.fstat(src.fd).st_dev:
            raise Conflict("Ein Btrfs-Subvolume kann hier nicht verschoben werden.")
        if merge:
            old = target.describe(name)
            if old and (not old["folder"] or old["special"]):
                raise Conflict(f"„{name}“ existiert bereits als Datei im Ziel.")
            if not old:
                target.mkdir(name)
            with target.child(name) as dst:
                return copy_tree(src, dst, merge=True, verify=False)
        if target.describe(name):
            raise Conflict(f"„{name}“ existiert bereits im Ziel.")
        before = src.fingerprint() if move else None
        hashes = {} if verify and isinstance(src, CloudFolder) else None
        reuse = report is not None and job.get("resume") and target.describe(stage_name) is not None
        staging = target.stage(stage_name, reuse=True) if reuse else target.stage(stage_name)
        with staging as stage:
            if not reuse or stage.describe(name) is None:
                stage.mkdir(name)
            with stage.child(name) as dst:
                skipped = (copy_onedrive(src, dst, report, reuse=reuse) if report is not None
                           else copy_tree(src, dst, merge=False, verify=verify, hashes=hashes,
                                          parent=(name,), report=hash_report))
            if move:
                after = src.fingerprint()
                equal = before.digest() == after.digest() if isinstance(src, LocalFolder) else before == after
                if not equal:
                    raise Conflict(f"„{name}“ wurde während des Transfers geändert.")
                if hash_report is not None:
                    hash_report.sync()
            target.publish(stage, name, None)
        if move:
            if isinstance(target, LocalFolder) and transfer.LIBC.syncfs(target.fd):
                raise Conflict("Das Ziel konnte nicht sicher auf den Datenträger geschrieben werden.")
            if isinstance(src, LocalFolder):
                try:
                    transfer.remove_source(source.fd, name, src.fd, src.mount, stage_name, before)
                except (Conflict, OSError) as exc:
                    raise Conflict(f"„{name}“ wurde kopiert. Entfernen der Quelle fehlgeschlagen: {exc}") from exc
            else:
                remove_cloud_source(source, name, before, stage_name, hashes)
        return skipped


def execute(job, progress, hash_report=None):
    with ExitStack() as stack:
        source = stack.enter_context(open_folder(job["sourceVolume"], job["source"]))
        target = stack.enter_context(open_folder(job["targetVolume"], job["target"]))
        target.writable()
        if job["mode"] == "move":
            source.writable()
        finished = job.get("publishedFolders", job["folders"][:job["completed"]]) if job.get("resume") else ()
        selected = []
        job["missing"] = 0
        for name in (name for name in job["folders"] if name not in finished):
            entry = source.describe(name)
            if entry is None and job.get("savedJob"):
                job["missing"] += 1
            elif entry is None or not entry["folder"] or entry["special"]:
                raise Conflict(f"Der Quellordner „{name}“ ist nicht verfügbar.")
            else:
                selected.append(name)
        if not selected:
            return
        if job.get("dated"):
            if not job.get("resume") or target.describe(job["dated"]) is None:
                target.mkdir(job["dated"])
            target = stack.enter_context(target.child(job["dated"]))
        if job["mode"] != "sync":
            selected = transfer.new_targets(job, selected, target.describe)
        batch = (job["mode"] == "copy" and job["targetVolume"] == "sata"
                 and isinstance(source, CloudFolder) and source.remote.connection["provider"] == "onedrive")
        if batch:
            job["canControl"] = True
            job["publishedFolders"] = list(finished)
        for name in selected:
            report = folder_progress(job, progress, name) if batch else None
            job["skipped"] += transfer_folder(job, name, source, target, report, hash_report)
            job["completed"] += 1
            if batch:
                job["publishedFolders"].append(name)
                job["progress"]["phase"] = "published"
            progress(job)
