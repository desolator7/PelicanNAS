import gzip
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import recovery


class RecoveryTests(unittest.TestCase):
    def test_phrase_is_independent_and_requires_confirmation(self):
        for phrase in ("kurz", "x" * 257, "x" * 20 + "\n"):
            with self.assertRaises(ValueError):
                recovery.check_phrase({"passphrase": phrase, "repeat": phrase})
        with self.assertRaises(ValueError):
            recovery.check_phrase({"passphrase": "x" * 20, "repeat": "y" * 20})
        phrase = "Pelikan Äö mit Leerzeichen"
        self.assertEqual(recovery.check_phrase({"passphrase": phrase, "repeat": phrase}), phrase.encode())

    def test_external_target_required_before_job_submission(self):
        fields = {"path": "/dev/mmcblk0", "disk": "unknown", "confirm": "/dev/mmcblk0",
                  "passphrase": "sicherer Testwert", "repeat": "sicherer Testwert"}
        with patch.object(recovery.usb, "inventory", return_value=[]), \
             patch.object(recovery.socket, "socket") as socket, self.assertRaises(recovery.Conflict):
            recovery.submit(fields)
        socket.assert_not_called()

    def test_truncated_source_is_rejected(self):
        with self.assertRaises(OSError):
            recovery.stream_range(io.BytesIO(b"abc"), 4, lambda _: None)

    def test_restore_image_must_match_size_and_hash(self):
        with tempfile.TemporaryDirectory() as name, patch.object(recovery, "EMMC_BYTES", 3):
            directory = Path(name)
            image = directory / "emmc.img.gz"
            (directory / "emmc.manifest").write_text(hashlib.sha256(b"abc").hexdigest() + " 3\n")
            image.write_bytes(gzip.compress(b"abc"))
            recovery.verify_payload(directory)
            for wrong in (b"", b"ab", b"abd", b"abcd"):
                image.write_bytes(gzip.compress(wrong))
                with self.assertRaises((recovery.Conflict, OSError)):
                    recovery.verify_payload(directory)

    def test_space_checked_before_writing_partition_table(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            with self.assertRaises(recovery.Conflict):
                recovery.table_image(root, recovery.BOOT_BYTES + 2 * recovery.MIB, 32 * recovery.MIB)
            self.assertFalse((root / "gpt.img").exists())


if __name__ == "__main__":
    unittest.main()
