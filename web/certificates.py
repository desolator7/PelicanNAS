"""Stage, validate and reversibly activate the NAS's HTTPS identity."""

import fcntl
import grp
import hashlib
import ipaddress
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

import tls_identity
from nas_common import Conflict, atomic_write, load, save
from security_audit import record

CONFIG = tls_identity.CONFIG
PEM = serialization.Encoding.PEM
FULLCHAIN = re.compile(rb"(?:\s*-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----\s*)+")
DNS = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.I | re.ASCII)


def chain(data):
    if not FULLCHAIN.fullmatch(data):
        raise ValueError("Bitte ausschließlich PEM-Zertifikate in Blatt-zu-Aussteller-Reihenfolge angeben.")
    certs = x509.load_pem_x509_certificates(data)
    if not 1 <= len(certs) <= 16:
        raise ValueError("Ungültige Länge der Zertifikatskette.")
    return certs


def metadata(cert):
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = [str(x.value) for x in san if isinstance(x, (x509.DNSName, x509.IPAddress))]
    except x509.ExtensionNotFound:
        names = []
    return {"subject": cert.subject.rfc4514_string(), "issuer": cert.issuer.rfc4514_string(),
            "names": names, "from": cert.not_valid_before_utc.isoformat(), "until": cert.not_valid_after_utc.isoformat(),
            "fingerprint": cert.fingerprint(hashes.SHA256()).hex(":").upper()}


def san_value(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 253:
        raise ValueError("Ungültiger DNS-Name oder IP-Adresse.")
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        if not all(DNS.fullmatch(label) for label in value.split(".")):
            raise ValueError("Ungültiger DNS-Name.") from None
        return x509.DNSName(value.lower())


def generate(fields, csr):
    values = fields.get("names")
    if not isinstance(values, list) or not 1 <= len(values) <= 32:
        raise ValueError("Bitte 1 bis 32 DNS-Namen oder IP-Adressen angeben.")
    names = list(dict.fromkeys(san_value(value) for value in values))
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(names[0].value)[:64])])
    if csr:
        builder = x509.CertificateSigningRequestBuilder().subject_name(name)
    else:
        now = datetime.now(timezone.utc)
        builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                   .not_valid_after(now + timedelta(days=365)).add_extension(x509.BasicConstraints(False, None), True))
    obj = (builder.add_extension(x509.SubjectAlternativeName(names), False)
           .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
           .sign(key, hashes.SHA256()))
    return obj.public_bytes(PEM), key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def state_dir():
    return CONFIG / "cert-management"


@contextmanager
def locked():
    root = state_dir()
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def state():
    return load(state_dir() / "state.json", {})


def store(data):
    marker = state_dir() / "pending"
    if "trial" in data:
        atomic_write(marker, "pending\n")
    save(state_dir() / "state.json", data)
    if "trial" not in data:
        marker.unlink(missing_ok=True)


def boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def switch(version):
    atomic_write(CONFIG / "tls-active", version + "\n", 0o644)


def rollback(data):
    pending = data["trial"]
    switch(pending["previous"])
    del data["trial"]
    store(data)
    record("certificate", "Vorheriges HTTPS-Zertifikat wiederhergestellt · " + pending["fingerprint"])


def expire(data):
    trial = data.get("trial")
    if trial and (trial["boot"] != boot() or time.monotonic() >= trial["deadline"]):
        rollback(data)


def cert_data(version):
    return (tls_identity.directory(CONFIG, version) / "tls.crt").read_bytes()


def inspect():
    import mqtt_security
    with locked():
        data = state()
        expire(data)
        version = tls_identity.active(CONFIG)
        result = {"active": metadata(chain(cert_data(version))[0]), "revision": version, "csr": data.get("csr", ""),
                  "trial": data.get("trial"), "candidate": data.get("candidate")}
    config = mqtt_security.load_config() or {}
    ca = config.get("ca_pem")
    mqtt = {"mode": mqtt_security.tls_mode(config) if config else "verify", "cas": []}
    try:
        if not ca and config.get("ca_file"):
            ca = Path(config["ca_file"]).read_text()
        if ca:
            mqtt["cas"] = [metadata(c) for c in x509.load_pem_x509_certificates(ca.encode())]
    except (OSError, ValueError, UnsupportedAlgorithm):
        mqtt["error"] = "Die konfigurierte MQTT-CA konnte nicht gelesen werden."
    result["mqtt"] = mqtt
    return result


