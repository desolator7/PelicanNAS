"""Manage authenticated Samba shares and per-user SFTP mount trees."""

import copy
import grp
import ipaddress
import os
import pwd
import re
import subprocess
import sys
from pathlib import Path

import lan
import ssh_keys
import usb
from nas_common import Conflict, atomic_write, command, load, locked, output, save

CONFIG = Path("/etc/pelicannas/access/config.json")
SMB_CONF = Path("/etc/samba/smb.conf")
SFTP_CONF = Path("/etc/pelicannas/sftp.conf")
SFTP_ROOT = Path("/srv/pelican/sftp")
KEYS = Path("/run/pelican-access/keys")
SATA = Path("/srv/pelican/data")
ACCOUNT_GROUP = "pelican-access"
NAME = re.compile(r"[a-z][a-z0-9_-]{1,23}")
SERVICES = {"smb": "smbd.service", "sftp": "pelican-sftp.service"}
PROTOCOLS = tuple(SERVICES)
RESERVED = {"global", "homes", "printers", "root"}
DEFAULT = {"services": {protocol: False for protocol in PROTOCOLS}, "shares": {}, "users": {}}

SMB_GLOBAL = """[global]
    server role = standalone server
    interfaces = lo {interface}
    bind interfaces only = yes
    smb ports = 445
    disable netbios = yes
    server min protocol = SMB3_11
    server smb encrypt = required
    map to guest = Never
    load printers = no
    usershare max shares = 0
    disable spoolss = yes
    access based share enum = yes
    follow symlinks = no
    wide links = no
    log file = /var/log/samba/log.smbd
    max log size = 512
"""


def normalize_networks(value):
    """Return canonical IPv4 networks restricted to the connected LAN."""
    if not isinstance(value, dict):
        raise ValueError("Für SMB und SFTP müssen Quellnetze angegeben werden.")
    allowed = (lan.LOOPBACK, *lan.networks())
    result = {}
    for protocol in PROTOCOLS:
        entries = value.get(protocol)
        if isinstance(entries, str):
            entries = re.split(r"[,\s]+", entries.strip()) if entries.strip() else []
        if not isinstance(entries, list) or not entries or len(entries) > 16:
            raise ValueError("Jedes Protokoll braucht mindestens ein Quellnetz.")
        networks = []
        for item in entries:
            if not isinstance(item, str) or len(item) > 43:
                raise ValueError("Ungültiges Quellnetz.")
            try:
                network = ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise ValueError("Ungültiges Quellnetz.") from exc
            if network.version != 4 or not any(network.subnet_of(parent) for parent in allowed):
                raise ValueError("Quellnetze müssen im direkt verbundenen IPv4-Netz oder im Loopback-Netz liegen.")
            networks.append(network)
        result[protocol] = [str(network) for network in sorted(
            set(networks), key=lambda value: (int(value.network_address), value.prefixlen))]
    return result


def network_state(state):
    """Read the persisted allowlist while failing closed on an old or broken file."""
    if "networks" not in state:
        return {protocol: ["127.0.0.1/32", *(str(net) for net in lan.networks())] for protocol in PROTOCOLS}
    try:
        return normalize_networks(state["networks"])
    except ValueError:
        return {protocol: ["127.0.0.1/32"] for protocol in PROTOCOLS}


def config():
    stored = load(CONFIG, DEFAULT)
    state = copy.deepcopy(DEFAULT)
    if isinstance(stored, dict):
        for key in ("services", "shares", "users"):
            if isinstance(stored.get(key), dict):
                state[key] = stored[key]
        if "networks" in stored:
            state["networks"] = stored["networks"]
    return state


def status():
    state = copy.deepcopy(config())
    for user in state["users"].values():
        user["keySet"] = bool(ssh_keys.user_lines(user))
        user.pop("key", None)
        user.pop("keys", None)
    state["running"] = {
        protocol: output("systemctl", "is-active", service, check=False) == "active"
        for protocol, service in SERVICES.items()
    }
    state["sources"] = {"sata": "SATA 1 · repliziert", **usb.sources()}
    state["readOnlySources"] = [key for key, volume in usb.volumes().items() if volume.get("readOnly")]
    state["mountedSources"] = sorted(usb.mounts())
    state["sataReady"] = sata_ready()
    state["networks"] = network_state(state)
    return state


def sata_ready():
    info = Path("/etc/pelicannas/storage/data").read_text().split()
    return output("findmnt", "-nro", "UUID", "--mountpoint", str(SATA), check=False) == info[1]


