"""MQTT connection settings shared by the bridge and the connection check."""

import json
import os
import ssl
from pathlib import Path

TLS_MODES = {"verify", "insecure", "plain"}
STATES = {"connecting", "connected", "offline", "tls_error", "auth_error"}
SECRET = Path("/etc/pelicannas/mqtt-command-secret")
LOCK = Path("/var/lib/pelican-mqtt-power/settings.lock")
STATUS = Path("/run/pelican-mqtt/status.json")


def connection_state(path, generation):
    if not generation:
        return "offline"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            status = json.loads(source.read(513))
    except (OSError, ValueError):
        return "offline"
    if isinstance(status, dict) and status.get("generation") == generation:
        state = status.get("state")
        if isinstance(state, str) and state in STATES:
            return state
    return "offline"


def tls_mode(config):
    if "tls_mode" in config:
        mode = config["tls_mode"]
        if not isinstance(mode, str) or mode not in TLS_MODES:
            raise ValueError("Ungültiger MQTT-Verschlüsselungsmodus.")
        return mode
    return "verify" if config.get("tls") else "plain"


def apply_connection_settings(client, config):
    mode = tls_mode(config)
    if mode == "verify":
        context = ssl.create_default_context(cadata=config.get("ca_pem") or None)
        client.tls_set_context(context)
    elif mode == "insecure":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        client.tls_set_context(context)
        client.tls_insecure_set(True)
    client.username_pw_set(config["username"], config["password"])
