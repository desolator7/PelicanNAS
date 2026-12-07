"""Argon2id verification and the fixed-path, compare-and-swap root writer."""

import fcntl
import grp
import hashlib
import hmac
import os
import re
import tempfile
from pathlib import Path

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError
from nas_common import Conflict

CONFIG = Path("/etc/pelicannas/web")
HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1, salt_len=16, hash_len=32, type=Type.ID)
PHC = re.compile(r"\$argon2id\$v=19\$m=65536,t=3,p=1\$[A-Za-z0-9+/]{22}\$[A-Za-z0-9+/]{43}")
LEGACY = re.compile(r"[a-f0-9]{64}")


def load_hash():
    try:
        value = (CONFIG / "password.phc").read_text().strip()
        if PHC.fullmatch(value):
            return value
    except FileNotFoundError:
        value = (CONFIG / "password.sha256").read_text().strip()
        if LEGACY.fullmatch(value):
            return value
    raise ValueError("Ungültiges Passwortformat.")


def verify(encoded, password):
    if LEGACY.fullmatch(encoded):
        return hmac.compare_digest(hashlib.sha256(password).hexdigest(), encoded)
    try:
        return HASHER.verify(encoded, password)
    except VerifyMismatchError:
        return False


def fingerprint(encoded):
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def replace(expected, encoded):
    if not isinstance(encoded, str) or not PHC.fullmatch(encoded) or not isinstance(expected, str):
        raise ValueError("Ungültige Passwortaktualisierung.")
    with (CONFIG / ".password.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not hmac.compare_digest(fingerprint(load_hash()), expected):
            raise Conflict("Das Webpasswort wurde zwischenzeitlich geändert.")
        with tempfile.NamedTemporaryFile(dir=CONFIG, delete=False) as handle:
            path = Path(handle.name)
            try:
                handle.write((encoded + "\n").encode("ascii"))
                handle.flush()
                os.fchown(handle.fileno(), 0, grp.getgrnam("pelican-web").gr_gid)
                os.fchmod(handle.fileno(), 0o640)
                os.fsync(handle.fileno())
                os.replace(path, CONFIG / "password.phc")
                (CONFIG / "password.sha256").unlink(missing_ok=True)
                directory = os.open(CONFIG, os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                path.unlink(missing_ok=True)
    return {"updated": True}
