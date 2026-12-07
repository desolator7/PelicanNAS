import hashlib
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import web_credentials
from web_security import SecurityHandler


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        digest = hashlib.sha256(b"previous password").hexdigest()
        (self.root / "password.sha256").write_text(digest)
        for replacement in [
            patch.object(web_credentials, "CONFIG", self.root),
            patch("web_credentials.os.fchown"),
            patch("web_credentials.grp.getgrnam", return_value=SimpleNamespace(gr_gid=123)),
            patch("web_security.security_audit.record"),
        ]:
            replacement.start()
            self.addCleanup(replacement.stop)
        self.handler = SecurityHandler()
        self.handler.client_address = ("127.0.0.1", 1)
        self.handler.server = SimpleNamespace(username=b"admin", session_seconds=3600, sessions={},
                                              failed={}, hash_lock=threading.Lock(), auth_lock=threading.Lock())
        self.handler.session_token = lambda: ""
        self.handler.headers = {}
        self.handler.root_call = lambda operation, **args: {"data": web_credentials.replace(**args)}

    def test_existing_basic_login_migrates_and_keeps_sessions(self):
        existing = {"expires": float("inf")}
        self.handler.server.sessions["existing"] = existing
        self.assertEqual(self.handler.credential_status(b"admin", b"wrong")[0], 401)
        self.assertTrue((self.root / "password.sha256").exists())
        self.assertEqual(self.handler.credential_status(b"admin", b"previous password")[0], 200)
        self.assertFalse((self.root / "password.sha256").exists())
        self.assertTrue(web_credentials.PHC.fullmatch(web_credentials.load_hash()))
        self.assertEqual(self.handler.server.sessions, {"existing": existing})
        self.assertEqual(self.handler.credential_status(b"admin", b"previous password", login_token="cookie")[0], 200)
        self.assertNotEqual(self.handler.server.sessions["cookie"]["id"], "cookie")
        self.assertEqual(self.handler.credential_status(b"admin", b"previous password", new_password=b"new password 123")[0], 200)
        self.assertFalse(self.handler.server.sessions)
        self.assertEqual(self.handler.credential_status(b"admin", b"previous password")[0], 401)
        self.assertEqual(self.handler.credential_status(b"admin", b"new password 123")[0], 200)

    def test_busy_or_failed_migration_does_not_create_session(self):
        self.handler.server.hash_lock.acquire()
        self.assertEqual(self.handler.credential_status(b"admin", b"previous password")[0], 429)
        self.handler.server.hash_lock.release()
        self.handler.root_call = lambda *args, **kwargs: {"status": 409}
        self.assertEqual(self.handler.credential_status(b"admin", b"previous password", login_token="token")[0], 503)
        self.assertFalse(self.handler.server.sessions)
        self.assertTrue((self.root / "password.sha256").exists())


if __name__ == "__main__":
    unittest.main()
