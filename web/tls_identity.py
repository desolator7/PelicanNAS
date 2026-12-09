"""Select immutable certificate/key pairs for new HTTPS connections."""

import re
import ssl
from pathlib import Path

CONFIG = Path("/etc/pelicannas/web")
GENERATION = re.compile("[a-f0-9]{32}")


def active(config=CONFIG):
    try:
        version = (config / "tls-active").read_text().strip()
    except FileNotFoundError:
        return "original"
    if version != "original" and not GENERATION.fullmatch(version):
        raise ValueError("Ungültige HTTPS-Zertifikatsgeneration.")
    return version


def directory(config, version):
    if version == "original":
        return config
    if not GENERATION.fullmatch(version):
        raise ValueError("Ungültige Zertifikatskennung.")
    return config / ("tls-" + version)


def context(path):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(path / "tls.crt", path / "tls.key", password=lambda: "")
    return ctx
