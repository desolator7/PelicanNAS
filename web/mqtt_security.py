#!/usr/bin/env python3
"""Root-side setup, connection checks, and transactional MQTT settings."""

import argparse
import fcntl
import getpass
import ipaddress
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from mqtt_config import LOCK, SECRET, STATUS, TLS_MODES, connection_state, tls_mode
from nas_common import Conflict, atomic_write

CONFIG = Path("/etc/pelicannas/mqtt.json")
PENDING = Path("/etc/pelicannas/mqtt.json.pending")
LEGACY_REPLAY = Path("/var/lib/pelican-mqtt/last-command")
REPLAY = Path("/var/lib/pelican-mqtt-power/last-command")
SERVICE = "pelican-mqtt.service"
PROBE = Path(__file__).with_name("mqtt_probe.py")
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII | re.I)
CA_BLOCK = re.compile(r"\s*[A-Za-z0-9+/=\s]+", re.ASCII)
CA_BEGIN = "-----BEGIN CERTIFICATE-----"
CA_END = "-----END CERTIFICATE-----"
LABELS = {"verify": "TLS geprüft", "insecure": "TLS ohne Zertifikatsprüfung", "plain": "Unverschlüsselt"}
CHECK_ERRORS = {
    "tls_error": "TLS-Verbindung abgelehnt. Prüfe Zertifikat, Brokername und CA.",
    "auth_error": "Der Broker hat die MQTT-Anmeldung abgelehnt.",
    "offline": "Der MQTT-Broker war innerhalb der Prüffrist nicht erreichbar.",
}


def audit(event, detail):
    try:
        from security_audit import record
        record(event, detail)
    except (ImportError, OSError):
        print("MQTT-Sicherheitsereignis konnte nicht protokolliert werden.", file=sys.stderr)


@contextmanager
def locked():
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Conflict("Eine MQTT-Einstellung wird gerade geprüft oder gespeichert.") from None
        yield


def load_config():
    try:
        config = json.loads(CONFIG.read_text())
    except FileNotFoundError:
        return None
    if not isinstance(config, dict):
        raise ValueError("Die gespeicherte MQTT-Konfiguration ist ungültig.")
    return config


