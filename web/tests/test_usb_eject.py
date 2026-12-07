import fcntl
import os
import select
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import transfer_jobs
import usb
import usb_operations


class UsbEjectTest(unittest.TestCase):
    def test_force_interrupts_registered_process_and_blocks_admission(self):
        worker = """
import sys
from pathlib import Path
from time import sleep
import usb_operations as ops
ops.RUNTIME = Path(sys.argv[1])
ops.OPERATIONS = ops.RUNTIME / 'operations'
try:
    with ops.operation():
        print('running', flush=True)
        sleep(30)
except ops.Interrupted:
    print('cancelled')
"""
        with tempfile.TemporaryDirectory() as work:
            runtime = Path(work)
            env = dict(os.environ, PYTHONPATH=str(Path(usb.__file__).parent))
            with patch.multiple(usb_operations, RUNTIME=runtime, OPERATIONS=runtime / "operations"):
                with subprocess.Popen([sys.executable, "-c", worker, work], stdout=subprocess.PIPE,
                                      text=True, env=env) as process:
                    try:
                        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                        self.assertEqual(process.stdout.readline().strip(), "running")
                        with usb_operations.admission(fcntl.LOCK_EX):
                            with self.assertRaises(usb_operations.Ejecting):
                                with usb_operations.admission(fcntl.LOCK_SH):
                                    self.fail("USB operation was admitted during eject")
                            usb_operations.interrupt_operations()
                            remaining, _ = process.communicate(timeout=5)
                        self.assertEqual(remaining.strip(), "cancelled")
                        self.assertEqual(list(usb_operations.OPERATIONS.iterdir()), [])
                    finally:
                        if process.poll() is None:
                            process.kill()

    def test_queued_usb_jobs_are_cancelled_without_touching_sata_jobs(self):
        usb_id = "1" * 8 + "-1111-1111-1111-" + "1" * 12
        with tempfile.TemporaryDirectory() as work:
            with patch.multiple(transfer_jobs, DIRECTORY=Path(work) / "jobs", RUNTIME=Path(work) / "run"):
                state = transfer_jobs.state()
                for target, label in ((usb_id, "usb"), ("sata", "sata")):
                    state["queue"].append({"id": label, "sourceVolume": "cloud-fixture",
                                           "targetVolume": target, "savedJob": label})
                transfer_jobs.store(state)
                transfer_jobs.cancel_usb_waiting()
                state = transfer_jobs.state()
                self.assertEqual([run["id"] for run in state["queue"]], ["sata"])
                self.assertEqual(state["last"]["usb"]["state"], "cancelled")

    def test_reused_device_node_counts_as_removed(self):
        disks = {"old": "/dev/sda", "connected": "/dev/sdb"}
        with patch.object(usb, "disk_id", side_effect=["replacement", "connected"]):
            self.assertEqual(usb.present_disks(disks), {"connected": "/dev/sdb"})