def download(which):
    with locked():
        data = state()
        if which == "csr" and data.get("csr"):
            return (state_dir() / (data["csr"] + ".csr")).read_text()
        if which == "candidate" and data.get("candidate"):
            return "".join(c.public_bytes(PEM).decode() for c in chain(cert_data(data["candidate"]["id"])))
        if which == "active":
            return "".join(c.public_bytes(PEM).decode() for c in chain(cert_data(tls_identity.active(CONFIG))))
        raise Conflict("Die angeforderte öffentliche Datei liegt nicht vor.")


def validate(certs, path, host):
    now = datetime.now(timezone.utc)
    if any(not c.not_valid_before_utc <= now < c.not_valid_after_utc for c in certs):
        raise ValueError("Mindestens ein Zertifikat ist abgelaufen oder noch nicht gültig.")
    leaf = certs[0]
    try:
        if leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise ValueError("Das Serverzertifikat ist als CA ausgestellt.")
    except x509.ExtensionNotFound:
        pass
    if not metadata(leaf)["names"]:
        raise ValueError("Das Serverzertifikat benötigt DNS- oder IP-Einträge im Subject Alternative Name.")
    if len({c.fingerprint(hashes.SHA256()) for c in certs}) != len(certs):
        raise ValueError("Die Zertifikatskette enthält doppelte Zertifikate.")
    for child, issuer in zip(certs, certs[1:]):
        child.verify_directly_issued_by(issuer)
    if certs[-1].issuer == certs[-1].subject:
        certs[-1].verify_directly_issued_by(certs[-1])
    tls_identity.context(path)
    name = san_value(host)
    args = ["openssl", "verify", "-partial_chain", "-purpose", "sslserver",
            "-verify_ip" if isinstance(name, x509.IPAddress) else "-verify_hostname", host]
    # The administrator supplies the chain. Check its signatures, constraints and
    # hostname locally; the administrator's browser checks client trust on activation.
    for filename, bundle in (("anchor.pem", certs[-1:]), ("leaf.pem", [leaf]), ("issuers.pem", certs[1:-1])):
        if bundle:
            atomic_write(path / filename, "".join(c.public_bytes(PEM).decode() for c in bundle))
    if len(certs) > 1 or leaf.subject == leaf.issuer:
        args.extend(["-trusted", str(path / "anchor.pem")])
    if len(certs) > 2:
        args.extend(["-untrusted", str(path / "issuers.pem")])
    result = subprocess.run([*args, str(path / "leaf.pem")], capture_output=True, timeout=5)
    if result.returncode:
        raise ValueError("Zertifikatskette, Serverzweck oder Verwaltungsname ungültig.")
    for file in ("anchor.pem", "leaf.pem", "issuers.pem"):
        (path / file).unlink(missing_ok=True)


