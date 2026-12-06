"""Read active SMB and SFTP sessions without exposing credentials."""

import ipaddress
import json
import re
from datetime import datetime

import access
from nas_common import command


def _text(value, maximum=128):
    """Keep status data printable and bounded before it reaches the web UI."""
    if not isinstance(value, str):
        return ""
    return value[:maximum].replace("\x00", "")


def _address(value):
    """Return a safe IP or hostname from status output."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    for prefix in ("ipv4:", "ipv6:"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
            break
    if value.count(":") == 1 and value.rsplit(":", 1)[1].isdigit():
        value = value.rsplit(":", 1)[0]
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", value):
            return value
        return ""


def _smb():
    active = command("systemctl", "is-active", "--quiet", "smbd.service", check=False, timeout=3)
    if active.returncode:
        return [], ""
    result = command("smbstatus", "--json", check=False, timeout=5)
    if result.returncode:
        return [], "SMB-Sitzungen konnten nicht abgefragt werden."
    try:
        report = json.loads(result.stdout)
    except (TypeError, ValueError):
        return [], "SMB-Sitzungen lieferten ein ungültiges Statusformat."
    sessions = report.get("sessions", {})
    tcons = report.get("tcons", {})
    if not isinstance(sessions, dict) or not isinstance(tcons, dict):
        return [], "SMB-Sitzungen lieferten ein unbekanntes Statusformat."
    shares_by_session = {}
    for tcon in tcons.values():
        if not isinstance(tcon, dict):
            continue
        session_id = str(tcon.get("session_id", ""))
        service = _text(tcon.get("service"), 80)
        if session_id and service and service not in shares_by_session.setdefault(session_id, []):
            shares_by_session[session_id].append(service)
    rows = []
    for session_id, entry in sessions.items():
        if not isinstance(entry, dict):
            continue
        encryption = entry.get("encryption")
        signing = entry.get("signing")
        rows.append({
            "id": _text(session_id, 80),
            "protocol": "SMB",
            "user": _text(entry.get("username"), 64) or "unbekannt",
            "remote": _address(entry.get("remote_machine")) or _address(entry.get("hostname")) or "unbekannt",
            "shares": sorted(shares_by_session.get(str(session_id), [])),
            "dialect": _text(entry.get("session_dialect"), 32),
            "encrypted": isinstance(encryption, dict) and encryption.get("degree") not in (None, "", "none"),
            "signed": isinstance(signing, dict) and signing.get("degree") not in (None, "", "none"),
        })
    return rows, ""


ENDPOINT = re.compile(r"(?P<address>\[[^]]+\]|[^\s:]+):(?P<port>\d+)$")
PID = re.compile(r"\bpid=(\d+)\b")
SFTP_USER = re.compile(r"^(?:sshd|sshd-session):\s*([a-z][a-z0-9_-]{1,23})(?:@|\s+\[priv\])")


def _endpoint(value):
    match = ENDPOINT.search(value or "")
    if not match or match.group("port") != "2222":
        return ""
    address = match.group("address").strip("[]")
    return _address(address)


def _sftp_user(pid, managed):
    if not pid.isdecimal() or int(pid) < 1:
        return ""
    result = command("ps", "-o", "user:32=", "-o", "args=", "-p", pid,
                     check=False, timeout=2, text=True)
    line = " ".join(result.stdout.split())
    if result.returncode:
        return ""
    owner, _, command_line = line.partition(" ")
    if owner in managed:
        return owner
    match = SFTP_USER.match(command_line)
    return match.group(1) if match and match.group(1) in managed else ""


def _sftp():
    result = command("ss", "-Htnp", "( sport = :2222 )", check=False, timeout=5, text=True)
    if result.returncode:
        return [], "SFTP-Sitzungen konnten nicht abgefragt werden."
    managed = set(access.config().get("users", {}))
    rows = []
    seen = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[0] != "ESTAB":
            continue
        # Only the local endpoint may use port 2222. This excludes outbound
        # connections whose peer happens to use that port.
        if not _endpoint(fields[3]):
            continue
        remote = _address(fields[4].rsplit(":", 1)[0].strip("[]"))
        if not remote:
            continue
        process = " ".join(fields[5:])
        pids = PID.findall(process)
        if not pids:
            continue
        pid, user = "", ""
        for candidate in pids:
            candidate_user = _sftp_user(candidate, managed)
            if candidate_user:
                pid, user = candidate, candidate_user
                break
        if not user:
            continue
        key = (pid, remote, user)
        if key in seen:
            continue
        seen.add(key)
        rows.append({"id": f"sftp-{pid}", "protocol": "SFTP", "user": user,
                     "remote": remote, "shares": [], "dialect": "SSH/SFTP",
                     "encrypted": True, "signed": True})
    return rows, ""


def status():
    smb_rows, smb_error = _smb()
    sftp_rows, sftp_error = _sftp()
    return {
        "checked": datetime.now().astimezone().isoformat(timespec="seconds"),
        "networks": access.config()["networks"],
        "sessions": smb_rows + sftp_rows,
        "errors": [error for error in (smb_error, sftp_error) if error],
    }
