"""Cloud implementation of the web file-manager protocol."""

import heapq
import json
import secrets
import time
import zipfile

import cloud
import file_manager as files
from file_stream import ChunkedArchive, copy_bytes, message
from nas_common import Conflict
from transfer import STAGING_PREFIX, TRASH_DIRECTORY

TRASH = (TRASH_DIRECTORY,)


def require_item(remote, path):
    item = remote.item(path)
    if not item or cloud.unsupported(item):
        raise Conflict(f"„{path[-1]}“ ist in der Cloud nicht verfügbar.")
    return item


def stage_directory(remote, parent):
    stage = (*parent, STAGING_PREFIX + secrets.token_hex(12))
    remote.mkdir(stage, new=True)
    return stage


def clear_stage(remote, stage):
    try:
        remote.discard(stage)
    except Conflict:
        # A failed cleanup must not hide the transfer error or undo a published file.
        pass


def publish_upload(remote, target, length, source, reply):
    remote.require_new(target)
    stage = stage_directory(remote, target[:-1])
    try:
        staged = (*stage, "file")
        with remote.put(staged, length) as output:
            reply({"continue": True})
            copy_bytes(source, output, length)
        if require_item(remote, staged)["Size"] != length:
            raise Conflict("Die hochgeladene Datei hat eine unerwartete Größe.")
        remote.move(staged, target)
    finally:
        clear_stage(remote, stage)


def list_files(remote, parent, request):
    after = request.get("after", "")
    if after:
        cloud.name(after)
    query = files.name_filter(request)
    entries = []
    for name, item in remote.entries(parent).items():
        if name <= after or query not in name.casefold():
            continue
        try:
            cloud.name(name)
        except ValueError:
            continue
        if item.get("ambiguous"):
            entries.append({"name": name, "error": "In der Cloud sind mehrere Einträge mit diesem Namen vorhanden."})
        elif not cloud.unsupported(item):
            folder = item["IsDir"]
            entries.append({"name": name, "folder": folder, "size": None if folder else item["Size"],
                            "modified": cloud.timestamp(item), "protected": False})
    page = heapq.nsmallest(files.PAGE + 1, entries, key=lambda item: item["name"])
    return {"entries": page[:files.PAGE], "next": page[files.PAGE - 1]["name"] if len(page) > files.PAGE else None,
            "readOnly": remote.connection["readOnly"]}


def a_zip_entry(remote, archive, path, item, name):
    segment = name.rsplit("/", 1)[-1]
    if "\\" in segment or ":" in segment or not segment.rstrip(" ."):
        raise Conflict(f"„{segment}“ ist als ZIP-Pfad nicht geeignet.")
    if item["IsDir"]:
        archive.writestr(zipfile.ZipInfo(name + "/"), b"")
        for child_name, child in remote.entries(path).items():
            cloud.name(child_name)
            if child.get("ambiguous"):
                raise Conflict(f"„{child_name}“ ist in der Cloud mehrfach vorhanden.")
            if not cloud.unsupported(child):
                a_zip_entry(remote, archive, (*path, child_name), child, name + "/" + child_name)
    else:
        with remote.cat(path) as source, archive.open(zipfile.ZipInfo(name), "w", force_zip64=True) as target:
            copy_bytes(source, target, item["Size"])


def download(remote, parent, request, target, reply):
    entries = [(name, require_item(remote, (*parent, name))) for name in files.selection(request, validate=cloud.name)]
    name, item = entries[0]
    if len(entries) == 1 and not item["IsDir"]:
        with remote.cat((*parent, name)) as source:
            reply({"name": name, "length": item["Size"]})
            copy_bytes(source, target, item["Size"])
        return
    reply({"name": "PelicanNAS.zip", "length": None})
    stream = ChunkedArchive(target)
    with zipfile.ZipFile(stream, "w") as archive:
        for name, item in entries:
            a_zip_entry(remote, archive, (*parent, name), item, name)
    stream.finish()


def read_trash(remote, item_id):
    slot = (*TRASH, item_id)
    record = require_item(remote, (*slot, files.TRASH_RECORD))
    if record["IsDir"] or record["Size"] > 16384:
        raise Conflict("Der Cloud-Papierkorbeintrag enthält ungültige Daten.")
    try:
        with remote.cat((*slot, files.TRASH_RECORD)) as source:
            data = json.loads(source.read(16385))
        name, parent = cloud.name(data["name"]), cloud.path_parts(data["path"])
    except (ValueError, KeyError, TypeError):
        raise Conflict("Der Cloud-Papierkorbeintrag enthält ungültige Daten.") from None
    item = require_item(remote, (*slot, files.TRASH_ITEM))
    return slot, name, parent, item


