#!/usr/bin/env python3
"""HTTPS dashboard. System operations are delegated over a local socket."""

import base64
import binascii
import hashlib
import hmac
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
from threading import Lock
from urllib.parse import parse_qsl, quote, urlsplit

import file_stream
import lan

FILES = Path(__file__).with_name("static")
CONFIG = Path("/etc/pelicannas/web")
ADDRESS = ("0.0.0.0", 8443)
CONTROL = "/run/pelican-web-control.sock"
SESSION_COOKIE = "__Host-pelican-session"
SESSION_SECONDS = 12 * 60 * 60
RETRY_SECONDS = 60
MAX_ATTEMPTS = 6
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"),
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
          "/sessions.js": ("sessions.js", "text/javascript; charset=utf-8")}
PUBLIC_ASSETS = {"/style.css", "/familjen-grotesk.woff2", "/ibm-plex-sans.woff2",
                 "/cloud/oauth/callback", "/cloud-oauth.js"}
FEATURES = {
    "/api/snapshots": "snapshots",
    "/api/storage-health": "storage_health",
    "/api/sessions": "sessions",
    "/api/transfer": "transfer",
    "/api/transfer/jobs": "transfer_jobs",
    "/api/cloud": "cloud",
}


def control(operation, **fields):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(165 if operation == "usb_update" else 85)
        conn.connect(CONTROL)
        conn.sendall(json.dumps({"operation": operation, **fields}, ensure_ascii=False).encode() + b"\n")
        with conn.makefile("rb") as reply:
            limit = 1048576 if operation.startswith("transfer_jobs_") else 262144
            return json.loads(reply.readline(limit + 1))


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


class Handler(BaseHTTPRequestHandler):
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

    def credential_status(self, user, password):
        client = self.client_address[0]
        now = time.monotonic()
        with self.server.auth_lock:
            attempts = [t for t in self.server.failed.get(client, []) if now - t < RETRY_SECONDS]
            if len(attempts) >= MAX_ATTEMPTS:
                return 429, "Zu viele Anmeldeversuche. Bitte warte eine Minute."
            valid = user == self.server.username and hmac.compare_digest(
                hashlib.sha256(password).hexdigest(), self.server.password_hash
            )
            if valid:
                self.server.failed.pop(client, None)
                return 200, ""
            self.server.failed[client] = [*attempts, now]
            return 401, "Benutzername oder Passwort ist falsch."

    def session_token(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
        except CookieError:
            return ""
        return cookie.value if cookie else ""

    def has_session(self):
        token = self.session_token()
        with self.server.auth_lock:
            expires = self.server.sessions.get(token, 0)
            if expires > time.monotonic():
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
                self.server.sessions.pop(self.session_token(), None)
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
        status, error = self.credential_status(user, password)
        if status != 200:
            self.login_page(status, error)
            return
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self.server.auth_lock:
            self.server.sessions.pop(self.session_token(), None)
            self.server.sessions = {
                key: expires for key, expires in self.server.sessions.items() if expires > now
            }
            self.server.sessions[token] = now + SESSION_SECONDS
        self.redirect("/", self.session_header(token, SESSION_SECONDS))

    def allow_client(self):
        client = ipaddress.ip_address(self.client_address[0])
        if client in lan.LOOPBACK or any(client in network for network in lan.networks()):
            return True
        self.reply_json(403, {"error": "Zugriff nur aus dem Heimnetz."})
        return False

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
        download = route.path == "/api/files/download"
        try:
            fields = file_query(route.query, multi=download)
        except ValueError:
            self.reply_json(400, {"error": "Ungültige Dateiparameter."})
            return
        if download:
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
                    "delete", "mkdir", "rename", "copy", "move", "restore", "purge"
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
            self.respond(200, (FILES / filename).read_bytes(), content_type)
            return
        if not self.authorize_api():
            return
        if path in {"/api/files", "/api/files/download", "/api/files/trash"}:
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
            if not 0 < size <= 12288:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            self.reply_json(400, {"error": "Ungültige Anfrage."})
            return
        if path == "/api/replication/schedule":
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
        self.password_hash = (CONFIG / "password.sha256").read_text().strip()
        self.auth_lock = Lock()
        self.failed = {}
        self.sessions = {}
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls.load_cert_chain(CONFIG / "tls.crt", CONFIG / "tls.key")
        super().__init__(ADDRESS, Handler)

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(12)
        return self.tls.wrap_socket(conn, server_side=True, do_handshake_on_connect=False), address


if __name__ == "__main__":
    Server().serve_forever()
