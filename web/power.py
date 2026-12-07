"""Power settings consumed by the hardware services."""

import fcntl
from pathlib import Path

from nas_common import Conflict, atomic_write, command

CONFIG = Path("/etc/pelicannas/power.conf")
LOCK = Path("/run/pelican-power.lock")
BUTTON_SERVICE = "pelican-power-button.service"
STANDBY_MINUTES = (0, 5, 10, 15, 30, 60, 120, 240)
FAN_PROFILES = ("balanced", "cool", "quiet", "extreme")
USB_EJECT_ACTION = "usb-eject-all"
BUTTON_ACTIONS = ("ignore", "poweroff", "reboot", USB_EJECT_ACTION)
BUTTON_KEYS = {"buttonShort": "POWER_BUTTON_SHORT", "buttonLong": "POWER_BUTTON_LONG"}


def settings():
    try:
        lines = CONFIG.read_text().splitlines()
    except FileNotFoundError:
        lines = []
    config = dict(line.split("=", 1) for line in lines if "=" in line)
    minutes = config.get("SATA_STANDBY_MINUTES", "30")
    profile = config.get("FAN_PROFILE", "balanced")
    result = {
        "standbyMinutes": next((value for value in STANDBY_MINUTES if str(value) == minutes), 30),
        "fanProfile": profile if profile in FAN_PROFILES else "balanced",
    }
    for field, key in BUTTON_KEYS.items():
        action = config.get(key)
        result[field] = action if action in BUTTON_ACTIONS else "ignore"
    return result


def button_available():
    return command("systemctl", "is-active", "--quiet", BUTTON_SERVICE, check=False).returncode == 0


def status():
    return {**settings(), "buttonAvailable": button_available()}


def configure(fields):
    minutes = fields.get("standbyMinutes")
    profile = fields.get("fanProfile")
    if type(minutes) is not int or minutes not in STANDBY_MINUTES:
        raise ValueError("Bitte eine gültige SATA-Standby-Zeit wählen.")
    if profile not in FAN_PROFILES:
        raise ValueError("Bitte ein gültiges Lüfterprofil wählen.")
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = settings()
        available = button_available()
        values = {**old, "standbyMinutes": minutes, "fanProfile": profile}
        for field in BUTTON_KEYS:
            action = fields.get(field, old[field])
            if action not in BUTTON_ACTIONS:
                raise ValueError("Bitte eine gültige Aktion für die Powertaste wählen.")
            if action != old[field] and not available:
                raise Conflict("Die Powertaste ist gerade nicht verfügbar.")
            values[field] = action
        if values != old:
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            lines = [f"SATA_STANDBY_MINUTES={minutes}", f"FAN_PROFILE={profile}"]
            lines.extend(f"{key}={values[field]}" for field, key in BUTTON_KEYS.items())
            atomic_write(CONFIG, "\n".join(lines) + "\n")
    return {**values, "buttonAvailable": available}