def write_json(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def remove_durably(path):
    path.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def service(*args, check=True):
    return subprocess.run(
        ["/usr/bin/systemctl", *args, SERVICE], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, check=check, timeout=16,
    ).returncode == 0


def snapshot(config):
    return {"config": config, "active": service("is-active", "--quiet", check=False),
            "enabled": service("is-enabled", "--quiet", check=False)}


def restore_config(previous):
    config = previous["config"]
    if config is None:
        remove_durably(CONFIG)
    else:
        write_json(CONFIG, config)


def restore(previous, *, restart):
    restore_config(previous)
    if service("is-enabled", "--quiet", check=False) != previous["enabled"]:
        service("enable" if previous["enabled"] else "disable")
    if restart:
        if previous["active"]:
            service("restart")
        else:
            service("stop")


def rollback_pending(*, restart):
    if not PENDING.exists():
        return
    previous = json.loads(PENDING.read_text())
    restore(previous, restart=restart)
    remove_durably(PENDING)
    audit("mqtt_rollback", "Vorherige MQTT-Konfiguration wiederhergestellt")


def recover_if_idle(*, restart):
    if not PENDING.exists():
        return
    try:
        with locked():
            rollback_pending(restart=restart)
    except Conflict:
        # A request is currently running its own transaction.
        pass


def view(config):
    secret_set = SECRET.is_file()
    if config is None:
        return {"configured": False, "host": "", "port": 8883, "username": "", "tlsMode": "verify",
                "passwordSet": False, "caSet": False, "powerSecretSet": secret_set,
                "powerEnabled": False, "connected": False, "state": "unconfigured", "revision": ""}
    mode = tls_mode(config)
    state = connection_state(STATUS, config.get("_generation"))
    return {"configured": True, "host": config["host"], "port": config.get("port", 1883),
            "username": config["username"], "tlsMode": mode, "passwordSet": bool(config.get("password")),
            "caSet": bool(config.get("ca_pem") or config.get("ca_file")),
            "powerSecretSet": secret_set, "powerEnabled": mode == "verify" and secret_set
            and config.get("power_enabled") is True,
            "connected": state == "connected", "state": state,
            "revision": config.get("_generation", "")}


def status():
    recover_if_idle(restart=True)
    return view(load_config())


def broker_host(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 253 or not value.isascii():
        raise ValueError("Bitte einen DNS-Namen oder eine IP-Adresse des MQTT-Brokers eingeben.")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        if not all(HOST_LABEL.fullmatch(label) for label in value.removesuffix(".").split(".")):
            raise ValueError("Bitte einen DNS-Namen oder eine IP-Adresse des MQTT-Brokers eingeben.") from None
        return value.lower()


def validate_ca(value, *, limit=8192):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("Das CA-Zertifikat ist zu groß oder ungültig.")
    value = value.strip()
    if value:
        prefix, *blocks = value.split(CA_BEGIN)
        if prefix or not 1 <= len(blocks) <= 32 or any(
            not block.rstrip().endswith(CA_END)
            or not CA_BLOCK.fullmatch(block.rstrip().removesuffix(CA_END))
            for block in blocks
        ):
            raise ValueError("Die MQTT-CA muss als PEM-Zertifikat vorliegen.")
        try:
            ssl.create_default_context().load_verify_locations(cadata=value)
        except (ssl.SSLError, ValueError):
            raise ValueError("Die MQTT-CA enthält kein gültiges PEM-Zertifikat.") from None
    return value


def candidate(fields, old):
    if not isinstance(fields, dict):
        raise ValueError("Ungültige MQTT-Einstellungen.")
    host = broker_host(fields.get("host"))
    port = fields.get("port")
    username = fields.get("username")
    mode = fields.get("tlsMode")
    power = fields.get("powerEnabled", False)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Der MQTT-Port muss zwischen 1 und 65535 liegen.")
    if not isinstance(username, str) or not 1 <= len(username.encode()) <= 256 or any(
        ord(char) < 32 or ord(char) == 127 for char in username
    ):
        raise ValueError("Bitte einen gültigen MQTT-Benutzernamen eingeben.")
    if not isinstance(mode, str) or mode not in TLS_MODES or type(power) is not bool:
        raise ValueError("Ungültige MQTT-Sicherheitsoption.")
    old_mode = tls_mode(old) if old else None
    old_ca = old.get("ca_pem", "") if old else ""
    if mode == "verify":
        ca = validate_ca(fields["caPem"]) if "caPem" in fields else old_ca
    else:
        if fields.get("caPem"):
            raise ValueError("Eine eigene CA ist nur mit Zertifikatsprüfung verfügbar.")
        ca = ""
    same_connection = old is not None and (host, port, username, mode, ca) == (
        broker_host(old["host"]), old.get("port", 1883), old["username"], old_mode, old_ca
    )
    if mode == "plain" and not same_connection and fields.get("confirmInsecure") is not True:
        raise ValueError("Bitte bestätige die unverschlüsselte MQTT-Verbindung.")
    if mode == "insecure" and not same_connection and fields.get("confirmInsecure") is not True:
        raise ValueError("Bitte bestätige TLS ohne Zertifikatsprüfung.")
    if power and (mode != "verify" or not SECRET.is_file()):
        raise ValueError("MQTT-Energieaktionen brauchen TLS mit Zertifikatsprüfung und ein Signaturgeheimnis.")
    password = fields.get("password", "")
    if not isinstance(password, str) or len(password.encode()) > 1024:
        raise ValueError("Ungültiges MQTT-Passwort.")
    if not password:
        if not same_connection:
            raise ValueError("Bitte gib das MQTT-Passwort für diese Verbindung erneut ein.")
        password = old["password"]
    updated = dict(old or {})
    updated.update(host=host, port=port, username=username, password=password, tls_mode=mode,
                   ca_pem=ca, power_enabled=power, _generation=secrets.token_hex(16))
    return updated


def check_connection(config):
    connection = {key: config[key] for key in ("host", "port", "username", "password", "tls_mode", "ca_pem")}
    try:
        result = subprocess.run(
            ["/usr/bin/setpriv", "--reuid=pelican-mqtt", "--regid=pelican-mqtt", "--clear-groups",
             "--no-new-privs", "--", "/usr/bin/python3", str(PROBE)],
            input=json.dumps(connection), capture_output=True, check=True, text=True, timeout=11,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        result = "offline"
    if result != "connected":
        raise ValueError(CHECK_ERRORS.get(result, CHECK_ERRORS["offline"]))


def wait_for_connection(config):
    until = time.monotonic() + 16
    while time.monotonic() < until:
        state = connection_state(STATUS, config["_generation"])
        if state == "connected":
            return True
        if state in {"tls_error", "auth_error"}:
            break
        time.sleep(0.25)
    return False


def change(fields):
    action = fields.get("action") if isinstance(fields, dict) else None
    if action not in ("test", "apply"):
        raise ValueError("Ungültige MQTT-Aktion.")
    with locked():
        rollback_pending(restart=True)
        old = load_config()
        revision = (old or {}).get("_generation", "")
        if "revision" in fields and fields["revision"] != revision:
            raise Conflict("Die MQTT-Einstellungen wurden zwischenzeitlich geändert. Lade sie erneut.")
        updated = candidate(fields, old)
        check_connection(updated)
        if action == "test":
            return {**view(old), "tested": True}
        previous = snapshot(old)
        write_json(PENDING, previous)
        try:
            write_json(CONFIG, updated)
            service("restart")
            if not wait_for_connection(updated):
                raise Conflict("Der MQTT-Dienst konnte die geprüfte Anmeldung nicht übernehmen.")
            if old is None:
                service("enable")
            remove_durably(PENDING)
        except (Conflict, OSError, subprocess.SubprocessError):
            try:
                rollback_pending(restart=True)
            except (OSError, subprocess.SubprocessError):
                raise Conflict("MQTT-Übernahme fehlgeschlagen. Die automatische Wiederherstellung ist noch offen.") from None
            raise Conflict("MQTT-Übernahme fehlgeschlagen. Die vorherige Konfiguration wurde wiederhergestellt.") from None
        audit("mqtt_settings", LABELS[updated["tls_mode"]] + (
            " · Energieaktionen erlaubt" if updated["power_enabled"] else " · Energieaktionen gesperrt"
        ))
        return {**view(updated), "applied": True}


def read_legacy_replay():
    try:
        fd = os.open(LEGACY_REPLAY, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 0
    with os.fdopen(fd, "rb") as source:
        value = source.read(40).strip()
    if not value.isdigit() or len(value) > 16:
        raise ValueError("Der bisherige MQTT-Wiederholungsschutz ist ungültig.")
    return int(value)


def migrate():
    with locked():
        rollback_pending(restart=False)
        config = load_config()
        if config is None:
            return
        if not config.get("_generation") or "command_secret" in config:
            mode = tls_mode(config)
            secret = config.pop("command_secret", "")
            if not isinstance(secret, str):
                raise ValueError("Das bestehende MQTT-Signaturgeheimnis ist ungültig.")
            if secret:
                if SECRET.exists() and SECRET.read_text() != secret:
                    raise ValueError("Die vorhandenen MQTT-Signaturgeheimnisse stimmen nicht überein.")
                if not SECRET.exists():
                    atomic_write(SECRET, secret)
            legacy_ca = config.pop("ca_file", None)
            if legacy_ca and mode == "verify":
                with Path(legacy_ca).open() as source:
                    config["ca_pem"] = validate_ca(source.read(65537), limit=65536)
            config.pop("tls", None)
            config["tls_mode"] = mode
            config.setdefault("port", 1883)
            config["power_enabled"] = mode == "verify" and SECRET.is_file() and bool(
                config.get("power_enabled", True)
            )
            config.setdefault("_generation", secrets.token_hex(16))
            write_json(CONFIG, config)
        replay = read_legacy_replay()
        if replay and (not REPLAY.exists() or replay > int(REPLAY.read_text())):
            atomic_write(REPLAY, str(replay) + "\n")


def set_command_secret():
    with locked():
        secret = getpass.getpass("Gemeinsames MQTT-Signaturgeheimnis: ")
        if not 16 <= len(secret.encode()) <= 512 or any(char in secret for char in "\x00\r\n"):
            raise ValueError("Das Signaturgeheimnis braucht 16–512 Bytes ohne Zeilenumbruch.")
        if secret != getpass.getpass("Signaturgeheimnis wiederholen: "):
            raise ValueError("Die Signaturgeheimnisse stimmen nicht überein.")
        atomic_write(SECRET, secret)
        audit("mqtt_settings", "MQTT-Signaturgeheimnis lokal geändert")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("migrate", "recover", "set-command-secret"))
    args = parser.parse_args()
    try:
        if args.action == "migrate":
            migrate()
        elif args.action == "recover":
            recover_if_idle(restart=False)
        else:
            set_command_secret()
    except (Conflict, OSError, ValueError, subprocess.SubprocessError):
        sys.exit("MQTT-Konfiguration konnte nicht vollständig verarbeitet werden.")


if __name__ == "__main__":
    main()
