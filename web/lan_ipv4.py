"""Manage the primary IPv4 configuration and protect the emergency interface."""

import fcntl
import ipaddress
import json
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path

import lan
from nas_common import Conflict, atomic_write, output

RUNTIME = Path("/run/systemd/network")
PERSISTENT = Path("/etc/systemd/network")
PROFILE = re.compile(r"[A-Za-z0-9_.-]+\.network\Z")
BASE_MARKER = "# PelicanNAS base: "


def _ip(value):
    try:
        if not isinstance(value, str):
            raise ValueError
        address = ipaddress.IPv4Address(value)
        if (address.is_unspecified or address.is_loopback or address.is_multicast
                or address.is_link_local or address.is_reserved):
            raise ValueError
        return address
    except ValueError:
        raise ValueError("Bitte eine gültige IPv4-Adresse angeben.") from None


def normalize(fields):
    mode = fields.get("mode")
    if mode == "dhcp":
        return {"mode": mode}
    if mode != "manual":
        raise ValueError("Bitte DHCP oder Manuell auswählen.")
    prefix = fields.get("prefix")
    if type(prefix) is not int or not 1 <= prefix <= 32:
        raise ValueError("Die Präfixlänge muss zwischen 1 und 32 liegen.")
    address = _ip(fields.get("address"))
    network = ipaddress.IPv4Network((address, prefix), strict=False)
    if prefix < 31 and address in (network.network_address, network.broadcast_address):
        raise ValueError("Die IPv4-Adresse darf keine Netz- oder Broadcast-Adresse sein.")
    gateway = _ip(fields["gateway"]) if fields.get("gateway") else None
    if gateway and (gateway not in network or gateway == address
                    or prefix < 31 and gateway in (network.network_address, network.broadcast_address)):
        raise ValueError("Das Gateway muss eine andere Hostadresse im selben IPv4-Netz sein.")
    dns = fields.get("dns", [])
    if not isinstance(dns, list) or len(dns) > 3:
        raise ValueError("Gib bis zu drei IPv4-DNS-Server an.")
    return {"mode": mode, "address": str(address), "prefix": prefix,
            "gateway": str(gateway) if gateway else "", "dns": list(dict.fromkeys(str(_ip(item)) for item in dns))}


def _profile_path(name):
    return PERSISTENT / f"00-pelicannas-ipv4-{name}.network"


def _saved(name):
    try:
        with _profile_path(name).open() as profile:
            line = profile.readline()
        return json.loads(line.removeprefix(BASE_MARKER)) if line.startswith(BASE_MARKER) else None
    except FileNotFoundError:
        return None


def settings(state):
    name = state.get("interface")
    saved = _saved(name) if name else None
    if saved and saved.get("config"):
        return saved["config"]
    address = next((entry for entry in state.get("addresses", [])
                    if entry["family"] == "inet" and entry["address"] != str(lan.EMERGENCY_IP)), None)
    if not address or address["source"] == "DHCPv4":
        return {"mode": "dhcp"}
    return {"mode": "manual", "address": address["address"], "prefix": address["prefix"],
            "gateway": next(iter(state.get("gateways", {}).get("ipv4", [])), ""),
            "dns": [value for value in state.get("dns", []) if ":" not in value]}


