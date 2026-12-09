"""Small, allowlisted security journal shared by the web and system services."""

import json
import pwd
import syslog
from datetime import datetime

from nas_common import command

IDENTIFIER = "pelican-security"
LABELS = {
    "certificate": "HTTPS-Zertifikat",
    "ssh_admin": "Administrativer SSH-Zugang",
    "sftp_key": "SFTP-Schlüssel",
    "login": "Web-Anmeldung",
    "login_failed": "Anmeldung fehlgeschlagen",
    "logout": "Abgemeldet",
    "password_migrated": "Webpasswort auf Argon2id umgestellt",
    "password_changed": "Webpasswort geändert",
    "session_revoked": "Websitzung beendet",
    "access_changed": "Freigaberechte geändert",
    "mqtt_settings": "MQTT-Einstellungen geändert",
    "mqtt_rollback": "MQTT-Konfiguration wiederhergestellt",
}


def record(event, detail=""):
    if event not in LABELS:
        raise ValueError("Unbekanntes Sicherheitsereignis.")
    syslog.openlog(IDENTIFIER, syslog.LOG_PID, syslog.LOG_AUTH)
    syslog.syslog(syslog.LOG_NOTICE, json.dumps([event, detail[:200]], ensure_ascii=True))


def recent():
    uid = pwd.getpwnam("pelican-web").pw_uid
    report = command("journalctl", "--quiet", "--no-pager", "-o", "json", "-n", "75",
                     "--reverse", f"SYSLOG_IDENTIFIER={IDENTIFIER}", "_UID=0", f"_UID={uid}",
                     timeout=8, text=True)
    rows = []
    for line in report.stdout.splitlines():
        try:
            item = json.loads(line)
            event, detail = json.loads(item["MESSAGE"])
            if event in LABELS and isinstance(detail, str):
                stamp = datetime.fromtimestamp(int(item["__REALTIME_TIMESTAMP"]) / 1e6).astimezone()
                rows.append({"time": stamp.isoformat(timespec="seconds"), "event": LABELS[event],
                             "detail": detail[:200]})
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
    return rows