def group(name):
    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        command("groupadd", "--system", name)
        return grp.getgrnam(name).gr_gid


def account(name, gid):
    try:
        info = pwd.getpwnam(name)
    except KeyError:
        return None
    if (info.pw_gid, info.pw_dir, info.pw_shell) != (gid, "/", "/usr/sbin/nologin"):
        raise Conflict("Dieser Name gehört bereits einem Systemkonto.")
    return info


def ensure_user(name, user, gid, groups):
    if account(name, gid) is None:
        command("useradd", "-M", "-d", "/", "-s", "/usr/sbin/nologin", "-g", ACCOUNT_GROUP, name)
    member = [groups[share] for share, right in user["rights"].items()
              if right in {"ro", "rw"} and share in groups]
    if set(member) != {entry.gr_name for entry in grp.getgrall() if name in entry.gr_mem}:
        command("usermod", "-G", ",".join(member), name)


def share_directories(state, whole_volumes, read_only_shares=()):
    sata = sata_ready() if any(item["source"] == "sata" for item in state["shares"].values()) else False
    mounted = usb.mounts()
    paths = {}
    groups = {}
    for name, item in state["shares"].items():
        source = item["source"]
        if source in whole_volumes:
            if source in mounted:
                paths[name] = mounted[source]
            continue
        unix_group = f"pn-{name}"
        gid = group(unix_group)
        groups[name] = unix_group
        if source == "sata" and sata:
            parent = SATA / "storage/shares"
            command("setfacl", "-m", f"g:{ACCOUNT_GROUP}:--x", str(parent.parent))
        elif source in mounted:
            parent = mounted[source] / "pelican-shares"
            if name not in read_only_shares:
                command("setfacl", "-m", f"g:{ACCOUNT_GROUP}:--x", str(mounted[source]))
                parent.mkdir(mode=0o700, exist_ok=True)
            elif not (parent / name).exists():
                continue
        else:
            continue
        if parent.is_symlink() or parent.stat().st_uid != 0:
            raise Conflict("Das Freigabeverzeichnis muss root gehören und direkt auf dem Datenträger liegen.")
        path = parent / name
        if name in read_only_shares:
            if path.is_symlink() or not path.is_dir() or (path.stat().st_uid, path.stat().st_gid) != (0, gid):
                raise Conflict("Ein vorhandener Ordner kollidiert mit der Freigabe.")
            paths[name] = path
            continue
        command("setfacl", "-m", f"g:{ACCOUNT_GROUP}:--x", str(parent))
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            if path.is_symlink() or not path.is_dir() or (path.stat().st_uid, path.stat().st_gid) != (0, gid):
                raise Conflict("Ein vorhandener Ordner kollidiert mit der Freigabe.")
        else:
            os.chown(path, 0, gid)
            path.chmod(0o2770)
            command("setfacl", "-m", "d:u::rwx,d:g::rwx,d:o::---", str(path))
        paths[name] = path
    return paths, groups


def authorized(state, name, share, protocol):
    user = state["users"][name]
    entry = state["shares"][share]
    return (state["services"][protocol] and user[protocol] and entry[protocol]
            and user["rights"].get(share) in {"ro", "rw"})


