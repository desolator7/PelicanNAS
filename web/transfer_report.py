"""Write and serve optional SHA-256 reports for move jobs."""

import json
import os
import re
from contextlib import contextmanager

from file_stream import copy_bytes
from nas_common import Conflict


def directory():
    from transfer_jobs import DIRECTORY

    return DIRECTORY / "reports"


class Report:
    def __init__(self, handle):
        self.handle = handle

    def record(self, value):
        self.handle.write(json.dumps(value) + "\n")

    def file(self, path, size, source, target):
        self.record({"path": "/".join(path), "bytes": size, "sourceSha256": source,
                     "targetSha256": target, "match": source == target})

    def sync(self):
        self.handle.flush()
        os.fsync(self.handle.fileno())


@contextmanager
def create(run):
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / (run["id"] + ".jsonl")
    try:
        with path.open("x", encoding="utf-8") as handle:
            report = Report(handle)
            report.record({"algorithm": "SHA-256", **{key: run[key] for key in
                           ("id", "sourceVolume", "targetVolume", "source", "target", "folders")},
                           "dated": run.get("dated")})
            report.sync()
            yield report
        run["hashReport"] = True
    finally:
        if not run.get("hashReport"):
            path.unlink(missing_ok=True)


def prune(data):
    reports = {run["id"] for run in (data["latest"], *data["last"].values())
               if run and run.get("hashReport")}
    reports.add(data.get("manualReport"))
    for path in directory().glob("*.jsonl"):
        if path.stem not in reports:
            path.unlink(missing_ok=True)


def download(identity, target, begin_download):
    from transfer_jobs import state

    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{16}", identity):
        raise ValueError("Ungültige Transferkennung.")
    data = state()
    if identity != data.get("manualReport") and not any(
        run and run["id"] == identity and run.get("hashReport")
        for run in (data["latest"], *data["last"].values())
    ):
        raise Conflict("Der Hashbericht ist nicht mehr verfügbar.")
    try:
        handle = (directory() / (identity + ".jsonl")).open("rb")
    except FileNotFoundError:
        raise Conflict("Der Hashbericht ist nicht mehr verfügbar.") from None
    with handle:
        length = os.fstat(handle.fileno()).st_size
        begin_download({"name": f"pelican-sha256-{identity}.jsonl", "length": length})
        copy_bytes(handle, target, length)