def _profile(name, active, config):
    permanent = _profile_path(name)
    if active == permanent.name:
        metadata = _saved(name)
        if not metadata:
            raise ValueError("Das Basisprofil der LAN-Schnittstelle konnte nicht ermittelt werden.")
        active = metadata["base"]
    if not PROFILE.fullmatch(active):
        raise ValueError("Für diese LAN-Schnittstelle ist kein networkd-Profil aktiv.")
    base = output("networkctl", "cat", "--no-pager", active, timeout=4)
    if not base:
        raise ValueError("Das Basisprofil der LAN-Schnittstelle ist leer.")
    dhcp = "no"
    section = ""
    for line in base.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        key, sep, value = line.partition("=")
        if not sep or not value.strip():
            continue
        key, value = key.strip(), value.strip()
        if key in {"Address", "Gateway"} and section in {"Network", "Address", "Route"} and "." in value:
            raise ValueError("Das Basisprofil enthält bereits manuelle IPv4-Adressen oder Routen.")
        if section == "Network" and key == "DHCP":
            dhcp = value.lower()
    ipv6 = dhcp in {"yes", "true", "on", "1", "both", "ipv6"}
    ipv4 = config["mode"] == "dhcp"
    setting = "yes" if ipv4 and ipv6 else "ipv4" if ipv4 else "ipv6" if ipv6 else "no"
    metadata = BASE_MARKER + json.dumps({"base": active, "config": config})
    lines = [metadata, base, "", "[Match]", "Name=", f"Name={name}", "", "[Network]", f"DHCP={setting}"]
    if not ipv4:
        lines.append(f"Address={config['address']}/{config['prefix']}")
        if config["gateway"]:
            lines.append(f"Gateway={config['gateway']}")
        lines.extend(f"DNS={address}" for address in config["dns"])
    return "\n".join(lines) + "\n"


@contextmanager
def _locked():
    with Path("/run/pelicannas-ipv4.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def change(fields):
    config = normalize(fields)
    with _locked():
        state = lan.status()
        name = lan.interface()
        if config == settings(state):
            return {"settings": config, "changed": False}
        path = _profile_path(name)
        if (state.get("networkFile") != path.name or not _saved(name)
                or not any(entry["address"] == str(lan.EMERGENCY_IP) for entry in state.get("addresses", []))):
            raise Conflict("Die Notfall-Adresse ist nicht aktiv. Die Hauptadresse wurde nicht geändert.")
        content = _profile(name, path.name, config)
        previous = path.read_text()
        atomic_write(path, content, mode=0o644)
        try:
            output("systemd-run", "--quiet", "--collect", "--on-active=3s", "--timer-property=AccuracySec=1s",
                   "/usr/bin/networkctl", "reload", timeout=5)
        except (OSError, subprocess.SubprocessError):
            atomic_write(path, previous, mode=0o644)
            raise
        return {"settings": config, "changed": True}


def _emergency_dropin(name):
    return RUNTIME / (_profile_path(name).name + ".d") / "50-emergency.conf"


def setup_emergency():
    with _locked():
        name = lan.interface()
        state = lan.status()
        path = _profile_path(name)
        dropin = _emergency_dropin(name)
        rules = f"""
table ip pelican_emergency {{
    chain input {{
        type filter hook input priority -10; policy accept;
        ip daddr {lan.EMERGENCY_IP} iifname "{name}" ip saddr {lan.EMERGENCY_NET} tcp dport 8443 accept
        ip daddr {lan.EMERGENCY_IP} drop
    }}
}}
"""
        exists = subprocess.run(["nft", "list", "table", "ip", "pelican_emergency"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
        if exists:
            rules = "delete table ip pelican_emergency\n" + rules
        subprocess.run(["nft", "-f", "-"], input=rules, text=True, timeout=5, check=True)
        if not path.exists():
            if settings(state)["mode"] != "dhcp":
                raise ValueError("Das LAN-Basisprofil muss für die Ersteinrichtung IPv4 per DHCP verwenden.")
            atomic_write(path, _profile(name, state.get("networkFile") or "", {"mode": "dhcp"}), mode=0o644)
        elif not _saved(name):
            raise ValueError("Das LAN-Profil am Zielpfad gehört nicht zur PelicanNAS-Konfiguration.")
        dropin.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(dropin, f"[Address]\nAddress={lan.EMERGENCY_IP}/16\nDuplicateAddressDetection=ipv4\n",
                     mode=0o644)
        output("networkctl", "reload", timeout=10)


if __name__ == "__main__":
    setup_emergency()