def smb_config(state, paths, whole_volumes, read_only_shares):
    networks = network_state(state)
    global_config = SMB_GLOBAL.format(interface=lan.interface()).replace(
        "[global]\n",
        f"[global]\n    hosts allow = {' '.join(networks['smb'])}\n    hosts deny = ALL\n",
        1,
    )
    sections = [global_config]
    for share, path in paths.items():
        users = [name for name in state["users"] if authorized(state, name, share, "smb")]
        if not users:
            continue
        writers = [name for name in users if state["users"][name]["rights"][share] == "rw"]
        lines = [f"[{share}]", f"    path = {path}", f"    valid users = {', '.join(users)}",
                 "    read only = yes", "    create mask = 0660", "    force create mode = 0660",
                 "    directory mask = 2770", "    force directory mode = 2770"]
        if state["shares"][share]["source"] in whole_volumes:
            lines.extend(["    store dos attributes = no", "    ea support = no"])
        if writers and share not in read_only_shares:
            lines.append(f"    write list = {', '.join(writers)}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections) + "\n", len(sections) > 1


def sftp_config(state):
    """Build the isolated SFTP daemon configuration from the allowlist."""
    hosts = " ".join(f"*@{network}" for network in network_state(state)["sftp"])
    return f"""Port 2222
AddressFamily inet
HostKey /etc/ssh/ssh_host_ed25519_key
PidFile /run/pelican-sftp.pid
UsePAM yes
PermitRootLogin no
PubkeyAuthentication yes
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
AllowUsers {hosts}
AllowGroups pelican-access
AuthorizedKeysFile /run/pelican-access/keys/%u
ChrootDirectory /srv/pelican/sftp/%u
ForceCommand internal-sftp -d / -u 0002
DisableForwarding yes
PermitTTY no
PermitTunnel no
PermitUserEnvironment no
PermitUserRC no
Subsystem sftp internal-sftp
"""


def stop_access():
    command("systemctl", "stop", *SERVICES.values(), timeout=20)
    # Restrict unmounting to the private SFTP tree.
    for target in reversed(output("findmnt", "-rn", "-o", "TARGET").splitlines()):
        if target.startswith(f"{SFTP_ROOT}/"):
            command("umount", "--", target)
    KEYS.mkdir(mode=0o755, parents=True, exist_ok=True)
    KEYS.parent.chmod(0o755)
    KEYS.chmod(0o755)
    for path in KEYS.iterdir():
        path.unlink()


def configure_sftp(state, paths, read_only_shares):
    SFTP_ROOT.mkdir(mode=0o755, exist_ok=True)
    SFTP_ROOT.chmod(0o755)
    running = False
    for name, user in state["users"].items():
        shares = [share for share in paths if authorized(state, name, share, "sftp")]
        if not shares:
            continue
        home = SFTP_ROOT / name
        home.mkdir(mode=0o755, exist_ok=True)
        home.chmod(0o755)
        for share in shares:
            target = home / share
            target.mkdir(mode=0o000, exist_ok=True)
            command("mount", "--bind", str(paths[share]), str(target))
            mode = "ro" if share in read_only_shares else user["rights"][share]
            command("mount", "-o", f"remount,bind,{mode},nosuid,nodev,noexec", str(target))
        atomic_write(KEYS / name, "\n".join(ssh_keys.user_lines(user)) + "\n", 0o644)
        running = True
    return running


def apply(state, password=None):
    state = copy.deepcopy(state)
    state["networks"] = network_state(state)
    stop_access()
    gid = group(ACCOUNT_GROUP)
    whole_volumes = {key: volume for key, volume in usb.volumes().items()
                     if volume["filesystem"] in usb.COMPATIBLE_FILESYSTEMS}
    read_only_sources = {key for key, volume in usb.volumes().items()
                         if volume.get("readOnly", key in whole_volumes)}
    read_only_shares = {name for name, item in state["shares"].items() if item["source"] in read_only_sources}
    paths, groups = share_directories(state, whole_volumes, read_only_shares)
    for name, user in state["users"].items():
        ensure_user(name, user, gid, groups)
    smb, run_smb = smb_config(state, paths, whole_volumes, read_only_shares)
    atomic_write(SMB_CONF, smb, 0o644)
    command("testparm", "-s", str(SMB_CONF))
    atomic_write(SFTP_CONF, sftp_config(state), 0o644)
    command("sshd", "-t", "-f", str(SFTP_CONF))
    run_sftp = configure_sftp(state, paths, read_only_shares)
    if password is not None:
        name, value = password
        command("smbpasswd", "-s", "-a", name, input=(value + "\n").encode() * 2)
    if run_smb:
        command("systemctl", "start", SERVICES["smb"], timeout=15)
    if run_sftp:
        command("systemctl", "start", SERVICES["sftp"], timeout=15)


def valid_name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value) or value in RESERVED:
        raise ValueError("Der Name braucht 2–24 Kleinbuchstaben, Ziffern, Bindestriche oder Unterstriche und beginnt mit einem Buchstaben.")
    return value


def protocols(request):
    value = {protocol: request.get(protocol) for protocol in PROTOCOLS}
    if any(type(enabled) is not bool for enabled in value.values()):
        raise ValueError("Bitte beide Protokolleinstellungen angeben.")
    return value


def public_key(value):
    return ssh_keys.parse(value)["public"]


