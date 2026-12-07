#!/usr/bin/env python3
"""Verify one MQTT login with its own client ID and no subscriptions."""

import json
import secrets
import ssl
import sys
import time

import paho.mqtt.client as mqtt

from mqtt_config import apply_connection_settings


def probe(config):
    reply = None
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id=f"pelican-check-{secrets.token_hex(4)}", protocol=mqtt.MQTTv5)

    def connected(conn, userdata, flags, reason, properties):
        nonlocal reply
        reply = "auth_error" if reason.is_failure else "connected"

    client.on_connect = connected
    try:
        apply_connection_settings(client, config)
        client.connect(config["host"], config["port"], keepalive=10)
        deadline = time.monotonic() + 6
        while reply is None and time.monotonic() < deadline:
            if client.loop(timeout=0.25) != mqtt.MQTT_ERR_SUCCESS:
                break
    except ssl.SSLError:
        return "tls_error"
    except (OSError, ValueError):
        return "offline"
    finally:
        client.disconnect()
    return reply or "offline"


if __name__ == "__main__":
    try:
        result = probe(json.loads(sys.stdin.buffer.readline(131073)))
    except (KeyError, TypeError, ValueError):
        result = "offline"
    print(result)
