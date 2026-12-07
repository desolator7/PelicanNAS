"""Handle the WD My Cloud Home Duo power button on the ISO GPIO controller."""

import subprocess
from datetime import timedelta
from pathlib import Path
from time import monotonic_ns

import gpiod
from gpiod.line import Direction, Edge

import power
from nas_common import command

MODEL = Path("/sys/firmware/devicetree/base/model")
GPIO_LABEL = "98007100.gpio"
# WD identifies this line as GPIO 123, with the ISO bank starting at 101.
GPIO_LINE = 22
LONG_PRESS_NS = 2_000_000_000


def handle_press(field):
    action = power.settings()[field]
    print(f"Powertaste {'lang' if field == 'buttonLong' else 'kurz'}: {action}", flush=True)
    if action != "ignore":
        try:
            if action == power.USB_EJECT_ACTION:
                command("systemctl", "start", "--no-block", "pelican-usb-eject.service")
            else:
                command("systemctl", "--no-block", action)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Aktion der Powertaste fehlgeschlagen: {exc}", flush=True)


def watch(button, on_press):
    pressed_at = None
    last_event = 0
    while True:
        timeout = None if pressed_at is None else max(0, (pressed_at + LONG_PRESS_NS - monotonic_ns()) / 1e9)
        if not button.wait_edge_events(timeout):
            if pressed_at is not None:
                pressed_at = None
                on_press("buttonLong")
            continue
        for event in button.read_edge_events():
            if event.line_seqno != last_event + 1:
                pressed_at = None
            last_event = event.line_seqno
            if event.event_type == gpiod.EdgeEvent.Type.RISING_EDGE:
                pressed_at = event.timestamp_ns
            elif pressed_at is not None:
                duration = event.timestamp_ns - pressed_at
                pressed_at = None
                on_press("buttonLong" if duration >= LONG_PRESS_NS else "buttonShort")


def main():
    if not MODEL.exists() or MODEL.read_bytes().rstrip(b"\0") != b"WD My Cloud Home Duo":
        raise SystemExit("Powertaste wird nur auf der WD My Cloud Home Duo unterstützt.")
    for device in Path("/dev").glob("gpiochip*"):
        with gpiod.Chip(str(device)) as chip:
            if chip.get_info().label != GPIO_LABEL:
                continue
            settings = gpiod.LineSettings(direction=Direction.INPUT, active_low=True, edge_detection=Edge.BOTH,
                                         debounce_period=timedelta(milliseconds=40))
            with chip.request_lines(consumer="pelican-power-button", config={GPIO_LINE: settings}) as button:
                command("systemd-notify", "--ready", "--status=Powertaste auf ISO-GPIO 22 aktiv")
                watch(button, handle_press)
    raise SystemExit("GPIO-Controller für die Powertaste fehlt.")


if __name__ == "__main__":
    main()
