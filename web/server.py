#!/usr/bin/env python3
"""HTTPS dashboard. System operations are delegated over a local socket."""

import base64
import binascii
import hashlib
import ipaddress
import json
import secrets
import shutil
import socket
import ssl
import time
from contextlib import contextmanager
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, Lock
from urllib.parse import parse_qsl, quote, urlsplit

import security_audit
import web_security
import tls_identity
import file_stream
import lan

FILES = Path(__file__).with_name("static")
CONFIG = Path("/etc/pelicannas/web")
ADDRESS = ("0.0.0.0", 8443)
CONTROL = "/run/pelican-web-control.sock"
# The socket unit serves eight requests. Queue bursts from dashboard tabs here.
CONTROL_SLOTS = BoundedSemaphore(4)
SESSION_COOKIE = "__Host-pelican-session"
SESSION_SECONDS = 12 * 60 * 60
RETRY_SECONDS = 60
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"),
          "/identities.js": ("identities.js", "text/javascript; charset=utf-8"),
          "/security.js": ("security.js", "text/javascript; charset=utf-8"),
          "/interface.js": ("interface.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"),
          "/familjen-grotesk.woff2": ("familjen-grotesk.woff2", "font/woff2"),
          "/ibm-plex-sans.woff2": ("ibm-plex-sans.woff2", "font/woff2"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/access.js": ("access.js", "text/javascript; charset=utf-8"),
          "/transfer.js": ("transfer.js", "text/javascript; charset=utf-8"),
          "/cloud.js": ("cloud.js", "text/javascript; charset=utf-8"),
          "/cloud/oauth/callback": ("cloud-oauth.html", "text/html; charset=utf-8"),
          "/cloud-oauth.js": ("cloud-oauth.js", "text/javascript; charset=utf-8"),
          "/file-manager.js": ("file-manager.js", "text/javascript; charset=utf-8"),
          "/snapshots.js": ("snapshots.js", "text/javascript; charset=utf-8"),
          "/storage-health.js": ("storage-health.js", "text/javascript; charset=utf-8"),
          "/lan-ipv4.js": ("lan-ipv4.js", "text/javascript; charset=utf-8"),
          "/sessions.js": ("sessions.js", "text/javascript; charset=utf-8")}
PUBLIC_ASSETS = {"/style.css", "/familjen-grotesk.woff2", "/ibm-plex-sans.woff2",
                 "/cloud/oauth/callback", "/cloud-oauth.js"}
FEATURES = {
    "/api/recovery": "recovery",
    "/api/snapshots": "snapshots",
    "/api/storage-health": "storage_health",
    "/api/sessions": "sessions",
    "/api/transfer": "transfer",
    "/api/transfer/jobs": "transfer_jobs",
    "/api/transfer/conflicts": "transfer_conflicts",
    "/api/cloud": "cloud",
}


def control(operation, **fields):
    if not CONTROL_SLOTS.acquire(timeout=12):
        raise TimeoutError("Der Systemdienst ist ausgelastet.")
    try:
        read_only = operation.endswith("_status") or operation in ("status", "security_audit", "system_events")
        # A finished systemd socket instance can still count toward MaxConnections.
        # Only retry reads; a lost response to an update has an unknown outcome.
        for delay in (0, 0.3, 0.8, 1.5):
            if delay:
                time.sleep(delay)
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                    conn.settimeout(165 if operation == "usb_update" else 85)
                    conn.connect(CONTROL)
                    conn.sendall(json.dumps({"operation": operation, **fields}, ensure_ascii=False).encode() + b"\n")
                    with conn.makefile("rb") as reply:
                        limit = 1048576 if operation.startswith("transfer_jobs_") else 262144
                        return json.loads(reply.readline(limit + 1))
            except (ConnectionResetError, BrokenPipeError, json.JSONDecodeError):
                if not read_only or delay == 1.5:
                    raise
    finally:
        CONTROL_SLOTS.release()


@contextmanager
def file_service(fields):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(85)
        conn.connect(file_stream.SOCKET)
        conn.sendall(file_stream.message(fields))
        if fields["action"] in ("copy", "purge", "move", "delete", "rename"):
            conn.settimeout(None)
        with conn.makefile("rb") as incoming, conn.makefile("wb") as outgoing:
            yield incoming, outgoing