def prepare(data, fields):
    action = fields.get("action")
    identity = secrets.token_hex(16)
    root = state_dir()
    if action == "csr":
        public, key = generate(fields, True)
        atomic_write(root / (identity + ".key"), key.decode())
        atomic_write(root / (identity + ".csr"), public.decode())
        old = data.get("csr")
        data["csr"] = identity
        store(data)
        if old:
            for suffix in (".key", ".csr"):
                (root / (old + suffix)).unlink(missing_ok=True)
        record("certificate", "Signaturantrag erstellt")
        return
    host = fields.get("host")
    san_value(host)
    csr = None
    if action == "renew":
        cert, key = generate(fields, False)
    else:
        if not isinstance(fields.get("certificate"), str):
            raise ValueError("Die PEM-Zertifikatskette fehlt.")
        cert = fields["certificate"].encode()
        if action == "signed":
            csr = fields.get("csr")
            if not csr or csr != data.get("csr"):
                raise Conflict("Der Signaturantrag ist nicht mehr aktuell.")
            key = (root / (csr + ".key")).read_bytes()
        else:
            if not isinstance(fields.get("key"), str):
                raise ValueError("Der private PEM-Schlüssel fehlt.")
            key = fields["key"].encode()
    certs = chain(cert)
    try:
        private = serialization.load_pem_private_key(key, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise ValueError("Ein gültiger, unverschlüsselter privater PEM-Schlüssel ist erforderlich.") from None
    path = tls_identity.directory(CONFIG, identity)
    path.mkdir(mode=0o700)
    try:
        atomic_write(path / "tls.crt", "".join(c.public_bytes(PEM).decode() for c in certs))
        atomic_write(path / "tls.key", private.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
        validate(certs, path, host)
        gid = grp.getgrnam("pelican-web").gr_gid
        for file in [path / "tls.crt", path / "tls.key", path]:
            os.chown(file, -1, gid)
            file.chmod(0o750 if file == path else 0o640)
        old = data.get("candidate")
        data["candidate"] = {"id": identity, "host": host, "certificate": metadata(certs[0]), "csr": csr}
        store(data)
    except BaseException:
        shutil.rmtree(path)
        raise
    if old and old["id"] != tls_identity.active(CONFIG):
        shutil.rmtree(tls_identity.directory(CONFIG, old["id"]), ignore_errors=True)
    record("certificate", "HTTPS-Zertifikat vorbereitet · " + metadata(certs[0])["fingerprint"])


def probe(fingerprint, host):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", 8443), timeout=5) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as conn:
            actual = hashlib.sha256(conn.getpeercert(binary_form=True)).digest().hex(":").upper()
            if actual != fingerprint:
                return False
            conn.sendall(b"GET /login HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            with conn.makefile("rb") as response:
                ok = response.readline(256).split()[1:2] == [b"200"]
                response.read(65536)
                return ok


def guard_active():
    return subprocess.run(["systemctl", "is-active", "--quiet", "pelican-cert-rollback.path"],
                          timeout=5, check=False).returncode == 0


def change(fields, served):
    with locked():
        data = state()
        expire(data)
        action = fields.get("action")
        trial = data.get("trial")
        if action in ("confirm", "rollback"):
            if not trial or trial["id"] != fields.get("id"):
                raise Conflict("Der Zertifikatswechsel ist nicht mehr offen.")
            if action == "rollback":
                rollback(data)
                return
            if (not isinstance(served, dict) or served.get("version") != trial["id"]
                    or served.get("accepted", 0) < trial["started"]
                    or served.get("host") != data["candidate"]["host"].lower()
                    or tls_identity.active(CONFIG) != trial["id"]):
                raise Conflict("Öffne eine neue HTTPS-Verbindung mit dem neuen Zertifikat.")
            previous = trial["previous"]
            del data["trial"]
            used = data.pop("candidate")
            csr = used.get("csr")
            if csr and data.get("csr") == csr:
                del data["csr"]
            store(data)
            if csr:
                for suffix in (".key", ".csr"):
                    (state_dir() / (csr + suffix)).unlink(missing_ok=True)
            if previous != "original":
                shutil.rmtree(tls_identity.directory(CONFIG, previous), ignore_errors=True)
            record("certificate", "HTTPS-Zertifikat bestätigt · " + trial["fingerprint"])
            return
        if trial:
            raise Conflict("Zuerst den laufenden Zertifikatswechsel bestätigen oder zurücksetzen.")
        if fields.get("revision") != tls_identity.active(CONFIG):
            raise Conflict("Das aktive Zertifikat hat sich geändert. Bitte aktualisieren.")
        if action in ("renew", "import", "csr", "signed"):
            try:
                prepare(data, fields)
            except (TypeError, InvalidSignature, UnsupportedAlgorithm, ssl.SSLError) as exc:
                raise ValueError("Zertifikat, Signatur oder zugehöriger Schlüssel ist ungültig.") from exc
        elif action == "activate":
            candidate = data.get("candidate")
            if not candidate or candidate["id"] != fields.get("id"):
                raise Conflict("Der Zertifikatsentwurf wurde ersetzt.")
            identity = candidate["id"]
            if not guard_active():
                raise Conflict("Die automatische Zertifikatsrücksetzung ist nicht verfügbar.")
            path = tls_identity.directory(CONFIG, identity)
            validate(chain(cert_data(identity)), path, candidate["host"])
            fingerprint = candidate["certificate"]["fingerprint"]
            started = time.monotonic()
            data["trial"] = {"id": identity, "previous": tls_identity.active(CONFIG), "fingerprint": fingerprint,
                             "boot": boot(), "started": started, "deadline": started + 300, "until": int(time.time()) + 300}
            store(data)
            try:
                switch(identity)
                if not probe(fingerprint, candidate["host"]):
                    raise Conflict("Der HTTPS-Test hat ein anderes Zertifikat empfangen.")
            except (OSError, ValueError, Conflict):
                rollback(data)
                raise Conflict("HTTPS-Prüfung fehlgeschlagen. Vorherige Fassung wieder aktiv.") from None
            record("certificate", "HTTPS-Test erfolgreich, Bestätigung ausstehend · " + fingerprint)
        else:
            raise ValueError("Unbekannte Zertifikatsaktion.")


def guard():
    while True:
        with locked():
            data = state()
            expire(data)
            if not data.get("trial"):
                (state_dir() / "pending").unlink(missing_ok=True)
                return
            delay = data["trial"]["deadline"] - time.monotonic()
        time.sleep(max(0.05, min(2, delay)))


if __name__ == "__main__":
    guard()
