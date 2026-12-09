import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cloud
from nas_common import Conflict


class ICloudLoginTests(unittest.TestCase):
    origin = "https://nas.example"
    credentials = {"action": "connect", "provider": "iclouddrive", "label": "Drive",
                   "readOnly": True, "appleId": "account@example.test", "applePassword": "test password"}

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        for override in (
            patch.object(cloud, "DIRECTORY", base / "cloud"),
            patch.object(cloud, "PENDING", base / "oauth"),
            patch.object(cloud, "ICLOUD_PENDING", base / "icloud"),
            patch.object(cloud, "ICLOUD_RCLONE", sys.executable),
            patch.object(cloud.subprocess, "run", side_effect=self.rclone),
        ):
            override.start()
            self.addCleanup(override.stop)

    def rclone(self, args, **kwargs):
        self.assertNotIn(self.credentials["applePassword"], args)
        if args[1] == "obscure":
            self.assertEqual(kwargs["input"], b"test password")
            return subprocess.CompletedProcess(args, 0, b"obscured\n", b"")
        config = Path(args[args.index("--config") + 1])
        settings = cloud.read_config(config)
        self.assertEqual(settings["password"], "obscured")
        if "lsjson" in args:
            self.assertEqual(settings["trust_token"], "trusted")
            self.assertNotIn("_auth_session", settings)
            return subprocess.CompletedProcess(args, 0, b"[]", b"")
        answer = kwargs["env"].get("RCLONE_RESULT")
        if answer is not None:
            self.assertNotIn(answer, args)
            self.assertIn("--continue", args)
            self.assertEqual(settings["_auth_session"], "apple-session")
        response = {"State": "", "Option": None, "Error": ""}
        if answer is None:
            self.assertIn("--non-interactive", args)
            settings["_auth_session"] = "apple-session"
            response.update(State="2fa_do", Option={"Name": "config_2fa"})
        elif answer == "sms":
            response.update(State="2fa_sms_select", Option={
                "Name": "config_2fa_phone", "Examples": [{"Value": "1_sms", "Help": "••• 23"}],
            })
        elif answer == "1_sms":
            response.update(State="2fa_sms_1_sms", Option={"Name": "config_2fa_sms"})
        elif answer == "000000":
            return subprocess.CompletedProcess(args, 1, b"", b"private provider error")
        else:
            self.assertEqual(answer, "123456")
            settings["trust_token"] = "trusted"
        cloud.write_config(config, settings)
        return subprocess.CompletedProcess(args, 0, json.dumps(response).encode(), b"")

    def follow(self, login, answer=None, session="current", action="icloud-continue"):
        return cloud.change({"action": action, "login": login, "answer": answer}, session, self.origin)

    def test_device_code_retries_and_installs_only_after_verification(self):
        challenge = cloud.change(self.credentials, "current", self.origin)["icloud"]
        self.assertEqual(challenge["step"], "device")
        with self.assertRaisesRegex(Conflict, "anderen|abgelaufen"):
            self.follow(challenge["id"], "123456", session="other")
        with self.assertRaisesRegex(Conflict, "Bestätigung"):
            self.follow(challenge["id"], "000000")
        self.assertEqual(self.follow(challenge["id"], "123456")["icloud"]["step"], "verify")
        self.assertEqual(cloud.registry(), {})
        connection, = self.follow(challenge["id"])["connections"]
        self.assertEqual(connection["provider"], "iclouddrive")
        self.assertEqual(cloud.read_config(cloud.config_path(connection["id"]))["trust_token"], "trusted")
        self.assertEqual(list(cloud.ICLOUD_PENDING.iterdir()), [])

    def test_sms_selection_and_cancellation(self):
        login = cloud.change(self.credentials, "current", self.origin)["icloud"]["id"]
        challenge = self.follow(login, "sms")["icloud"]
        self.assertEqual(challenge["phones"], [{"value": "1_sms", "label": "••• 23"}])
        with self.assertRaises(ValueError):
            self.follow(login, "2_sms")
        self.assertEqual(self.follow(login, "1_sms")["icloud"]["step"], "sms")
        self.assertEqual(self.follow(login, action="icloud-cancel"), {"ok": True})
        self.assertEqual(list(cloud.ICLOUD_PENDING.iterdir()), [])

    def test_reconnect_keeps_connection_and_rejects_another_account(self):
        login = cloud.change(self.credentials, "current", self.origin)["icloud"]["id"]
        self.follow(login, "123456")
        connection, = self.follow(login)["connections"]
        identity = connection["id"]
        fields = {**self.credentials, "id": identity, "appleId": "other@example.test"}
        with self.assertRaisesRegex(Conflict, "bisherigen Apple-Account"):
            cloud.change(fields, "current", self.origin)
        fields["appleId"] = self.credentials["appleId"].upper()
        login = cloud.change(fields, "current", self.origin)["icloud"]["id"]
        self.follow(login, "123456")
        with patch("transfer_jobs.busy", return_value=True), self.assertRaisesRegex(Conflict, "Transfer"):
            self.follow(login)
        with patch("transfer_jobs.busy", return_value=False):
            renewed, = self.follow(login)["connections"]
        self.assertEqual(renewed, connection)


if __name__ == "__main__":
    unittest.main()
