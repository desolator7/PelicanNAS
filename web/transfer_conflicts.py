"""Persistent, paginated transfer conflicts and version-checked decisions."""

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager

from nas_common import Conflict


PAGE = 25
IDENTITY = re.compile(r"[a-f0-9]{64}")
STALE = "Die Dateistände haben sich geändert. Prüfe den Konflikt erneut."


def key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@contextmanager
def database():
    from transfer_jobs import DIRECTORY

    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        db = sqlite3.connect(DIRECTORY / "conflicts.sqlite3")
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS conflicts (id TEXT PRIMARY KEY, root TEXT NOT NULL, data TEXT NOT NULL)")
                db.execute("CREATE INDEX IF NOT EXISTS conflict_root ON conflicts (root)")
                yield db
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise Conflict("Die Transferkonflikte konnten nicht gespeichert oder gelesen werden.") from exc


def row(root, job, path, entries, versions, reason, choices):
    identity = key([root, path])
    fields = {name: job[name] for name in ("sourceVolume", "targetVolume", "source", "target", "mode")}
    if "copyStrategy" in job:
        fields["copyStrategy"] = job["copyStrategy"]
    fields["folders"] = [path[0]]
    metadata = [
        {"size": entry.get("size"), "modified": entry.get("time"), "folder": entry.get("folder")}
        if entry else None for entry in entries
    ]
    return {"id": identity, "revision": key([identity, versions, reason, choices, fields]), "path": list(path),
            "reason": reason, "files": metadata, "choices": choices, "versions": versions,
            "context": root, "job": fields}


def write_rows(db, rows):
    db.executemany("INSERT OR REPLACE INTO conflicts VALUES (?, ?, ?)",
                   ((row["id"], row["context"], json.dumps(row)) for row in rows))


def record(root, rows, *, complete):
    with database() as db:
        previous = dict(db.execute("SELECT id, data FROM conflicts WHERE root = ?", (root,)))
        current = {row["id"]: json.dumps(row) for row in rows}
        if complete:
            db.executemany("DELETE FROM conflicts WHERE id = ?", ((ident,) for ident in previous.keys() - current.keys()))
        db.executemany("INSERT OR REPLACE INTO conflicts VALUES (?, ?, ?)",
                       ((ident, root, value) for ident, value in current.items() if previous.get(ident) != value))


def replace(old, updated=None):
    with database() as db:
        db.execute("DELETE FROM conflicts WHERE id = ?", (old["id"],))
        if updated:
            write_rows(db, [updated])


def lookup(identity, revision):
    if not all(isinstance(value, str) and IDENTITY.fullmatch(value) for value in (identity, revision)):
        raise ValueError("Ungültige Konfliktkennung.")
    with database() as db:
        found = db.execute("SELECT data FROM conflicts WHERE id = ?", (identity,)).fetchone()
    if found:
        row = json.loads(found[0])
        if row["revision"] == revision:
            return row
    raise Conflict(STALE)


def status(fields):
    after = fields.get("after", "")
    if not isinstance(after, str) or after and not IDENTITY.fullmatch(after):
        raise ValueError("Ungültiger Konfliktcursor.")
    with database() as db:
        rows = db.execute("SELECT data FROM conflicts WHERE id > ? ORDER BY id LIMIT ?", (after, PAGE + 1)).fetchall()
    entries = []
    for (raw,) in rows[:PAGE]:
        row = json.loads(raw)
        row.pop("versions")
        row.pop("context")
        entries.append(row)
    return {"entries": entries, "next": entries[-1]["id"] if len(rows) > PAGE else None}
