"""Public SSH identities and two-channel approval for root authorized keys."""

import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from nas_common import Conflict, atomic_write, command, load, save
from security_audit import record

AUTHORIZED = Path("/etc/ssh/pelican_developer.keys")
HOST = Path("/etc/ssh/ssh_host_ed25519_key")
STATE = Path("/run/pelican-ssh-approval")
TYPES = {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
         "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com"}


def parse(line, label=None):
    if not isinstance(line, str) or not 1 <= len(line) <= 8192 or len(line.strip().splitlines()) != 1:
        raise ValueError("Bitte genau einen öffentlichen OpenSSH-Schlüssel angeben.")
    parts = line.strip().split(None, 2)
    if len(parts) < 2 or parts[0] not in TYPES:
        raise ValueError("Bitte einen öffentlichen OpenSSH-Schlüssel ohne Optionen angeben.")
    name = label if label is not None else (parts[2] if len(parts) == 3 else "")
    if not isinstance(name, str) or len(name) > 160 or not all(c.isprintable() for c in name):
        raise ValueError("Ungültige Schlüsselbezeichnung.")
    key = " ".join(parts[:2])
    if command("ssh-keygen", "-lf", "-", input=(key + "\n").encode(), check=False).returncode:
        raise ValueError("Ungültiger öffentlicher Schlüssel.")
    blob = base64.b64decode(parts[1], validate=True)
    tag = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return {"fingerprint": "SHA256:" + tag, "type": parts[0], "label": name.strip(),
            "public": (key + " " + name.strip()).rstrip()}


def user_lines(user):
    if "keys" in user:
        return list(user["keys"])
    return [user["key"]] if user.get("key") else []


@contextmanager
def locked():
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def entries(raw):
    result = []
    for line in raw.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            try:
                result.append((line, parse(line)))
            except ValueError:
                # Preserve options, restrictions and unfamiliar formats byte-for-byte.
                details = command("ssh-keygen", "-E", "sha256", "-lf", "-",
                                  input=line + "\n", text=True, check=False)
                fields = details.stdout.split()
                fingerprint = fields[1] if len(fields) >= 2 and fields[1].startswith("SHA256:") else ""
                result.append((line, {"label": "Extern verwalteter Eintrag", "type": "OpenSSH",
                                      "fingerprint": fingerprint, "protected": True}))
    return result


