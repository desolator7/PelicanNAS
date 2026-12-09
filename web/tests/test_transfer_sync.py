import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cloud
import file_manager
import transfer
import transfer_conflicts
import transfer_jobs as jobs
from cloud_transfer import CloudFolder
from file_stream import message
from nas_common import Conflict, save


@unittest.skipUnless(shutil.which("rclone"), "rclone is needed for the WebDAV fixture")
class CloudTransferTest(unittest.TestCase):
    remote = "cloud-" + "a" * 24

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        work = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.local, self.cloud = work / "local", work / "cloud"
        self.local.mkdir()
        self.cloud.mkdir()
        sata = work / "sata"
        sata.write_text("test filesystem-uuid")
        for module, attribute, value in (
            (cloud, "DIRECTORY", work / "config"), (cloud, "PENDING", work / "run/oauth"),
            (jobs, "DIRECTORY", work / "jobs"), (jobs, "RUNTIME", work / "runtime"),
            (jobs, "locked", lambda **_: ExitStack()), (jobs, "kick", lambda: None),
            (transfer, "SATA_DATA", sata), (transfer, "REPLICATION_LOCK", work / "replication.lock"),
            (transfer, "volume_root", self.volume_root),
        ):
            stack.enter_context(patch.object(module, attribute, value))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = subprocess.Popen(
            ["rclone", "serve", "webdav", "--dir-cache-time", "0s", "--addr", f"127.0.0.1:{port}", str(self.cloud)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        stack.callback(server.wait)
        stack.callback(server.terminate)
        for _ in range(60):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.2):
                    break
            except OSError:
                time.sleep(.05)
        else:
            self.fail("WebDAV fixture could not start")
        connection = {"id": self.remote, "root": "", "provider": "nextcloud", "readOnly": False}
        save(cloud.DIRECTORY / "connections.json", {self.remote: connection})
        cloud.write_config(cloud.config_path(self.remote), {
            "type": "webdav", "vendor": "nextcloud", "url": f"http://127.0.0.1:{port}"})

    @contextmanager
    def volume_root(self, identity):
        self.assertEqual(identity, "sata")
        with transfer.opened(self.local, os.O_DIRECTORY | os.O_RDONLY) as fd:
            yield fd, transfer.mount_id(fd)

    def fields(self, mode, *, reverse=False, **kwargs):
        source, target = ("sata", self.remote) if not reverse else (self.remote, "sata")
        return dict(sourceVolume=source, targetVolume=target, source="", target="", folders=["sample"],
                    mode=mode, action="start", confirmed=True, **kwargs)

    def run_transfer(self, mode, *, reverse=False, **kwargs):
        transfer.start(self.fields(mode, reverse=reverse, **kwargs))
        jobs.worker()
        return jobs.current()

    def conflict_rows(self):
        return transfer_conflicts.status({})["entries"]

    def queue_decision(self, row, choice="source"):
        jobs.submit_resolution({"id": row["id"], "revision": row["revision"], "choice": choice, "confirmed": True})

    def trash_contents(self, root):
        return {json.loads(record.read_text())["name"]: record.parent / file_manager.TRASH_ITEM
                for record in (root / ".pelican-trash").glob(f"*/{file_manager.TRASH_RECORD}")}

    def test_existing_copy_becomes_bidirectional_without_downloading_for_comparison(self):
        local, remote = self.local / "sample", self.cloud / "sample"
        local.mkdir()
        for name in ("local-edit", "cloud-edit", "local-delete", "cloud-delete"):
            (local / name).write_bytes(b"old")
            os.utime(local / name, ns=(1700000000420000000, 1700000000420000000))
        self.assertEqual(self.run_transfer("copy")["state"], "done")
        # Rclone's stock WebDAV test server cannot set the original mtime.
        # Reproduce the whole-second mtime exposed by a Nextcloud copy.
        for path in remote.iterdir():
            os.utime(path, (1700000000, 1700000000))
        with patch.object(cloud.Remote, "cat", side_effect=AssertionError("unexpected cloud download")):
            self.assertEqual(self.run_transfer("bisync", reverse=True)["state"], "done")
            self.assertEqual(self.run_transfer("bisync")["state"], "done")
        (local / "local-edit").write_bytes(b"new")
        (remote / "cloud-edit").write_bytes(b"updated in cloud")
        (local / "local-delete").unlink()
        (remote / "cloud-delete").unlink()
        self.assertEqual(self.run_transfer("bisync")["state"], "done")
        self.assertEqual((remote / "local-edit").read_bytes(), b"new")
        self.assertEqual((local / "cloud-edit").read_bytes(), b"updated in cloud")
        self.assertFalse((remote / "local-delete").exists())
        self.assertFalse((local / "cloud-delete").exists())
        for root, name in ((self.local, "cloud-delete"), (self.cloud, "local-delete")):
            record, = (root / ".pelican-trash").glob(f"*/{file_manager.TRASH_RECORD}")
            self.assertEqual(json.loads(record.read_text())["name"], name)
        shutil.rmtree(local)
        self.assertEqual(self.run_transfer("bisync", reverse=True)["state"], "done")
        self.assertFalse(remote.exists())

    def test_onedrive_sync_lists_each_selected_tree_once(self):
        connection = cloud.registered(self.remote)
        save(cloud.DIRECTORY / "connections.json", {self.remote: {**connection, "provider": "onedrive"}})
        for root in (self.local, self.cloud):
            nested = root / "sample" / "nested"
            (nested / "empty").mkdir(parents=True)
            (nested / "file").write_bytes(b"same")
            os.utime(nested / "file", (1700000000, 1700000000))
        list_paths = []
        original = cloud.Remote.raw_list

        def raw_list(remote, parts, **options):
            list_paths.append((parts, options.get("recursive", False)))
            return original(remote, parts, **options)

        for _ in range(2):
            transfer.start(self.fields("bisync", reverse=True))
            with (patch.object(cloud.Remote, "raw_list", raw_list),
                  patch.object(cloud.Remote, "cat", side_effect=AssertionError("unexpected cloud download"))):
                jobs.worker()
            self.assertEqual(jobs.current()["state"], "done")
            self.assertEqual(list_paths, [((), False), (("sample",), True), ((), False)])
            list_paths.clear()

        (self.local / "sample" / "nested" / "file").write_bytes(b"local update")
        original_item = cloud.Remote.item

        def replaced_folder(remote, parts, **options):
            item = original_item(remote, parts, **options)
            if parts == ("sample", "nested"):
                return {**item, "ID": "replacement"}
            return item

        with (patch.object(cloud.Remote, "item", replaced_folder),
              patch.object(cloud.Remote, "put", side_effect=AssertionError("unexpected upload"))):
            result = self.run_transfer("bisync", reverse=True)
        self.assertEqual(result["state"], "failed")
        self.assertIn("„nested“ wurde während des Abgleichs geändert", result["error"])
        self.assertEqual((self.cloud / "sample" / "nested" / "file").read_bytes(), b"same")
        self.assertEqual(self.run_transfer("bisync", reverse=True)["state"], "done")
        self.assertEqual((self.cloud / "sample" / "nested" / "file").read_bytes(), b"local update")

    def test_conflicts_keep_both_versions_and_allow_other_files_to_sync(self):
        local, remote = self.local / "sample", self.cloud / "sample"
        local.mkdir()
        (local / "conflict.txt").write_text("original")
        self.assertEqual(self.run_transfer("bisync")["state"], "done")
        (local / "conflict.txt").write_text("edited on local")
        (remote / "conflict.txt").write_text("edited on cloud")
        changed = time.time() + 60
        os.utime(local / "conflict.txt", (changed, changed))
        os.utime(remote / "conflict.txt", (changed, changed))
        (remote / "independent.txt").write_text("new")
        result = self.run_transfer("bisync")
        self.assertEqual(result["state"], "conflict", result)
        self.assertIn("sample/conflict.txt", result["error"])
        self.assertEqual((local / "conflict.txt").read_text(), "edited on local")
        self.assertEqual((remote / "conflict.txt").read_text(), "edited on cloud")
        self.assertEqual((local / "independent.txt").read_text(), "new")
        (remote / "conflict.txt").unlink()
        self.assertEqual(self.run_transfer("bisync")["state"], "done")
        self.assertEqual((remote / "conflict.txt").read_text(), "edited on local")

    def test_scheduled_sync_and_move_report(self):
        local = self.local / "sample"
        local.mkdir()
        (local / "data.bin").write_bytes(b"data")
        settings = {**self.fields("bisync"), "action": "save", "frequency": "minutely",
                    "label": "Sync", "onUsb": False, "enabled": True}
        jobs.change(settings)
        now = datetime.now(jobs.ZONE)
        jobs.tick(now)
        jobs.tick(now)
        self.assertEqual(len(jobs.state()["queue"]), 1)
        jobs.worker()
        self.assertEqual(jobs.current()["state"], "done")
        shutil.rmtree(self.cloud / "sample")
        result = self.run_transfer("move", verify=True)
        self.assertEqual(result["state"], "done")
        self.assertTrue(result["hashReport"])
        self.assertFalse(local.exists())
        output = io.BytesIO()
        file_manager.handle(io.BytesIO(message({"action": "transfer-report", "id": result["id"]})), output)
        header, report, file, footer = map(json.loads, output.getvalue().splitlines())
        self.assertTrue(header["length"])
        self.assertEqual(report["algorithm"], "SHA-256")
        self.assertEqual(file["path"], "sample/data.bin")
        self.assertEqual(file["sourceSha256"], file["targetSha256"])
        self.assertEqual(footer["state"], "done")
        self.assertEqual(self.run_transfer("copy")["manualReport"], result["id"])

    def test_move_without_report_does_not_read_back_content(self):
        remote = self.cloud / "sample"
        remote.mkdir()
        (remote / "data.bin").write_bytes(b"move once")
        original = cloud.Remote.cat
        reads = []

        def cat(connection, parts):
            reads.append(parts)
            return original(connection, parts)

        with patch.object(cloud.Remote, "cat", cat):
            result = self.run_transfer("move", reverse=True, verify=False)
        self.assertEqual(result["state"], "done")
        self.assertEqual(reads, [("sample", "data.bin")])
        self.assertFalse(remote.exists())
        self.assertFalse(result.get("hashReport"))
        self.assertEqual((self.local / "sample" / "data.bin").read_bytes(), b"move once")

    def test_merge_uses_one_direction_and_accepts_a_target_version(self):
        local, remote = self.local / "sample", self.cloud / "sample"
        local.mkdir()
        (local / "sync").write_text("original")
        self.assertEqual(self.run_transfer("copy", copyStrategy="merge")["state"], "done")
        (remote / "extra").write_text("only on cloud")
        (local / "sync").write_text("source update")
        self.assertEqual(self.run_transfer("copy", copyStrategy="merge")["state"], "done")
        self.assertEqual((remote / "sync").read_text(), "source update")
        (remote / "sync").write_text("different target version")
        self.assertEqual(self.run_transfer("copy", copyStrategy="merge")["state"], "conflict")
        row, = self.conflict_rows()
        self.assertEqual(self.run_transfer("copy", copyStrategy="merge")["state"], "conflict")
        self.assertEqual(self.conflict_rows(), [row])
        self.queue_decision(row, "target")
        jobs.worker()
        self.assertEqual(jobs.current()["state"], "done")
        self.assertEqual(self.run_transfer("copy", copyStrategy="merge")["state"], "done")
        self.assertFalse((local / "extra").exists())
        self.assertEqual((local / "sync").read_text(), "source update")
        self.assertEqual((remote / "sync").read_text(), "different target version")
        self.assertEqual(self.run_transfer("copy", copyStrategy="mirror")["state"], "conflict")
        self.assertTrue((remote / "extra").is_file())

    def test_mirror_confirms_locks_and_archives_extras_only_after_reconciliation(self):
        local, remote = self.local / "sample", self.cloud / "sample"
        local.mkdir()
        remote.mkdir()
        (local / "sync").write_text("chosen")
        (remote / "sync").write_text("different destination")
        (remote / "extra-dir").mkdir()
        (remote / "extra-dir" / "file").write_text("previous content")
        (self.cloud / "out-of-scope").write_text("untouched")
        fields = self.fields("copy", copyStrategy="mirror")
        with self.assertRaises(ValueError):
            transfer.start({**fields, "confirmed": False})
        self.assertEqual(self.run_transfer("copy", copyStrategy="mirror")["state"], "conflict")
        self.assertTrue((remote / "extra-dir").is_dir())
        row, = self.conflict_rows()
        self.assertEqual(row["choices"], ["source"])
        self.queue_decision(row)
        jobs.worker()
        self.assertEqual(jobs.current()["state"], "done")
        self.assertEqual(self.run_transfer("copy", copyStrategy="mirror")["state"], "done")
        trash = self.trash_contents(self.cloud)
        self.assertEqual(trash["sync"].read_text(), "different destination")
        self.assertEqual((trash["extra-dir"] / "file").read_text(), "previous content")
        self.assertFalse((remote / "extra-dir").exists())
        (remote / "survivor").write_text("keep if source vanishes")
        shutil.rmtree(local)
        self.assertEqual(self.run_transfer("copy", copyStrategy="mirror")["state"], "skipped")
        self.assertTrue((remote / "survivor").exists())
        self.assertEqual((self.cloud / "out-of-scope").read_text(), "untouched")

    def test_stale_decision_and_reverse_bidirectional_resolution(self):
        local, remote = self.local / "sample", self.cloud / "sample"
        local.mkdir()
        remote.mkdir()
        (local / "sync").write_text("local")
        (remote / "sync").write_text("remote version")
        self.assertEqual(self.run_transfer("bisync", reverse=True)["state"], "conflict")
        row, = self.conflict_rows()
        self.queue_decision(row)
        (remote / "sync").write_text("a newer cloud version")
        jobs.worker()
        self.assertEqual(jobs.current()["state"], "failed")
        self.assertEqual((local / "sync").read_text(), "local")
        latest, = self.conflict_rows()
        self.assertNotEqual(row["revision"], latest["revision"])
        self.queue_decision(latest)
        jobs.worker()
        self.assertEqual(jobs.current()["state"], "done")
        self.assertEqual((local / "sync").read_text(), "a newer cloud version")
        self.assertEqual(self.trash_contents(self.local)["sync"].read_text(), "local")
        self.assertEqual(self.conflict_rows(), [])

    def test_archive_rollback_after_cloud_publish_failure(self):
        local, remote = self.local / "sample", self.cloud / "sample"
        local.mkdir()
        remote.mkdir()
        (local / "sync").write_text("wanted")
        (remote / "sync").write_text("old remote copy")
        with patch.object(CloudFolder, "publish", side_effect=Conflict("forced publish failure")):
            result = self.run_transfer("bisync", conflictPolicy="source")
        self.assertEqual(result["state"], "failed")
        self.assertEqual((remote / "sync").read_text(), "old remote copy")
        self.assertEqual(self.trash_contents(self.cloud), {})

    def test_move_skip_leaves_colliding_source_and_moves_the_rest(self):
        (self.local / "sample").mkdir()
        (self.cloud / "sample").mkdir()
        (self.local / "other").mkdir()
        fields = self.fields("move", conflictPolicy="skip")
        transfer.start({**fields, "folders": ["sample", "other"]})
        jobs.worker()
        result = jobs.current()
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["skippedFolders"], ["sample"])
        self.assertTrue((self.local / "sample").is_dir())
        self.assertFalse((self.local / "other").exists())
        self.assertTrue((self.cloud / "other").is_dir())


if __name__ == "__main__":
    unittest.main()
