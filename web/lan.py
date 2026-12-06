"""IPv4 source networks for the NAS's Ethernet interface."""

import ipaddress
import json
import subprocess
from pathlib import Path

INTERFACE_FILE = Path("/etc/pelicannas/lan-interface")
LOOPBACK = ipaddress.IPv4Network("127.0.0.0/8")


def interface():
    try:
        name = INTERFACE_FILE.read_text().strip()
    except FileNotFoundError:
        return "eth0"
    if not name or len(name) > 15 or not all(c.isascii() and (c.isalnum() or c in "_.-") for c in name):
        raise ValueError("Ungültige LAN-Schnittstelle.")
    return name


def networks():
    try:
        result = subprocess.run(
            ["/usr/sbin/ip", "-j", "-4", "address", "show", "dev", interface(), "scope", "global"],
            capture_output=True, check=True, timeout=3,
        )
        return tuple(sorted({
            ipaddress.IPv4Interface(f"{address['local']}/{address['prefixlen']}").network
            for device in json.loads(result.stdout)
            for address in device["addr_info"]
            if address["prefixlen"] > 0
        }))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return ()