def list_trash(remote, request):
    after = request.get("after", "")
    if after:
        files.trash_id(after)
    entries = remote.entries(TRASH, missing=True, include_internal=True) or {}
    query = files.name_filter(request)
    page = []
    for item_id in sorted(entries, reverse=True):
        if not files.TRASH_ID.fullmatch(item_id) or (after and item_id >= after):
            continue
        try:
            _, name, parent, item = read_trash(remote, item_id)
        except Conflict:
            continue
        if query in name.casefold():
            folder = item["IsDir"]
            page.append({"id": item_id, "name": name, "path": "/".join(parent), "folder": folder,
                         "size": None if folder else item["Size"], "modified": int(item_id.split("-", 1)[0])})
            if len(page) > files.PAGE:
                break
    return {"entries": page[:files.PAGE], "next": page[files.PAGE - 1]["id"] if len(page) > files.PAGE else None,
            "readOnly": remote.connection["readOnly"]}


def trash(remote, parent, name, *, item_id=None, before_move=None):
    require_item(remote, (*parent, name))
    slot = (*TRASH, item_id or files.new_trash_id())
    remote.mkdir(slot, new=True)
    record = message({"name": name, "path": "/".join(parent)})
    with remote.put((*slot, files.TRASH_RECORD), len(record)) as output:
        output.write(record)
    if before_move:
        try:
            before_move()
        except (Conflict, OSError):
            clear_stage(remote, slot)
            raise
    # Keep the record if the provider accepted the move but the response was lost.
    remote.move((*parent, name), (*slot, files.TRASH_ITEM))
    return name


def restore_or_purge(remote, item_id, action):
    slot, name, parent, item = read_trash(remote, item_id)
    item_path = (*slot, files.TRASH_ITEM)
    if action == "restore":
        remote.require_directory(parent)
        remote.move(item_path, (*parent, name))
    elif item["IsDir"]:
        remote.discard(item_path)
    else:
        remote.remove(item_path, False)
    try:
        remote.remove((*slot, files.TRASH_RECORD), False)
        remote.remove(slot, True)
    except Conflict:
        pass
    return item_id


def place(remote, parent, target, name, action):
    source, dest = (*parent, name), (*target, name)
    if target[:len(source)] == source or parent == target:
        raise Conflict("Bitte einen anderen Zielordner außerhalb der Auswahl wählen.")
    item = require_item(remote, source)
    if action == "move":
        remote.move(source, dest)
    else:
        remote.require_new(dest)
        stage = stage_directory(remote, target)
        try:
            staged = (*stage, "item")
            operation = "copy" if item["IsDir"] else "copyto"
            options = ("--create-empty-src-dirs", "--ignore-case", "--exclude", ".pelican-trash/**",
                       "--exclude", ".pelican-transfer-*/**") if item["IsDir"] else ()
            if remote.connection["provider"] == "drive":
                options += ("--drive-skip-gdocs",)
            remote.run(operation, *options, "--immutable", "--", remote.spec(source), remote.spec(staged),
                       timeout=None)
            remote.move(staged, dest)
        finally:
            clear_stage(remote, stage)
    return name


def handle(volume, request, source, target, reply, begin_download):
    remote = cloud.Remote(volume)
    action = request["action"]
    if action == "trash-list":
        return list_trash(remote, request)
    if action not in ("list", "download"):
        remote.writable()
    if action in ("restore", "purge"):
        if action == "purge" and request.get("confirmed") is not True:
            raise ValueError("Bitte das endgültige Löschen bestätigen.")
        result = "restored" if action == "restore" else "purged"
        return files.bulk(files.selection(request, validate=files.trash_id),
                          lambda item_id: restore_or_purge(remote, item_id, action), result)
    parent = cloud.path_parts(request.get("path", ""))
    remote.require_directory(parent)
    if action == "list":
        return list_files(remote, parent, request)
    if action == "download":
        download(remote, parent, request, target, begin_download)
        target.flush()
        return None
    if action == "delete":
        if request.get("confirmed") is not True:
            raise ValueError("Bitte das Verschieben in den Papierkorb bestätigen.")
        return files.bulk(files.selection(request, validate=cloud.name),
                          lambda name: trash(remote, parent, name), "deleted")
    if action in ("copy", "move"):
        dest = cloud.path_parts(request.get("target", ""))
        remote.require_directory(dest)
        result = files.bulk(files.selection(request, validate=cloud.name),
                            lambda name: place(remote, parent, dest, name, action), "placed")
        return {**result, "skipped": 0}
    name = cloud.name(request.get("name"))
    path = (*parent, name)
    if action == "mkdir":
        remote.mkdir(path, new=True)
    elif action == "rename":
        previous = (*parent, cloud.name(request.get("previous")))
        require_item(remote, previous)
        if previous != path:
            remote.move(previous, path)
    elif action == "upload":
        length = request.get("length")
        if type(length) is not int or length < 0:
            raise ValueError("Ungültige Dateigröße.")
        publish_upload(remote, path, length, source, reply)
    return {"name": name}