def file_query(query, *, multi=False):
    pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=54, errors="strict")
    fields = {}
    names = []
    for key, value in pairs:
        if multi and key == "name":
            names.append(value)
        elif key in fields:
            raise ValueError("Doppelte Dateiparameter.")
        else:
            fields[key] = value
    fields.pop("action", None)
    if multi:
        fields["names"] = names
    return fields


class Handler(web_security.SecurityHandler, BaseHTTPRequestHandler):
    root_call = staticmethod(control)
    server_version = "PelicanNAS"
    sys_version = ""

    def log_message(self, _format, *_args):
        pass

    def response_headers(self, status, content_type, length, headers):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer" if self.path.startswith("/cloud/oauth/callback") else "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()

    def respond(self, status, body, content_type, headers=()):
        self.response_headers(status, content_type, len(body), headers)
        self.wfile.write(body)

    def reply_json(self, status, value, headers=()):
        self.respond(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8", headers)

    def session_token(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
        except CookieError:
            return ""
        return cookie.value if cookie else ""

    def has_session(self):
        token = self.session_token()
        with self.server.auth_lock:
            session = self.server.sessions.get(token)
            if session and session["expires"] > time.monotonic():
                return True
            self.server.sessions.pop(token, None)
            return False

    def authorize_api(self):
        if self.has_session():
            return True
        # Existing scripts can still send credentials explicitly.
        authorization = self.headers.get("Authorization", "")
        status, error = 401, "Anmeldung erforderlich."
        if authorization and self.headers.get("X-Pelican-Session") != "1":
            try:
                scheme, encoded = authorization.split(" ", 1)
                if scheme.lower() != "basic" or len(encoded) > 1024:
                    raise ValueError
                user, password = base64.b64decode(encoded, validate=True).split(b":", 1)
            except (ValueError, binascii.Error):
                user, password = b"", b""
            status, error = self.credential_status(user, password)
        if status == 200:
            return True
        self.reply_json(status, {"error": error}, self.retry_header(status))
        return False

    @staticmethod
    def retry_header(status):
        return [("Retry-After", str(RETRY_SECONDS))] if status == 429 else []

    def redirect(self, path, headers=()):
        self.respond(303, b"", "text/plain; charset=utf-8", [("Location", path), *headers])

    def login_page(self, status=200, error=""):
        page = (FILES / "login.html").read_text(encoding="utf-8")
        page = page.replace("<!-- LOGIN_ERROR -->", escape(error))
        page = page.replace(" data-login-credentials", ' aria-invalid="true"' if status == 401 else "")
        self.respond(status, page.encode(), "text/html; charset=utf-8", self.retry_header(status))

    def session_header(self, token, max_age):
        return [("Set-Cookie", f"{SESSION_COOKIE}={token}; Max-Age={max_age}; Path=/; Secure; HttpOnly; SameSite=Strict")]

    def handle_auth_form(self, path):
        host = self.headers.get("Host", "")
        if not host or self.headers.get("Origin") != f"https://{host}":
            self.login_page(403, "Die Anfrage wurde abgewiesen. Öffne PelicanNAS erneut im Browser.")
            return
        if path == "/logout":
            with self.server.auth_lock:
                removed = self.server.sessions.pop(self.session_token(), None)
            if removed:
                security_audit.record("logout", self.client_address[0])
            self.redirect("/login", self.session_header("", 0))
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() != "application/x-www-form-urlencoded" or not 0 < size <= 4096:
                raise ValueError
            raw = self.rfile.read(size).decode("ascii")
            fields = dict(parse_qsl(raw, strict_parsing=True, errors="strict", max_num_fields=2))
            user, password = fields["username"].encode(), fields["password"].encode()
            if not user or not password or len(user) > 128 or len(password) > 512:
                raise ValueError
        except (KeyError, ValueError):
            self.login_page(400, "Bitte gib einen gültigen Benutzernamen und ein Passwort ein.")
            return
        token = secrets.token_urlsafe(32)
        status, error = self.credential_status(user, password, login_token=token)
        if status != 200:
            self.login_page(status, error)
            return
        self.redirect("/", self.session_header(token, SESSION_SECONDS))

    def emergency(self):
        return self.connection.getsockname()[0] == str(lan.EMERGENCY_IP)

    def lan_ipv4_request(self, data=None):
        if not self.has_session() or (data is not None and
                self.headers.get("Origin") != "https://" + self.headers.get("Host", "")):
            self.reply_json(403, {"error": "Eine Websitzung auf diesem NAS ist erforderlich."})
            return
        if data is None:
            self.answer_control("lan_ipv4_status")
        else:
            self.answer_control("lan_ipv4_update", fields=data)

    def allow_client(self):
        client = ipaddress.ip_address(self.client_address[0])
        if self.emergency():
            if client in lan.EMERGENCY_NET:
                return True
        elif client in lan.LOOPBACK or any(client in network for network in lan.networks()):
            return True
        self.reply_json(403, {"error": "Zugriff nur aus dem Heimnetz."})
        return False

    def identity_get(self, path):
        if not self.has_session():
            self.reply_json(403, {"error": "Bitte im Webinterface anmelden."})
            return
        if path == "/api/security/identities":
            self.answer_control("identity_status")
            return
        files = {"active": "pelicannas.crt", "candidate": "pelicannas-entwurf.crt",
                 "csr": "pelicannas.csr", "host": "pelicannas-host.pub"}
        which = path.rsplit("/", 1)[-1]
        if path != "/api/security/identities/" + which or which not in files:
            self.reply_json(404, {"error": "Datei nicht gefunden."})
            return
        try:
            reply = control("identity_download", which=which)
            if "data" in reply:
                self.respond(200, reply["data"].encode(), "application/octet-stream",
                             [("Content-Disposition", f'attachment; filename="{files[which]}"')])
            else:
                self.reply_json(reply.get("status", 503), {"error": reply.get("error", "Datei nicht verfügbar.")})
        except (OSError, ValueError):
            self.reply_json(503, {"error": "Der Systemdienst ist nicht erreichbar."})

    def answer_control(self, operation, **fields):
        try:
            reply = control(operation, **fields)
            if "data" in reply:
                self.reply_json(200, reply["data"])
            else:
                self.reply_json(reply.get("status", 503), {"error": reply.get("error", "Systemdienst ist nicht erreichbar.")})
        except (OSError, ValueError):
            self.reply_json(503, {"error": "Der Systemdienst antwortet gerade nicht."})

    def file_response(self, reply):
        if "data" in reply:
            self.reply_json(200, reply["data"])
        else:
            self.reply_json(reply["status"], {"error": reply["error"]})

    def handle_files(self, fields, upload=False):
        try:
            with file_service(fields) as (incoming, outgoing):
                reply = file_stream.read_message(incoming, file_stream.REPLY_LIMIT)
                if upload and reply.get("continue") is True:
                    file_stream.copy_bytes(self.rfile, outgoing, fields["length"])
                    outgoing.flush()
                    reply = file_stream.read_message(incoming)
        except EOFError:
            reply = {"status": 400, "error": "Der Upload wurde unterbrochen."}
        except (OSError, ValueError):
            reply = {"status": 503, "error": "Der Dateidienst antwortet gerade nicht."}
        try:
            self.file_response(reply)
        except (ConnectionError, ssl.SSLEOFError):
            pass

    def serve_download(self, fields):
        started = False
        try:
            with file_service(fields) as (incoming, _):
                reply = file_stream.read_message(incoming)
                if "error" in reply:
                    self.file_response(reply)
                    return
                length = reply["length"]
                name = quote(reply["name"], safe="")
                headers = [("Content-Disposition", f"attachment; filename*=UTF-8''{name}"),
                           ("Connection", "close")]
                self.close_connection = True
                if length is None:
                    self.protocol_version = "HTTP/1.1"
                    headers.append(("Transfer-Encoding", "chunked"))
                started = True
                self.response_headers(200, "application/zip" if length is None else "application/octet-stream",
                                      length, headers)
                if length is None:
                    shutil.copyfileobj(incoming, self.wfile, length=file_stream.BLOCK)
                else:
                    file_stream.copy_bytes(incoming, self.wfile, length)
        except (OSError, ValueError, EOFError):
            if not started:
                self.reply_json(503, {"error": "Der Dateidienst antwortet gerade nicht."})

    def handle_file_get(self, route):
        version_action = {
            "/api/files/versions": "versions",
            "/api/files/versions/download": "version-download",
            "/api/files/versions/restore": "version-status",
        }.get(route.path)
        download = route.path == "/api/files/download"
        try:
            fields = file_query(route.query, multi=download)
        except ValueError:
            self.reply_json(400, {"error": "Ungültige Dateiparameter."})
            return
        if version_action == "version-download":
            self.serve_download({**fields, "action": version_action})
        elif version_action:
            self.handle_files({**fields, "action": version_action})
        elif download:
            self.serve_download({**fields, "action": "download"})
        else:
            action = "trash-list" if route.path == "/api/files/trash" else "list"
            self.handle_files({**fields, "action": action})

    def handle_file_post(self, route):
        upload = route.path == "/api/files/upload"
        content_type = "application/octet-stream" if upload else "application/json"
        if (self.headers.get("X-Pelican-Request") != "1" or self.headers.get_content_type() != content_type
                or self.headers.get_all("Transfer-Encoding") is not None):
            self.reply_json(403, {"error": "Anfrage wurde abgewiesen."})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
                raise ValueError
            length = int(lengths[0])
            if upload:
                if length > 2**63 - 1:
                    raise ValueError
                fields = {**file_query(route.query), "action": "upload", "length": length}
            else:
                if not 0 < length <= file_stream.MESSAGE_LIMIT:
                    raise ValueError
                fields = json.loads(self.rfile.read(length))
                if not isinstance(fields, dict) or fields.get("action") not in (
                    "delete", "mkdir", "rename", "copy", "move", "restore", "purge", "version-restore"
                ):
                    raise ValueError
        except ValueError:
            self.reply_json(400, {"error": "Ungültige Dateianfrage."})
            return
        self.handle_files(fields, upload)

    def do_GET(self):
        if not self.allow_client():
            return
        route = urlsplit(self.path)
        path = route.path
        emergency = self.emergency()
        if emergency and path not in {"/", "/login", "/api/lan/ipv4", "/lan-ipv4.js", "/style.css",
                                      "/familjen-grotesk.woff2", "/ibm-plex-sans.woff2"}:
            self.reply_json(403, {"error": "Über die Notfall-Adresse ist nur die IPv4-Konfiguration erreichbar."})
            return
        if path == "/api/lan/ipv4":
            self.lan_ipv4_request()
            return
        if path == "/login":
            if self.has_session():
                self.redirect("/")
            else:
                self.login_page()
            return
        if path in ASSETS:
            if path not in PUBLIC_ASSETS and not self.has_session():
                self.redirect("/login")
                return
            filename, content_type = ASSETS[path]
            if emergency and path == "/":
                filename = "lan-emergency.html"
            self.respond(200, (FILES / filename).read_bytes(), content_type)
            return
        if not self.authorize_api():
            return
        if path == "/api/security/identities" or path.startswith("/api/security/identities/"):
            self.identity_get(path)
        elif path in ("/api/security", "/api/security/audit", "/api/security/mqtt"):
            if not self.has_session():
                self.reply_json(403, {"error": "Bitte im Webinterface anmelden."})
            elif path == "/api/security":
                self.security_state()
            else:
                self.answer_control("security_audit" if path.endswith("/audit") else "mqtt_status")
        elif path in {"/api/files", "/api/files/download", "/api/files/trash", "/api/files/versions",
                    "/api/files/versions/download", "/api/files/versions/restore"}:
            self.handle_file_get(route)
        elif path == "/api/transfer/report":
            try:
                fields = file_query(route.query)
            except ValueError:
                self.reply_json(400, {"error": "Ungültige Transferkennung."})
                return
            self.serve_download({"action": "transfer-report", "id": fields.get("id")})
        elif path == "/api/status":
            self.answer_control("status")
        elif path == "/api/system/events":
            self.answer_control("system_events", category=route.query or "services")
        elif path == "/api/power":
            self.answer_control("power_status")
        elif path == "/api/access":
            self.answer_control("access_status")
        elif path == "/api/usb":
            self.answer_control("usb_status")
        elif path in FEATURES:
            try:
                pairs = parse_qsl(route.query, keep_blank_values=True, max_num_fields=8)
                fields = dict(pairs)
                if len(fields) != len(pairs) or len(route.query) > 8192:
                    raise ValueError
            except ValueError:
                self.reply_json(400, {"error": "Ungültige Parameter."})
                return
            self.answer_control(FEATURES[path] + "_status", fields=fields)
        else:
            self.reply_json(404, {"error": "Seite nicht gefunden."})

    def do_POST(self):
        if not self.allow_client():
            return
        route = urlsplit(self.path)
        path = route.path
        if self.emergency() and path not in {"/login", "/logout", "/api/lan/ipv4"}:
            self.reply_json(403, {"error": "Über die Notfall-Adresse ist nur die IPv4-Konfiguration erreichbar."})
            return
        if path in {"/login", "/logout"}:
            self.handle_auth_form(path)
            return
        if not self.authorize_api():
            return
        if path in {"/api/files", "/api/files/upload"}:
            self.handle_file_post(route)
            return
        if self.headers.get("X-Pelican-Request") != "1" or self.headers.get_content_type() != "application/json":
            self.reply_json(403, {"error": "Anfrage wurde abgewiesen."})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= (98304 if path == "/api/security/identities" else 12288):
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            self.reply_json(400, {"error": "Ungültige Anfrage."})
            return
        if path == "/api/lan/ipv4":
            self.lan_ipv4_request(data)
        elif path in ("/api/security", "/api/security/mqtt", "/api/security/identities"):
            if not self.has_session() or self.headers.get("Origin") != "https://" + self.headers.get("Host", ""):
                self.reply_json(403, {"error": "Eine Websitzung auf diesem NAS ist erforderlich."})
            elif path.endswith("/identities"):
                self.answer_control("identity_change", fields=data, served={
                    "version": self.connection.pelican_generation, "accepted": self.connection.pelican_accepted,
                    "host": urlsplit("https://" + self.headers["Host"]).hostname,
                })
            elif path.endswith("/mqtt"):
                self.answer_control("mqtt_change", fields=data)
            else:
                self.security_change(data)
        elif path == "/api/replication/schedule":
            self.answer_control("schedule", time=data.get("time"), enabled=data.get("enabled"))
        elif path == "/api/replication/run":
            self.answer_control("replicate")
        elif path == "/api/health/refresh":
            self.answer_control("health")
        elif path == "/api/power":
            self.answer_control("power_update", fields=data)
        elif path == "/api/system/power":
            self.answer_control("system_power", action=data.get("action"))
        elif path == "/api/access":
            self.answer_control("access_update", fields=data)
        elif path == "/api/cloud":
            origin = "https://" + self.headers.get("Host", "")
            if not self.has_session() or self.headers.get("Origin") != origin:
                self.reply_json(403, {"error": "Für Cloud-Verbindungen ist eine Web-Anmeldung erforderlich."})
                return
            session = hashlib.sha256(self.session_token().encode()).hexdigest()
            self.answer_control("cloud_update", fields=data, session=session, origin=origin)
        elif path == "/api/usb":
            self.answer_control("usb_update", fields=data)
        elif path in FEATURES:
            self.answer_control(FEATURES[path] + "_update", fields=data)
        else:
            self.reply_json(404, {"error": "Aktion nicht gefunden."})


class Server(ThreadingHTTPServer):
    def __init__(self):
        try:
            self.username = (CONFIG / "username").read_bytes().strip()
        except FileNotFoundError:
            self.username = b"admin"
        if not self.username or b":" in self.username:
            raise ValueError("Ungültiger Benutzername für das Webinterface.")
        self.hash_lock = Lock()
        self.session_seconds = SESSION_SECONDS
        self.auth_lock = Lock()
        self.failed = {}
        self.sessions = {}
        self.generation = tls_identity.active(CONFIG)
        self.tls = tls_identity.context(tls_identity.directory(CONFIG, self.generation))
        super().__init__(ADDRESS, Handler)

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(12)
        try:
            version = tls_identity.active(CONFIG)
            if version != self.generation:
                self.tls = tls_identity.context(tls_identity.directory(CONFIG, version))
                self.generation = version
            wrapped = self.tls.wrap_socket(conn, server_side=True, do_handshake_on_connect=False)
            wrapped.pelican_accepted = time.monotonic()
            wrapped.pelican_generation = version
            return wrapped, address
        except (OSError, ValueError):
            conn.close()
            raise


if __name__ == "__main__":
    Server().serve_forever()
