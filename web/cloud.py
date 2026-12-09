"""Private Rclone configurations and authenticated cloud connections."""

import base64
import configparser
import fcntl
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from nas_common import Conflict, atomic_write, load, save

DIRECTORY = Path("/etc/pelicannas/cloud")
PENDING = Path("/run/pelican-cloud/oauth")
ICLOUD_PENDING = PENDING.with_name("icloud")
ICLOUD_LOGIN_SECONDS = 600
CALLBACK = "/cloud/oauth/callback"
IDENTITY = re.compile(r"cloud-[0-9a-f]{24}")
MICROSOFT_GUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
COPY_TRANSFERS = 2
DEBIAN_RCLONE = "/usr/bin/rclone"
ICLOUD_RCLONE = "/opt/rclone/1.76.0/rclone"
PROVIDERS = {
    "drive": ("https://accounts.google.com/o/oauth2/v2/auth",
              "https://oauth2.googleapis.com/token", "https://www.googleapis.com/auth/drive"),
    "onedrive": ("https://login.microsoftonline.com/{authority}/oauth2/v2.0/authorize",
                 "https://login.microsoftonline.com/{authority}/oauth2/v2.0/token",
                 "https://graph.microsoft.com/Files.ReadWrite offline_access"),
}
LABELS = {"drive": "Google Drive", "onedrive": "OneDrive", "nextcloud": "Nextcloud",
          "iclouddrive": "iCloud Drive (experimentell)"}


def is_cloud(value):
    return isinstance(value, str) and IDENTITY.fullmatch(value) is not None


def text(value, label, limit, *, empty=False):
    if (not isinstance(value, str) or (not value and not empty) or len(value) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"{label} ist ungültig.")
    return value


def path_parts(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) > 2048:
        raise ValueError("Ungültiger Cloud-Ordnerpfad.")
    parts = tuple(value.split("/")) if value else ()
    for part in parts:
        name(part)
    return parts


def internal_name(value):
    return value.casefold() == ".pelican-trash" or value.casefold().startswith(".pelican-transfer-")


def name(value):
    text(value, "Der Cloud-Dateiname", 255)
    if value in {".", ".."} or "/" in value or internal_name(value) or len(value.encode("utf-8")) > 255:
        raise ValueError("Ungültiger Cloud-Dateiname.")
    return value


def https_url(value, *, origin=False):
    value = text(value, "Die HTTPS-Adresse", 2048)
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or "\\" in value or any(char.isspace() for char in value)
            or (origin and parsed.path not in ("", "/"))):
        raise ValueError("Bitte eine gültige HTTPS-Adresse ohne Zugangsdaten eingeben.")
    port = parsed.port
    if port == 0:
        raise ValueError("Ungültiger HTTPS-Port.")
    return value.rstrip("/")


def registry():
    return load(DIRECTORY / "connections.json", {})


def status(fields=None):
    if fields:
        identity = fields.get("id")
        connection = registered(identity)
        parts = path_parts(fields.get("path", ""))
        remote = Remote(identity, connection={**connection, "root": ""})
        remote.require_directory(parts)
        folders = []
        for key, item in remote.entries(parts).items():
            if not item.get("IsDir") or unsupported(item):
                continue
            try:
                folders.append(name(key))
            except ValueError:
                continue
        after = fields.get("after", "")
        page = sorted(folder for folder in folders if folder > after)[:51]
        return {"folders": page[:50], "next": page[49] if len(page) == 51 else None}
    return {"available": os.access(DEBIAN_RCLONE, os.X_OK),
            "icloudAvailable": os.access(ICLOUD_RCLONE, os.X_OK), "connections": [
        {key: connection[key] for key in ("id", "label", "provider", "root", "readOnly", "microsoftAuthority")
         if key in connection}
        for connection in registry().values()
    ]}


def registered(identity):
    if not is_cloud(identity):
        raise ValueError("Ungültige Cloud-Verbindung.")
    connection = registry().get(identity)
    if not connection:
        raise Conflict("Die Cloud-Verbindung ist nicht mehr eingerichtet.")
    return connection


def config_path(identity):
    return DIRECTORY / (identity + ".conf")


def write_config(path, settings):
    parser = configparser.ConfigParser(interpolation=None)
    parser["pelican"] = settings
    output = io.StringIO()
    parser.write(output, space_around_delimiters=False)
    atomic_write(path, output.getvalue())