def revision(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def pending(raw):
    item = load(STATE / "request", {})
    if item and (time.monotonic() >= item["expires"] or revision(raw) != item["revision"]):
        (STATE / "request").unlink(missing_ok=True)
        return {}
    return item


def status():
    with locked():
        raw = AUTHORIZED.read_bytes().decode()
        item = pending(raw)
        host = parse(command("ssh-keygen", "-y", "-P", "", "-f", str(HOST), text=True).stdout)
        return {"host": host, "admin": [meta for _, meta in entries(raw)], "revision": revision(raw),
                "pending": {k: item[k] for k in ("id", "action", "fingerprint", "label") if k in item}}


def stage(fields):
    with locked():
        raw = AUTHORIZED.read_bytes().decode()
        if fields.get("revision") != revision(raw):
            raise Conflict("Die SSH-Schlüsselliste hat sich geändert. Bitte aktualisieren.")
        previous = pending(raw)
        action = fields.get("action")
        if action == "cancel":
            if previous.get("id") != fields.get("id") or not previous:
                raise Conflict("Der SSH-Auftrag ist abgelaufen.")
            (STATE / "request").unlink()
            record("ssh_admin", "Auftrag verworfen · " + previous["fingerprint"])
            return
        if previous:
            raise Conflict("Zuerst den ausstehenden SSH-Auftrag bestätigen oder verwerfen.")
        rows = [meta for _, meta in entries(raw)]
        if action == "add":
            key = parse(fields.get("public"), fields.get("label"))
            if any(key["public"].split()[1] in line.split() for line in raw.splitlines()):
                raise Conflict("Dieser Schlüssel ist bereits hinterlegt.")
        elif action == "remove":
            matches = [meta for meta in rows if meta["fingerprint"] and meta["fingerprint"] == fields.get("fingerprint")]
            if len(matches) != 1 or matches[0].get("protected"):
                raise Conflict("Der Schlüssel fehlt oder ist nicht eindeutig.")
            key = matches[0]
            if not any(not meta.get("protected") and meta["fingerprint"] != key["fingerprint"] for meta in rows):
                raise Conflict("Der letzte verwaltbare Root-Schlüssel muss erhalten bleiben.")
        else:
            raise ValueError("Unbekannte SSH-Aktion.")
        item = {**key, "action": action, "revision": revision(raw), "id": secrets.token_hex(12),
                "created": time.time(), "expires": time.monotonic() + 300}
        save(STATE / "request", item)
        record("ssh_admin", "Zur SSH-Bestätigung vorgemerkt · " + key["fingerprint"])


def commit(ticket, auth_path, agree):
    with locked():
        raw = AUTHORIZED.read_bytes().decode()
        item = pending(raw)
        if not item or ticket != item["id"]:
            raise Conflict("Der Auftrag ist ungültig, abgelaufen oder der Bestand hat sich geändert.")
    if not agree(item):
        raise Conflict("Der Auftrag wurde nicht bestätigt.")
    with locked():
        raw = AUTHORIZED.read_bytes().decode()
        if pending(raw).get("id") != ticket:
            raise Conflict("Der Auftrag ist abgelaufen oder der Schlüsselbestand hat sich geändert.")
        rows = entries(raw)
        info = auth_path.read_text().splitlines()
        used = {parse(line[len("publickey "):])["fingerprint"] for line in info if line.startswith("publickey ")}
        if auth_path.stat().st_mtime < item["created"]:
            raise Conflict("Bitte nach der Vormerkung eine neue SSH-Verbindung öffnen.")
        remaining = {meta["fingerprint"] for _, meta in rows if meta["fingerprint"] and not meta.get("protected")}
        if item["action"] == "remove":
            remaining.discard(item["fingerprint"])
            if not remaining.intersection(used):
                raise Conflict("Bitte eine neue SSH-Verbindung mit einem anderen hinterlegten Schlüssel öffnen.")
        elif not used.intersection(remaining):
            raise Conflict("Eine SSH-Anmeldung mit einem bestehenden Administrationsschlüssel ist erforderlich.")
        if time.monotonic() >= item["expires"] or AUTHORIZED.read_bytes() != raw.encode():
            raise Conflict("Der Auftrag ist abgelaufen oder der Schlüsselbestand hat sich geändert.")
        if item["action"] == "add":
            updated = raw + ("" if not raw or raw.endswith("\n") else "\n") + item["public"] + "\n"
        else:
            target = next(line for line, meta in rows if meta["fingerprint"] == item["fingerprint"])
            updated = "".join(line for line in raw.splitlines(keepends=True) if line.rstrip("\r\n") != target)
        atomic_write(AUTHORIZED, updated, AUTHORIZED.stat().st_mode & 0o777)
        (STATE / "request").unlink()
        record("ssh_admin", ("Zugelassen" if item["action"] == "add" else "Widerrufen") + " · " + item["fingerprint"])


def prompt(item):
    verb = "Zulassen" if item["action"] == "add" else "Widerrufen"
    with open("/dev/tty") as tty, open("/dev/tty", "w") as out:
        out.write(f"{verb}: {item['label']} · {item['fingerprint']}\nZum Bestätigen ja eingeben: ")
        out.flush()
        return tty.readline().strip() == "ja"


if __name__ == "__main__":
    try:
        if os.getuid() or len(sys.argv) != 2 or not re.fullmatch("[a-f0-9]{24}", sys.argv[1]) or not os.getenv("SSH_CONNECTION") or not os.getenv("SSH_USER_AUTH"):
            raise ValueError("Aufruf in einer neuen Root-SSH-Sitzung: pelican-ssh-bestaetigen AUFTRAG")
        commit(sys.argv[1], Path(os.environ["SSH_USER_AUTH"]), prompt)
        print("SSH-Schlüsselbestand aktualisiert.")
    except (OSError, ValueError, Conflict) as exc:
        sys.exit(str(exc))
