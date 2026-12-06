#!/usr/bin/env python3
"""Publish inexpensive local metrics and accept signed Home Assistant requests."""

import hashlib
import hmac
import json
import os
import signal
import time
from pathlib import Path
from threading import Event

import paho.mqtt.client as mqtt

from server import control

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


def signed_request(payload, secret, previous, now):
    if len(payload) > 160:
        return None
    try:
        action, stamp, signature = payload.decode("ascii").split(" ")
        timestamp = int(stamp)
    except ValueError:
        return None
    if (action not in ("poweroff", "reboot") or str(timestamp) != stamp
            or timestamp <= previous or not now - 15000 <= timestamp <= now + 3000):
        return None
    expected = hashlib.sha256(f"{action} {stamp} {secret}".encode()).hexdigest()
    return (action, timestamp) if hmac.compare_digest(signature, expected) else None


def main():
    config = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "mqtt.json").read_text())
    replay_file = Path(os.environ["STATE_DIRECTORY"]) / "last-command"
    previous = int(replay_file.read_text()) if replay_file.exists() else 0
    stop = Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=BASE, protocol=mqtt.MQTTv5)
    client.username_pw_set(config["username"], config["password"])
    if config.get("tls"):
        client.tls_set(ca_certs=config.get("ca_file"))
    client.will_set(AVAILABILITY, "offline", qos=1, retain=True)

    def publish_metrics():
        client.publish(f"{BASE}/metrics", json.dumps(metrics()), qos=0)

    def connected(conn, userdata, flags, reason, properties):
        if reason.is_failure:
            print(f"MQTT-Anmeldung fehlgeschlagen: {reason}", flush=True)
            return
        conn.subscribe(COMMAND, options=mqtt.SubscribeOptions(retainAsPublished=True, retainHandling=2))
        discovery(conn)
        conn.publish(AVAILABILITY, "online", qos=1, retain=True)
        publish_metrics()

    def received(conn, userdata, message):
        nonlocal previous
        if message.topic != COMMAND or message.retain:
            return
        request = signed_request(message.payload, config["command_secret"], previous, time.time_ns() // 10**6)
        if request is None:
            return
        action, timestamp = request
        try:
            pending = replay_file.with_suffix(".tmp")
            with pending.open("w") as stream:
                stream.write(str(timestamp))
                stream.flush()
                os.fsync(stream.fileno())
            pending.replace(replay_file)
            directory = os.open(replay_file.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            previous = timestamp
            result = control("system_power", action=action, source="mqtt")
            print(result.get("error", f"MQTT-Energieaktion geplant: {action}"), flush=True)
        except (OSError, ValueError) as error:
            print(f"MQTT-Energieaktion fehlgeschlagen: {error}", flush=True)

    client.on_connect = connected
    client.on_message = received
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


if __name__ == "__main__":
    main()