def read_config(path):
    parser = configparser.ConfigParser(interpolation=None)
    with path.open() as handle:
        parser.read_file(handle)
    return dict(parser["pelican"])


@contextmanager
def config_lock(path):
    with path.with_suffix(".lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Conflict("Für diese Cloud-Verbindung läuft bereits eine Dateiaktion.") from None
        yield


def arguments(path, operation, *args, provider=None):
    binary = ICLOUD_RCLONE if provider == "iclouddrive" else DEBIAN_RCLONE
    if not os.access(binary, os.X_OK):
        if provider == "iclouddrive":
            raise Conflict("Das experimentelle Rclone für iCloud Drive fehlt auf dem NAS.")
        raise Conflict("Rclone fehlt auf dem NAS.")
    return (binary, "--config", str(path), "--log-level", "ERROR", "--contimeout", "8s",
            "--timeout", "25s", "--retries", "1", "--low-level-retries", "2",
            "--buffer-size", "2M", operation, *args)


def rclone_environment():
    # Keep Rclone's config and temporary data independent of the invoking service.
    PENDING.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return {"PATH": os.defpath, "LANG": "C.UTF-8", "HOME": str(DIRECTORY),
            "TMPDIR": str(PENDING.parent)}


class Remote:
    def __init__(self, identity, *, connection=None, config=None):
        self.connection = connection if connection is not None else registered(identity)
        self.config = config if config is not None else config_path(identity)
        self.root = tuple(self.connection["root"].split("/")) if self.connection["root"] else ()

    def writable(self):
        if self.connection["readOnly"]:
            raise Conflict("Die Cloud-Verbindung ist schreibgeschützt.")

    def spec(self, parts):
        return "pelican:" + "/".join((*self.root, *parts))

    def run(self, operation, *args, missing=False, timeout=50, input_bytes=None):
        with config_lock(self.config):
            try:
                result = subprocess.run(arguments(self.config, operation, *args,
                                                  provider=self.connection["provider"]), input=input_bytes,
                                        capture_output=True, timeout=timeout, env=rclone_environment())
            except subprocess.TimeoutExpired:
                raise Conflict("Die Cloud-Verbindung hat nicht rechtzeitig geantwortet.") from None
        if missing and result.returncode in (3, 4):
            return None
        if operation == "touch" and b"failed to touch: can't set modified time" in result.stderr:
            return None
        if result.returncode:
            raise Conflict(f"{LABELS[self.connection['provider']]} konnte die Dateiaktion nicht abschließen. Prüfe Verbindung, Anmeldung und Zugriffsrechte.")
        return result.stdout

    @contextmanager
    def stream(self, operation, *args, upload=False):
        with config_lock(self.config):
            with subprocess.Popen(arguments(self.config, operation, *args,
                                                  provider=self.connection["provider"]), env=rclone_environment(),
                                  stdin=subprocess.PIPE if upload else subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL if upload else subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as process:
                try:
                    handle = process.stdin if upload else process.stdout
                    yield handle
                    handle.close()
                    if process.wait(timeout=55):
                        raise Conflict("Die Cloud-Datei konnte nicht vollständig übertragen werden.")
                except BaseException:
                    process.kill()
                    raise

    def copy_folder(self, parts, target_fd, on_stats):
        destination = f"/proc/self/fd/{target_fd}"
        args = arguments(self.config, "copy", "--log-level", "NOTICE", "--use-json-log",
                         "--stats", "2s", "--stats-log-level", "NOTICE", "--create-empty-src-dirs",
                         "--transfers", str(COPY_TRANSFERS), "--checkers", "2",
                         "--multi-thread-streams", "0", "--no-unicode-normalization",
                         "--", self.spec(parts), destination, provider=self.connection["provider"])
        with config_lock(self.config), subprocess.Popen(
            args, env=rclone_environment(), pass_fds=(target_fd,), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace"
        ) as process:
            no_space = False
            try:
                for line in process.stderr:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if "stats" in event:
                        on_stats(event["stats"])
                    if event.get("level") == "error" and "no space left on device" in event.get("msg", "").lower():
                        no_space = True
                if process.wait():
                    if no_space:
                        raise Conflict("Auf dem Ziel ist nicht genug Speicherplatz verfügbar.")
                    raise Conflict("Rclone konnte den OneDrive-Ordner nicht vollständig kopieren.")
            except BaseException:
                if process.poll() is None:
                    process.kill()
                raise

    def raw_list(self, parts, *, missing=False, recursive=False, hashes=False):
        flags = ("--drive-skip-shortcuts=false",) if self.connection["provider"] == "drive" else ()
        if recursive:
            flags += ("--recursive",)
        if hashes:
            flags += ("--hash",)
        result = self.run("lsjson", "--no-mimetype", "--original", *flags, "--", self.spec(parts),
                          missing=missing, timeout=None if recursive else 50)
        if result is None:
            return None
        return json.loads(result)

    def entries(self, parts, *, missing=False, include_internal=False, hashes=False):
        items = self.raw_list(parts, missing=missing, hashes=hashes)
        if items is None:
            return None
        result = {}
        for item in items:
            key = item["Name"]
            if not include_internal and internal_name(key):
                continue
            if key in result:
                result[key] = {"Name": key, "ambiguous": True}
            else:
                result[key] = item
        return result

    def item(self, parts, *, hashes=False):
        items = self.entries(parts[:-1], missing=True, include_internal=True, hashes=hashes)
        item = items.get(parts[-1]) if items is not None else None
        if item and item.get("ambiguous"):
            raise Conflict(f"„{parts[-1]}“ ist in der Cloud mehrfach vorhanden.")
        return item

    def require_directory(self, parts):
        # Resolve one segment at a time so an ambiguous parent is never traversed.
        for index in range(len(parts)):
            current = self.item(parts[:index + 1])
            if not current or not current["IsDir"] or unsupported(current):
                raise Conflict(f"Der Cloud-Ordner „{parts[index]}“ ist nicht verfügbar.")

    def require_new(self, parts):
        items = self.entries(parts[:-1], missing=True, include_internal=True) or {}
        if any(existing.casefold() == parts[-1].casefold() for existing in items):
            raise Conflict(f"„{parts[-1]}“ existiert bereits im Ziel.")

    def mkdir(self, parts, *, new=False):
        self.writable()
        if new:
            self.require_new(parts)
        self.run("mkdir", "--", self.spec(parts))

    def cat(self, parts):
        return self.stream("cat", "--", self.spec(parts))

    def put(self, parts, size):
        self.writable()
        return self.stream("rcat", "--size", str(size), "--", self.spec(parts), upload=True)

    def move(self, source, target, *, replace=False):
        self.writable()
        if not replace:
            self.require_new(target)
        options = ("--ignore-times",) if replace else ("--immutable",)
        self.run("moveto", *options, "--",
                 self.spec(source), self.spec(target), timeout=None)

    def remove(self, parts, folder):
        self.writable()
        self.run("rmdir" if folder else "deletefile", "--", self.spec(parts))

    def discard(self, parts):
        """Clean up a private staging tree. A missing tree is already clean."""
        self.writable()
        self.run("purge", "--", self.spec(parts), missing=True, timeout=None)

    def set_time(self, parts, millis):
        utc = datetime.fromtimestamp(millis / 1000, timezone.utc).replace(tzinfo=None)
        self.run("touch", "--no-create", "--timestamp", utc.isoformat(), "--", self.spec(parts))


def timestamp(item):
    try:
        value = datetime.fromisoformat(item.get("ModTime", "").replace("Z", "+00:00"))
        return int(value.timestamp() * 1000)
    except (ValueError, OverflowError):
        return 0


def unsupported(item):
    return (not item.get("IsDir") and item.get("Size", -1) < 0
            or item.get("OrigID") and item.get("OrigID") != item.get("ID"))


def fetch_json(url, *, data=None, token=None):
    form = urlencode(data).encode() if data is not None else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        with urlopen(Request(url, data=form, headers=headers), timeout=12) as result:
            return json.loads(result.read(256 * 1024))
    except (URLError, OSError, ValueError):
        raise Conflict("Die Anmeldung beim Cloud-Anbieter konnte nicht abgeschlossen werden.") from None


def connection_fields(fields, old=None):
    provider = old["provider"] if old else fields.get("provider")
    if not isinstance(provider, str) or provider not in LABELS:
        raise ValueError("Bitte einen Cloud-Anbieter auswählen.")
    read_only = fields.get("readOnly")
    if type(read_only) is not bool:
        raise ValueError("Ungültige Schreibschutz-Einstellung.")
    return {"id": old["id"] if old else "cloud-" + secrets.token_hex(12),
            "label": text(fields.get("label"), "Der Anzeigename", 80).strip() or LABELS[provider],
            "provider": provider, "root": "/".join(path_parts(fields.get("root", ""))),
            "readOnly": read_only}


def nextcloud_identity(url, user, password):
    credentials = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    query = b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><oc:id/></d:prop></d:propfind>'
    request = Request(url, method="PROPFIND", data=query,
                      headers={"Authorization": "Basic " + credentials, "Depth": "0",
                               "Content-Type": "application/xml"})
    try:
        with urlopen(request, timeout=12) as result:
            response = result.read(131073)
        if len(response) > 131072 or b"<!DOCTYPE" in response.upper():
            raise ValueError
        identity = ElementTree.fromstring(response).findtext(".//{http://owncloud.org/ns}id")
        if not identity:
            raise ValueError
        return identity
    except (OSError, ValueError, ElementTree.ParseError):
        raise Conflict("Die Nextcloud-WebDAV-Adresse oder die Anmeldung konnte nicht geprüft werden.") from None


def install_connection(connection, settings, account):
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = connection["id"]
    final = config_path(identity)
    staged = DIRECTORY / (identity + "-" + secrets.token_hex(8) + ".pending")
    try:
        write_config(staged, settings)
        existing = registry()
        old = existing.get(identity)
        if old and old["account"] != account:
            raise Conflict("Bitte melde das bisherige Cloud-Konto erneut an oder lege eine neue Verbindung an.")
        if any(other["provider"] == connection["provider"] and other["account"] == account
               and other["id"] != identity for other in existing.values()):
            raise Conflict("Für dieses Cloud-Konto ist bereits eine Verbindung eingerichtet.")
        root = connection["root"]
        remote = Remote(identity, connection={**connection, "root": ""}, config=staged)
        remote.require_directory(path_parts(root))
        remote.raw_list(path_parts(root))
        with config_lock(final):
            previous = final.read_bytes() if final.exists() else None
            try:
                atomic_write(final, staged.read_text())
                existing[identity] = {**connection, "account": account}
                save(DIRECTORY / "connections.json", existing)
            except OSError:
                if previous is None:
                    final.unlink(missing_ok=True)
                else:
                    atomic_write(final, previous.decode())
                raise
    finally:
        staged.unlink(missing_ok=True)
        staged.with_suffix(".lock").unlink(missing_ok=True)
    return status()


def oauth_provider(connection):
    provider = connection["provider"]
    authorization, token, scope = PROVIDERS[provider]
    authority = connection.get("microsoftAuthority", "common")
    return authorization.format(authority=authority), token.format(authority=authority), scope


def begin_oauth(fields, connection, session, origin):
    provider = connection["provider"]
    origin = https_url(origin, origin=True)
    if https_url(fields.get("origin"), origin=True) != origin:
        raise ValueError("Öffne PelicanNAS unter der eingetragenen HTTPS-Adresse und melde dich dort an.")
    old = config_path(connection["id"])
    previous = read_config(old) if old.exists() else {}
    secret = fields.get("clientSecret") or previous.get("client_secret")
    client_id = fields.get("clientId") or previous.get("client_id")
    client_id = text(client_id, "Die Client-ID", 1024).strip()
    secret = text(secret, "Das Client-Secret", 1024)
    if provider == "onedrive":
        authority = text(fields.get("microsoftAuthority", connection.get("microsoftAuthority", "common")),
                         "Die Microsoft-Anmeldeart", 36).strip().lower()
        client_id = client_id.lower()
        if not MICROSOFT_GUID.fullmatch(client_id):
            raise ValueError("Übernimm aus der Entra-App-Übersicht die Anwendungs-ID (Client-ID).")
        if authority not in ("common", "consumers") and not MICROSOFT_GUID.fullmatch(authority):
            raise ValueError("Übernimm aus der Entra-App-Übersicht die Verzeichnis-ID (Mandant).")
        if authority == client_id:
            raise ValueError("Die Verzeichnis-ID (Mandant) und die Anwendungs-ID (Client-ID) stehen separat in der Entra-App-Übersicht.")
        connection = {**connection, "microsoftAuthority": authority}
    authorization, _, scope = oauth_provider(connection)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    redirect = origin + CALLBACK
    params = {"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
              "scope": scope, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    if provider == "drive":
        params.update(access_type="offline", prompt="consent")
    elif provider == "onedrive":
        params.update(prompt="select_account", response_mode="query")
    PENDING.mkdir(mode=0o700, parents=True, exist_ok=True)
    for entry in PENDING.glob("*.json"):
        if time.time() - entry.stat().st_mtime > 600:
            entry.unlink(missing_ok=True)
    save(PENDING / (state + ".json"),
         {"session": session, "connection": connection, "reconnect": bool(previous),
          "clientId": client_id, "clientSecret": secret,
          "verifier": verifier, "redirect": redirect, "expires": time.time() + 600})
    return {"authorization": authorization + "?" + urlencode(params)}


def finish_oauth(fields, session, origin):
    state = fields.get("state")
    if not isinstance(state, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", state):
        raise ValueError("Ungültige oder abgelaufene Anmeldung. Starte die Verbindung erneut.")
    path = PENDING / (state + ".json")
    pending = load(path, None)
    if (not pending or pending["expires"] < time.time() or not hmac.compare_digest(session, pending["session"])
            or origin + CALLBACK != pending["redirect"]):
        raise Conflict("Die Anmeldung ist abgelaufen oder gehört zu einer anderen Sitzung.")
    path.unlink()
    if fields.get("denied") is True:
        if pending["connection"]["provider"] == "onedrive" and fields.get("errorCode") == "AADSTS700016":
            raise Conflict("Microsoft findet die App im ausgewählten Mandanten nicht. Prüfe in Entra die Anwendungs-ID (Client-ID) und die Verzeichnis-ID (Mandant) oder wähle Persönliches Microsoft-Konto.")
        raise Conflict("Der Cloud-Zugriff wurde beim Anbieter abgelehnt.")
    code = text(fields.get("code"), "Der Anmeldecode", 4096)
    connection = pending["connection"]
    authorization, endpoint, scope = oauth_provider(connection)
    authority = connection.get("microsoftAuthority", "common")
    if pending["reconnect"]:
        from transfer_jobs import busy

        old = registered(connection["id"])
        if busy(old["id"], queued=True):
            raise Conflict("Für diesen Speicher steht noch ein Transfer an. Starte die Anmeldung danach erneut.")
        connection = {key: old[key] for key in ("id", "label", "provider", "root", "readOnly")}
    provider = connection["provider"]
    exchange = {"client_id": pending["clientId"], "client_secret": pending["clientSecret"],
                "code": code, "code_verifier": pending["verifier"],
                "redirect_uri": pending["redirect"], "grant_type": "authorization_code"}
    if provider == "onedrive":
        exchange["scope"] = scope
    tokens = fetch_json(endpoint, data=exchange)
    access = tokens.get("access_token")
    if not access or not tokens.get("refresh_token") or type(tokens.get("expires_in")) is not int:
        raise Conflict("Der Cloud-Anbieter hat keine Anmeldung für Hintergrundläufe freigegeben.")
    expiry = datetime.fromtimestamp(time.time() + tokens["expires_in"], timezone.utc).isoformat()
    value = {key: tokens[key] for key in ("access_token", "refresh_token")}
    value.update(expiry=expiry, token_type=tokens.get("token_type", "Bearer"))
    settings = {"type": provider, "token": json.dumps(value, separators=(",", ":")),
                "client_id": pending["clientId"], "client_secret": pending["clientSecret"]}
    if provider == "onedrive":
        account = fetch_json("https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType", token=access)
        drive_type = account.get("driveType")
        identity = account.get("id")
        if drive_type not in ("personal", "business") or not identity:
            raise Conflict("Dieses OneDrive-Laufwerk konnte nicht ausgewählt werden.")
        settings.update(drive_id=identity, drive_type=drive_type, auth_url=authorization,
                        token_url=endpoint, access_scopes=scope)
        connection["microsoftAuthority"] = authority
    else:
        account = fetch_json("https://www.googleapis.com/drive/v3/about?fields=user(permissionId)", token=access)
        identity = account.get("user", {}).get("permissionId")
        settings.update(skip_shortcuts="true")
        if not identity:
            raise Conflict("Das Google-Drive-Konto konnte nicht identifiziert werden.")
    return install_connection(connection, settings, identity)


def icloud_config_step(pending, answer=None):
    settings = pending["settings"]
    with tempfile.TemporaryDirectory(dir=ICLOUD_PENDING) as directory:
        path = Path(directory) / "login.conf"
        write_config(path, settings)
        options = ("--non-interactive",)
        environment = rclone_environment()
        if answer is not None:
            options = ("--continue", "--state", pending["state"])
            # Rclone reads the flag from the environment, keeping the code out of argv.
            environment["RCLONE_RESULT"] = answer
        try:
            result = subprocess.run(
                arguments(path, "config", "update", "pelican", *options, provider="iclouddrive"),
                stdin=subprocess.DEVNULL, capture_output=True, timeout=40, env=environment,
            )
        except subprocess.TimeoutExpired:
            raise Conflict("Apple hat nicht rechtzeitig geantwortet. Versuche es erneut.") from None
        if result.returncode:
            if answer is None:
                raise Conflict("Die Apple-Anmeldung ist fehlgeschlagen. Prüfe Apple-Account und Passwort.")
            raise Conflict("Apple konnte die Bestätigung nicht abschließen. Prüfe den Code oder starte die Anmeldung neu.")
        try:
            response = json.loads(result.stdout)
            updated = read_config(path)
        except (ValueError, KeyError, configparser.Error):
            raise Conflict("Rclone hat eine ungültige iCloud-Antwort geliefert.") from None

    state = response.get("State")
    option = response.get("Option") or {}
    question = option.get("Name")
    phones = []
    if not state and not response.get("Error") and updated.get("trust_token"):
        challenge = "verify"
        updated.pop("_auth_session", None)
    elif state == "2fa_do" and question == "config_2fa":
        challenge = "device"
    elif state == "2fa_sms_select" and question == "config_2fa_phone":
        challenge = "phone"
        phones = [{"value": choice["Value"], "label": choice["Help"]}
                  for choice in option.get("Examples", ())
                  if re.fullmatch(r"[0-9]+_(?:sms|voice)", choice.get("Value", ""))]
        if not phones:
            raise Conflict("Apple bietet keine unterstützte Telefonnummer zur Bestätigung an.")
    elif (isinstance(state, str) and re.fullmatch(r"2fa_sms_[0-9]+_(?:sms|voice)", state)
          and question == "config_2fa_sms"):
        challenge = "sms"
    else:
        raise Conflict("Rclone konnte die Apple-Anmeldung nicht abschließen.")
    pending.update(settings=updated, state=state, challenge=challenge, phones=phones)


def begin_icloud(fields, connection, session, origin):
    if not os.access(ICLOUD_RCLONE, os.X_OK):
        raise Conflict("Das experimentelle Rclone für iCloud Drive fehlt auf dem NAS.")
    apple_id = text(fields.get("appleId"), "Der Apple-Account", 256).strip()
    if not apple_id:
        raise ValueError("Gib deinen Apple-Account ein.")
    account = hashlib.sha256(apple_id.casefold().encode()).hexdigest()
    old = registry().get(connection["id"])
    if old and old["account"] != account:
        raise Conflict("Melde den bisherigen Apple-Account erneut an oder lege eine neue Verbindung an.")
    password = text(fields.get("applePassword"), "Das Apple-Passwort", 1024)
    result = subprocess.run(
        [ICLOUD_RCLONE, "obscure", "-"], input=password.encode(), capture_output=True,
        timeout=5, env=rclone_environment(),
    )
    if result.returncode or not result.stdout.strip():
        raise Conflict("Rclone konnte das Apple-Passwort nicht verarbeiten.")
    ICLOUD_PENDING.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    for entry in ICLOUD_PENDING.glob("*.json"):
        if now - entry.stat().st_mtime > ICLOUD_LOGIN_SECONDS:
            entry.unlink(missing_ok=True)
    state = secrets.token_urlsafe(32)
    pending = {"session": session, "origin": origin, "expires": now + ICLOUD_LOGIN_SECONDS,
               "connection": connection, "account": account, "reconnect": bool(old),
               "settings": {"type": "iclouddrive", "service": "drive", "apple_id": apple_id,
                            "password": result.stdout.decode().strip()}}
    icloud_config_step(pending)
    save(ICLOUD_PENDING / (state + ".json"), pending)
    return icloud_challenge(state, pending)


def icloud_challenge(state, pending):
    return {"icloud": {"id": state, "step": pending["challenge"], "phones": pending["phones"]}}


def continue_icloud(fields, session, origin):
    state = fields.get("login")
    if not isinstance(state, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", state):
        raise ValueError("Ungültige iCloud-Anmeldung.")
    path = ICLOUD_PENDING / (state + ".json")
    pending = load(path, None)
    if pending and pending["expires"] < time.time():
        path.unlink(missing_ok=True)
        pending = None
    if not pending or not hmac.compare_digest(session, pending["session"]) or origin != pending["origin"]:
        if fields["action"] == "icloud-cancel":
            return {"ok": True}
        raise Conflict("Die iCloud-Anmeldung ist abgelaufen. Schließe den Dialog und starte sie erneut.")
    if fields["action"] == "icloud-cancel":
        path.unlink()
        return {"ok": True}

    challenge = pending["challenge"]
    if challenge == "verify":
        connection = pending["connection"]
        if pending["reconnect"]:
            from transfer_jobs import busy

            connection = registered(connection["id"])
            if busy(connection["id"], queued=True):
                raise Conflict("Für diesen Speicher steht noch ein Transfer an. Versuche es danach erneut.")
        result = install_connection(connection, pending["settings"], pending["account"])
        path.unlink()
        return result

    answer = text(fields.get("answer"), "Die Apple-Bestätigung", 32).strip()
    if challenge == "phone":
        if answer not in {phone["value"] for phone in pending["phones"]}:
            raise ValueError("Wähle eine der von Apple angebotenen Telefonnummern.")
    elif not (re.fullmatch(r"[0-9]{6}", answer) or (challenge == "device" and answer == "sms")):
        raise ValueError("Gib den sechsstelligen Bestätigungscode ein.")
    icloud_config_step(pending, answer)
    save(path, pending)
    return icloud_challenge(state, pending)


def change(fields, session, origin):
    action = fields.get("action")
    if action == "oauth-finish":
        return finish_oauth(fields, session, origin)
    if action in ("icloud-continue", "icloud-cancel"):
        return continue_icloud(fields, session, origin)
    identity = fields.get("id")
    old = registered(identity) if identity else None
    if action == "settings" and old:
        connection = connection_fields(fields, old)
        if connection["root"] != old["root"]:
            remote = Remote(identity, connection={**old, "root": ""})
            selected = path_parts(connection["root"])
            remote.require_directory(selected)
            remote.raw_list(selected)
        existing = registry()
        existing[identity] = {**old, **connection}
        save(DIRECTORY / "connections.json", existing)
        return status()
    if action == "test" and old:
        Remote(identity).raw_list(())
        return {"ok": True}
    if action == "remove" and old:
        if fields.get("confirmed") is not True:
            raise ValueError("Bitte das Entfernen der Cloud-Verbindung bestätigen.")
        existing = registry()
        del existing[identity]
        with config_lock(config_path(identity)):
            save(DIRECTORY / "connections.json", existing)
            config_path(identity).unlink(missing_ok=True)
        return status()
    if action != "connect":
        raise ValueError("Unbekannte Cloud-Aktion.")
    connection = (
        {key: old[key] for key in ("id", "label", "provider", "root", "readOnly", "microsoftAuthority")
         if key in old}
        if old else connection_fields(fields)
    )
    provider = connection["provider"]
    if provider in PROVIDERS:
        return begin_oauth(fields, connection, session, origin)
    if provider == "iclouddrive":
        return begin_icloud(fields, connection, session, origin)
    url = https_url(fields.get("url"))
    user = text(fields.get("username"), "Der Nextcloud-Benutzername", 256)
    password = text(fields.get("password"), "Das Nextcloud-App-Passwort", 1024)
    binary = DEBIAN_RCLONE
    if not os.access(binary, os.X_OK):
        raise Conflict("Rclone fehlt auf dem NAS.")
    obscured = subprocess.run([binary, "obscure", "-"], input=password.encode(), capture_output=True,
                              check=True, timeout=5, env=rclone_environment()).stdout.decode().strip()
    account = nextcloud_identity(url, user, password)
    return install_connection(connection, {"type": "webdav", "vendor": "nextcloud",
                                           "url": url, "user": user, "pass": obscured}, account)
