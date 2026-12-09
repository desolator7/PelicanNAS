"""Operations exposed to an authenticated web administrator."""

import access
import certificates
import ssh_keys
from nas_common import Conflict, locked
from security_audit import record


def status():
    ssh = ssh_keys.status()
    users = {}
    for name, user in access.config()["users"].items():
        keys = ssh_keys.user_lines(user)
        users[name] = {"enabled": user["sftp"], "keys": [ssh_keys.parse(key) for key in keys],
                       "revision": ssh_keys.revision("\n".join(keys))}
    return {"tls": certificates.inspect(), "ssh": ssh, "users": users}


def public_file(which):
    if which == "host":
        return ssh_keys.status()["host"]["public"] + "\n"
    return certificates.download(which)


def change(fields, served):
    kind = fields.get("kind")
    if kind not in ("tls", "admin", "sftp"):
        raise ValueError("Unbekannter Schlüsselbereich.")
    try:
        if kind == "tls":
            certificates.change(fields, served)
        elif kind == "admin":
            ssh_keys.stage(fields)
        else:
            with locked():
                access.change({**fields, "section": "ssh-keys"})
            fp = (ssh_keys.parse(fields["public"])["fingerprint"] if fields["action"] == "add"
                  else fields["fingerprint"])
            verb = "Hinzugefügt" if fields["action"] == "add" else "Widerrufen"
            record("sftp_key", f"{verb} · {fields['name']} · {fp}")
    except (ValueError, Conflict, OSError):
        record({"tls": "certificate", "admin": "ssh_admin", "sftp": "sftp_key"}[kind], "Anfrage abgelehnt")
        raise
    return {"updated": True}
