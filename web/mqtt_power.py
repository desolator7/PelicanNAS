#!/usr/bin/env python3
"""Accept only signed energy requests from the dedicated MQTT service user."""

import fcntl
import hashlib
import hmac
import json
import os
import pwd
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

from mqtt_config import LOCK, SECRET, STATUS, connection_state, tls_mode
from nas_common import atomic_write

CONFIG = Path("/etc/pelicannas/mqtt.json")
STATE = Path("/var/lib/pelican-mqtt-power")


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


def schedule(action):
    subprocess.run(
        ["/usr/bin/systemd-run", "--quiet", "--unit=pelican-system-power", "--on-active=5s",
         "--timer-property=AccuracySec=1s", "/usr/bin/systemctl", "--no-block", action],
        capture_output=True, check=True, timeout=5,
    )


def accept(generation, payload):
    replay = STATE / "last-command"
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        config = json.loads(CONFIG.read_text())
        if (generation != config.get("_generation") or tls_mode(config) != "verify"
                or config.get("power_enabled") is not True
                or connection_state(STATUS, generation) != "connected"):
            return False
        secret = SECRET.read_text()
        if not secret:
            return False
        previous = int(replay.read_text()) if replay.exists() else 0
        request = signed_request(payload, secret, previous, time.time_ns() // 10**6)
        if request is None:
            return False
        action, stamp = request
        atomic_write(replay, str(stamp) + "\n")
        schedule(action)
        print(f"Energieaktion über Home Assistant geplant: {action}", file=sys.stderr, flush=True)
        return True


def main():
    try:
        with socket.socket(fileno=os.dup(sys.stdin.fileno())) as conn:
            peer = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _, uid, _ = struct.unpack("3i", peer)
            if uid != pwd.getpwnam("pelican-mqtt").pw_uid:
                return
            conn.settimeout(4)
            with conn.makefile("rb") as source:
                generation = source.readline(34)
                payload = source.readline(162)
                accepted = (len(generation) == 33 and generation.endswith(b"\n")
                            and payload.endswith(b"\n") and accept(generation[:-1].decode("ascii"), payload[:-1]))
            conn.sendall(b"ok\n" if accepted else b"rejected\n")
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        print("MQTT-Energieaktion konnte nicht verarbeitet werden.", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
