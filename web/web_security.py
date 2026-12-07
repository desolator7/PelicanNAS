"""Web credentials and session administration for the HTTPS request handler."""

import secrets
import time
from datetime import datetime

import security_audit
import web_credentials


def browser_name(agent):
    for marker, name in (("Edg/", "Edge"), ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"),
                         ("Chrome/", "Chrome"), ("CriOS/", "Chrome"), ("Safari/", "Safari")):
        if marker in agent:
            return name
    return "Webclient"


class SecurityHandler:
    def credential_status(self, user, password, *, login_token=None, new_password=None):
        server = self.server
        client = self.client_address[0]
        if not server.hash_lock.acquire(blocking=False):
            return 429, "Eine Anmeldung wird gerade geprüft. Bitte versuche es erneut."
        try:
            now = time.monotonic()
            attempts = [t for t in server.failed.get(client, []) if now - t < 60]
            if len(attempts) >= 6:
                return 429, "Zu viele Anmeldeversuche. Bitte warte eine Minute."
            encoded = web_credentials.load_hash()
            if user != server.username or not web_credentials.verify(encoded, password):
                server.failed[client] = [*attempts, now]
                security_audit.record("login_failed", client)
                return 401, "Benutzername oder Passwort ist falsch."
            server.failed.pop(client, None)
            if new_password is not None or web_credentials.LEGACY.fullmatch(encoded):
                updated = web_credentials.HASHER.hash(password if new_password is None else new_password)
                result = self.root_call("web_password_store", expected=web_credentials.fingerprint(encoded),
                                        encoded=updated)
                if not result.get("data", {}).get("updated"):
                    return 503, "Das Webpasswort konnte nicht sicher gespeichert werden."
                with server.auth_lock:
                    if new_password is not None:
                        server.sessions.clear()
                security_audit.record("password_changed" if new_password is not None else "password_migrated", client)
            if login_token is not None:
                with server.auth_lock:
                    self.prune_sessions()
                    server.sessions.pop(self.session_token(), None)
                    server.sessions[login_token] = {
                        "id": secrets.token_hex(16), "expires": time.monotonic() + server.session_seconds,
                        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "address": client, "browser": browser_name(self.headers.get("User-Agent", "")),
                    }
                security_audit.record("login", client)
            return 200, ""
        except (OSError, ValueError):
            return 503, "Die Anmeldeprüfung ist derzeit nicht verfügbar."
        finally:
            server.hash_lock.release()

    def prune_sessions(self):
        now = time.monotonic()
        sessions = self.server.sessions
        for key in [key for key, session in sessions.items() if session["expires"] <= now]:
            del sessions[key]

    def security_state(self):
        with self.server.auth_lock:
            self.prune_sessions()
            token = self.session_token()
            rows = [{field: session[field] for field in ("id", "time", "address", "browser")}
                    | {"current": key == token} for key, session in self.server.sessions.items()]
        self.reply_json(200, {"username": self.server.username.decode(),
                              "argon2": web_credentials.load_hash().startswith("$argon2id$"),
                              "sessions": list(reversed(rows))})

    def security_change(self, data):
        action = data.get("action")
        if action == "password":
            old, new = data.get("current"), data.get("password")
            if not isinstance(old, str) or not isinstance(new, str) or not 12 <= len(new) or len(new.encode()) > 512:
                self.reply_json(400, {"error": "Das neue Passwort benötigt mindestens 12 Zeichen und maximal 512 UTF-8-Bytes."})
                return
            if old == new:
                self.reply_json(400, {"error": "Bitte ein neues Passwort wählen."})
                return
            status, error = self.credential_status(self.server.username, old.encode(), new_password=new.encode())
            if error:
                self.reply_json(403 if status == 401 else status, {"error": error}, self.retry_header(status))
            else:
                self.reply_json(200, {"changed": True}, self.session_header("", 0))
            return
        if action not in ("revoke", "revoke_others"):
            self.reply_json(400, {"error": "Unbekannte Sitzungsaktion."})
            return
        token = self.session_token()
        with self.server.auth_lock:
            self.prune_sessions()
            if token not in self.server.sessions:
                self.reply_json(401, {"error": "Die Sitzung ist abgelaufen."})
                return
            removed = [key for key, row in self.server.sessions.items()
                       if key != token and (action == "revoke_others" or row["id"] == data.get("id"))]
            for key in removed:
                del self.server.sessions[key]
        if removed:
            security_audit.record("session_revoked", f"{self.client_address[0]} · {len(removed)}")
        self.security_state()
