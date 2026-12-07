"""Source networks and read-only status for the NAS's Ethernet interface."""

import ipaddress
import json
import subprocess
from pathlib import Path

from nas_common import output

INTERFACE_FILE = Path("/etc/pelicannas/lan-interface")
LOOPBACK = ipaddress.IPv4Network("127.0.0.0/8")
EMERGENCY_IP = ipaddress.IPv4Address("169.254.77.1")
EMERGENCY_NET = ipaddress.IPv4Network("169.254.0.0/16")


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
            ["/usr/sbin/ip", "-j", "-4", "address", "show", "dev", interface()],
            capture_output=True, check=True, timeout=3,
        )
        return tuple(sorted({
            ipaddress.IPv4Interface(f"{address['local']}/{address['prefixlen']}").network
            for device in json.loads(result.stdout)
            for address in device["addr_info"]
            if address.get("scope") == "global" and address["prefixlen"] > 0
            and ipaddress.IPv4Address(address["local"]) != EMERGENCY_IP
        }))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return ()


def _read_command(*args):
    try:
        return output(*args, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return ""


def _read_json(*args, default):
    try:
        return json.loads(_read_command(*args))
    except ValueError:
        return default


def _read_link_attribute(name, attribute):
    try:
        return (Path("/sys/class/net") / name / attribute).read_text().strip() or None
    except OSError:
        return None


def _networkd_address(entry):
    try:
        return str(ipaddress.ip_address(bytes(entry["Address"])))
    except (KeyError, TypeError, ValueError):
        return None


def status():
    try:
        name = interface()
    except (OSError, ValueError):
        return {"available": False}
    devices = _read_json("ip", "-j", "address", "show", "dev", name, default=[])
    if not devices:
        return {"interface": name, "available": False}

    device = devices[0]
    networkd = _read_json("networkctl", "status", "--json=short", name, default={})
    sources = {
        (_networkd_address(entry), entry.get("PrefixLength")): entry.get("ConfigSource")
        for entry in networkd.get("Addresses", [])
    }
    addresses = []
    for entry in device.get("addr_info", []):
        address = entry["local"]
        prefix = entry["prefixlen"]
        addresses.append({"address": address, "prefix": prefix, "family": entry["family"],
                          "scope": entry.get("scope"), "source": sources.get((address, prefix))})

    gateways = {}
    for version in (4, 6):
        routes = _read_json("ip", "-j", f"-{version}", "route", "show", "default", "dev", name, default=[])
        gateways[f"ipv{version}"] = list(dict.fromkeys(route["gateway"] for route in routes if route.get("gateway")))

    details = {}
    for line in _read_command("networkctl", "status", "--no-pager", "--lines=0", name).splitlines():
        label, _, value = line.partition(":")
        if label.strip() in {"Auto negotiation", "Port"}:
            details[label.strip()] = value.strip()
    speed = _read_link_attribute(name, "speed")
    carrier = _read_link_attribute(name, "carrier")
    autonegotiation = {"yes": True, "no": False}.get(details.get("Auto negotiation"))
    return {
        "interface": name, "available": True,
        "networkFile": Path(networkd["NetworkFile"]).name if networkd.get("NetworkFile") else None,
        "state": device.get("operstate"), "carrier": {"1": True, "0": False}.get(carrier),
        "mac": device.get("address"), "driver": networkd.get("Driver"),
        "speedMbps": int(speed) if speed and speed.isdecimal() and int(speed) > 0 else None,
        "duplex": _read_link_attribute(name, "duplex"), "autonegotiation": autonegotiation,
        "mtu": device.get("mtu"), "minMtu": networkd.get("MinimumMTU"), "maxMtu": networkd.get("MaximumMTU"),
        "port": details.get("Port"),
        "addresses": addresses, "gateways": gateways,
        "dns": list(dict.fromkeys(filter(None, map(_networkd_address, networkd.get("DNS", []))))),
    }