def change(request):
    old = config()
    state = copy.deepcopy(old)
    section = request.get("section")
    password = None
    if section == "networks":
        raw = request.get("networks", request)
        state["networks"] = normalize_networks(raw)
    elif section == "services":
        enabled = protocols(request)
        state["services"] = enabled
    elif section == "share":
        enabled = protocols(request)
        name = valid_name(request.get("name"))
        source = request.get("source")
        previous = state["shares"].get(name)
        if not isinstance(source, str):
            raise ValueError("Bitte einen Datenträger auswählen.")
        if previous and source != previous["source"]:
            raise ValueError("Der Datenträger einer vorhandenen Freigabe kann nicht gewechselt werden.")
        if not previous and (source not in {"sata", *usb.mounts()} or source == "sata" and not sata_ready()):
            raise Conflict("Der ausgewählte Datenträger ist nicht eingebunden.")
        state["shares"][name] = {**enabled, "source": source}
    elif section == "user":
        enabled = protocols(request)
        name = valid_name(request.get("name"))
        previous = state["users"].get(name, {"key": "", "smbSet": False})
        key, secret, rights = request.get("key", ""), request.get("password", ""), request.get("rights")
        if not isinstance(rights, dict) or any(
            share not in state["shares"] or right not in ("ro", "rw", "")
            for share, right in rights.items()
        ):
            raise ValueError("Ungültige Freigaberechte.")
        if not isinstance(key, str) or len(key) > 4096 or not isinstance(secret, str):
            raise ValueError("Ungültige Zugangsdaten.")
        keys = ssh_keys.user_lines(previous)
        if key.strip():
            first = public_key(key)
            keys = [first, *(line for line in keys[1:] if line.split()[:2] != first.split()[:2])]
        if enabled["sftp"] and not keys:
            raise ValueError("Für SFTP ist ein öffentlicher SSH-Schlüssel erforderlich.")
        if secret:
            if not 12 <= len(secret.encode()) <= 128 or any(char in secret for char in "\x00\r\n"):
                raise ValueError("Das SMB-Passwort braucht 12–128 Zeichen ohne Zeilenumbruch.")
            password = (name, secret)
        if enabled["smb"] and not (secret or previous["smbSet"]):
            raise ValueError("Für SMB ist ein Passwort erforderlich.")
        state["users"][name] = {**enabled, "keys": keys, "smbSet": bool(secret or previous["smbSet"]),
                                "rights": {share: right for share, right in rights.items() if right}}
    elif section == "ssh-keys":
        name = valid_name(request.get("name"))
        if name not in state["users"]:
            raise Conflict("Das Dateikonto existiert nicht mehr.")
        user = state["users"][name]
        keys = ssh_keys.user_lines(user)
        metadata = [ssh_keys.parse(line) for line in keys]
        if request.get("revision") != ssh_keys.revision("\n".join(keys)):
            raise Conflict("Die Schlüsselliste wurde zwischenzeitlich geändert.")
        if request.get("action") == "add":
            entry = ssh_keys.parse(request.get("public"), request.get("label"))
            if any(old["fingerprint"] == entry["fingerprint"] for old in metadata):
                raise Conflict("Dieser Schlüssel ist bereits hinterlegt.")
            keys.append(entry["public"])
        elif request.get("action") == "remove":
            keys = [old["public"] for old in metadata if old["fingerprint"] != request.get("fingerprint")]
            if len(keys) == len(metadata):
                raise Conflict("Der Schlüssel ist nicht mehr hinterlegt.")
            if not keys and user["sftp"]:
                if request.get("disableSftp") is not True:
                    raise Conflict("Beim letzten Schlüssel muss SFTP für dieses Konto deaktiviert werden.")
                user["sftp"] = False
        else:
            raise ValueError("Unbekannte Schlüsselaktion.")
        user.pop("key", None)
        user["keys"] = keys
    else:
        raise ValueError("Unbekannte Freigabeeinstellung.")
    try:
        apply(state, password)
        save(CONFIG, state)
    except (Conflict, OSError, subprocess.SubprocessError):
        apply(old)
        raise
    return status()


def remove_volume_shares(state, names):
    updated = copy.deepcopy(state)
    for name in names:
        del updated["shares"][name]
        for user in updated["users"].values():
            user["rights"].pop(name, None)
    try:
        apply(updated)
        save(CONFIG, updated)
    except (Conflict, OSError, subprocess.SubprocessError):
        apply(state)
        raise


if __name__ == "__main__":
    try:
        with locked():
            state = config()
            if any(item["source"] == "sata" for item in state["shares"].values()) and not sata_ready():
                raise Conflict("SATA-Datenspeicher wartet auf die Entsperrung.")
            apply(state)
    except (Conflict, OSError, subprocess.SubprocessError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
