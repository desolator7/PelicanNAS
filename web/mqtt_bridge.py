#!/usr/bin/env python3
"""Publish inexpensive local metrics and accept signed Home Assistant requests."""

import json
import os
import signal
import socket
import ssl
from pathlib import Path
from threading import Event

import paho.mqtt.client as mqtt

from mqtt_config import apply_connection_settings, tls_mode
from nas_common import atomic_write

BASE = "pelicannas"
AVAILABILITY = f"{BASE}/availability"
COMMAND = f"{BASE}/power/request"
DEVICE = {"identifiers": [BASE], "name": "PelicanNAS", "manufacturer": "Western Digital",
          "model": "My Cloud Home Duo"}
METRICS = {
    "temperature": ("SoC-Temperatur", "°C", "temperature"),
    "fan": ("Lüfterdrehzahl", "rpm", None),
    "uptime": ("Laufzeit", "s", "duration"),
    "memory": ("RAM belegt", "%", None),
    "emmc_free": ("eMMC frei", "MiB", "data_size"),
}


def metrics():
    fs = os.statvfs("/")
    memory = {line.split(":")[0]: int(line.split()[1])
              for line in Path("/proc/meminfo").read_text().splitlines()
              if line.startswith(("MemTotal:", "MemAvailable:"))}
    values = {
        "uptime": int(float(Path("/proc/uptime").read_text().split()[0])),
        "memory": round(100 * (1 - memory["MemAvailable"] / memory["MemTotal"]), 1),
        "emmc_free": fs.f_bavail * fs.f_frsize // 2**20,
        "temperature": None,
        "fan": None,
    }
    channels = {"soc_thermal": ("temperature", "temp1_input", 1000),
                "rtd129x_fan": ("fan", "fan1_input", 1)}
    for directory in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            channel = channels.get((directory / "name").read_text().strip())
            if channel:
                key, filename, scale = channel
                values[key] = int((directory / filename).read_text()) / scale
        except (OSError, ValueError):
            continue
    return values


def discovery(client):
    client.publish(f"homeassistant/binary_sensor/{BASE}/online/config", json.dumps({
        "name": "Erreichbarkeit", "unique_id": f"{BASE}_online", "device": DEVICE,
        "device_class": "connectivity", "state_topic": AVAILABILITY,
        "payload_on": "online", "payload_off": "offline",
    }), qos=1, retain=True)
    for key, (name, unit, device_class) in METRICS.items():
        config = {
            "name": name, "unique_id": f"{BASE}_{key}", "device": DEVICE,
            "state_topic": f"{BASE}/metrics", "availability_topic": AVAILABILITY,
            "value_template": "{{ value_json." + key + " }}", "unit_of_measurement": unit,
            "state_class": "measurement", "expire_after": 150,
        }
        if device_class:
            config["device_class"] = device_class
        client.publish(f"homeassistant/sensor/{BASE}/{key}/config", json.dumps(config), qos=1, retain=True)


def report_connection(state, generation):
    path = Path(os.environ["RUNTIME_DIRECTORY"]) / "status.json"
    try:
        atomic_write(path, json.dumps({"generation": generation, "state": state}) + "\n")
    except OSError:
        print("MQTT-Verbindungsstatus konnte nicht gespeichert werden.", flush=True)


def forward_power_request(generation, payload):
    if len(payload) > 160 or b"\n" in payload:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(4)
            conn.connect("/run/pelican-mqtt-power.sock")
            conn.sendall(generation.encode("ascii") + b"\n" + payload + b"\n")
            conn.recv(32)
    except OSError:
        print("MQTT-Energiedienst konnte nicht erreicht werden.", flush=True)


def main():
    config = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "mqtt.json").read_text())
    generation = config.get("_generation")
    power_enabled = (tls_mode(config) == "verify" and config.get("power_enabled") is True
                     and isinstance(generation, str) and len(generation) == 32)
    stop = Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())

    state = "connecting"

    def report(new_state):
        nonlocal state
        state = new_state
        report_connection(state, generation)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=BASE, protocol=mqtt.MQTTv5)
    try:
        apply_connection_settings(client, config)
    except (OSError, ssl.SSLError, ValueError):
        report("tls_error")
        return
    client.will_set(AVAILABILITY, "offline", qos=1, retain=True)

    def publish_metrics():
        client.publish(f"{BASE}/metrics", json.dumps(metrics()), qos=0)

    def connected(conn, userdata, flags, reason, properties):
        if reason.is_failure:
            report("auth_error")
            print("MQTT-Broker hat die Anmeldung abgelehnt.", flush=True)
            return
        if power_enabled:
            conn.subscribe(COMMAND, options=mqtt.SubscribeOptions(retainAsPublished=True, retainHandling=2))
        discovery(conn)
        conn.publish(AVAILABILITY, "online", qos=1, retain=True)
        publish_metrics()
        report("connected")

    def connect_failed(conn, userdata):
        if state != "auth_error":
            report("offline")

    def disconnected(conn, userdata, flags, reason, properties):
        if state == "connected":
            report("offline")

    def received(conn, userdata, message):
        if power_enabled and message.topic == COMMAND and not message.retain:
            forward_power_request(generation, message.payload)

    client.on_connect = connected
    client.on_connect_fail = connect_failed
    client.on_disconnect = disconnected
    client.on_message = received
    report("connecting")
    client.connect_async(config["host"], config.get("port", 1883), keepalive=45)
    client.loop_start()
    try:
        while not stop.wait(60):
            if client.is_connected():
                publish_metrics()
    finally:
        if client.is_connected():
            client.publish(AVAILABILITY, "offline", qos=1, retain=True).wait_for_publish(2)
        client.disconnect()
        client.loop_stop()
        report("offline")


if __name__ == "__main__":
    main()
