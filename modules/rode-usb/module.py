#!/usr/bin/env python3
"""Charlotte module: RØDE NT-USB Mini audio controls through ALSA and PipeWire.

Speaks module protocol v1 (docs/MODULE-PROTOCOL.md) over stdin/stdout using only
the Python standard library. Nothing but protocol lines goes to stdout.

What it controls, and how every value is read back:

* microphone gain: the device's own USB mixer control `Mic Capture Volume`
  (0..40 dB in 1 dB steps) through `amixer cset`, read back with `amixer cget`.
* direct monitoring: the `Mic Playback Switch` mixer control, same path.
* headphone output volume / mute: `wpctl set-volume|set-mute` on the device's
  PipeWire sink, read back with `wpctl get-volume`.
* microphone mute: `wpctl set-mute` on the device's PipeWire source, read back
  with `wpctl get-volume`. The device has no hardware capture-mute control in
  its USB mixer, so this is a PipeWire-level mute.
* readouts: serial and revision from the USB device's sysfs attributes, sample
  rate from the ALSA stream description.

The hardware headphone dial and mix knob are not readable and not shown. The
device's vendor HID interface is not used (see CLEANROOM.md).

Every external command is an argv list: no shell, and setting values are
validated as bool or bounded number before they get anywhere near a command.
Nothing here touches another device, and no file is written.
"""

import json
import os
import re
import subprocess
import sys

MODULE_NAME = "RØDE USB"
MODULE_VERSION = "0.1.0"

DEVICE_ID = "nt-usb-mini"
# DeviceInfo.class is a display hint for the app's icon and stage art. A host
# that predates the "microphone" class ignores the value and guesses an icon.
DEVICE_CLASS = "microphone"
VENDOR_ID = 0x19F7
PRODUCT_ID = 0x0015
# `alsa.components` of the PipeWire nodes reads "USB19f7:0015" for this device.
COMPONENT = "usb19f7:0015"

MIC_GAIN = "Mic Capture Volume"
MONITOR_SWITCH = "Mic Playback Switch"
BOOST_MAX = 500  # software gain on the capture node, percent; 100 = off
GAIN_MAX = 40  # 0 dB .. 40 dB, 1 dB per step, read from the control's range

USB_ROOT = "/sys/bus/usb/devices"
SAFE_SERIAL = re.compile(r"[A-Za-z0-9_.-]{1,64}")


class Reject(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def fail(code, message):
    return {"error": {"code": code, "message": message}}


# ---------------------------------------------------------------------------
# System access (replaced by a scripted fake in the tests)
# ---------------------------------------------------------------------------


class System:
    def run(self, argv, timeout=4.0):
        try:
            done = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return 127, ""
        except subprocess.TimeoutExpired:
            return 124, ""
        return done.returncode, done.stdout

    def read_text(self, path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except OSError:
            return None

    def listdir(self, path):
        try:
            return sorted(os.listdir(path))
        except OSError:
            return []


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


def parse_wpctl_volume(text):
    """`Volume: 0.57 [MUTED]` -> (0.57, True). None when it does not parse."""
    match = re.search(r"Volume:\s*([0-9]*\.?[0-9]+)", text or "")
    if not match:
        return None
    return float(match.group(1)), "[MUTED]" in text


def parse_amixer_values(text):
    """The `: values=...` line of `amixer cget` -> list of raw tokens."""
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith(": values="):
            return [token.strip() for token in line[len(": values=") :].split(",")]
    return None


def parse_stream_rates(text):
    """Distinct `Rates:` values of the ALSA stream file, e.g. [48000]."""
    rates = []
    for match in re.finditer(r"Rates:\s*([0-9, ]+)", text or ""):
        for token in match.group(1).split(","):
            token = token.strip()
            if token.isdigit() and int(token) not in rates:
                rates.append(int(token))
    return rates


def number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


# ---------------------------------------------------------------------------
# The device
# ---------------------------------------------------------------------------


class RodeMic:
    def __init__(self, system):
        self.sys = system

    # -- discovery ----------------------------------------------------------

    def dump(self):
        rc, out = self.sys.run(["pw-dump"], timeout=4.0)
        if rc != 0:
            return []
        try:
            data = json.loads(out)
        except ValueError:
            return []
        return data if isinstance(data, list) else []

    def find_nodes(self, dump=None):
        """The device's sink and source nodes and its ALSA card number.

        Returns None when the device is not present. The card number must be a
        plain integer: it is the only PipeWire-supplied value that is passed on
        to a command, so anything else is refused.
        """
        sink = source = None
        card = None
        for obj in dump if dump is not None else self.dump():
            if not str(obj.get("type", "")).endswith("Node"):
                continue
            props = obj.get("info", {}).get("props", {})
            if COMPONENT not in str(props.get("alsa.components", "")).lower():
                continue
            node = {"id": obj["id"], "name": str(props.get("node.name", ""))}
            media = props.get("media.class")
            if media == "Audio/Sink" and sink is None:
                sink = node
            elif media == "Audio/Source" and source is None:
                source = node
            raw_card = props.get("alsa.card")
            if isinstance(raw_card, int) and not isinstance(raw_card, bool) and raw_card >= 0:
                card = raw_card
            elif isinstance(raw_card, str) and raw_card.isdigit():
                card = int(raw_card)
        if card is None or (sink is None and source is None):
            return None
        return {"sink": sink, "source": source, "card": card}

    def require_nodes(self):
        nodes = self.find_nodes()
        if nodes is None:
            raise Reject("disconnected", "RØDE NT-USB Mini not found")
        return nodes

    def usb_attrs(self):
        """Serial and revision from the USB device's sysfs attributes."""
        for entry in self.sys.listdir(USB_ROOT):
            base = os.path.join(USB_ROOT, entry)
            vendor = (self.sys.read_text(os.path.join(base, "idVendor")) or "").strip()
            product = (self.sys.read_text(os.path.join(base, "idProduct")) or "").strip()
            if vendor.lower() != f"{VENDOR_ID:04x}" or product.lower() != f"{PRODUCT_ID:04x}":
                continue
            serial = (self.sys.read_text(os.path.join(base, "serial")) or "").strip()
            revision = (self.sys.read_text(os.path.join(base, "bcdDevice")) or "").strip()
            return {
                "serial": serial if SAFE_SERIAL.fullmatch(serial) else None,
                "revision": revision or None,
            }
        return {"serial": None, "revision": None}

    def descriptor(self):
        settings = {
            "output.volume": {
                "kind": "slider",
                "label": "Headphone volume",
                "unit": "%",
                "min": 0,
                "max": 100,
                "step": 1,
            },
            "output.mute": {"kind": "toggle", "label": "Mute headphones"},
            "mic.gain": {
                "kind": "slider",
                "label": "Microphone gain",
                "unit": "dB",
                "min": 0,
                "max": GAIN_MAX,
                "step": 1,
            },
            "mic.mute": {"kind": "toggle", "label": "Mute microphone"},
            "mic.boost": {
                "kind": "slider",
                "label": "Software boost",
                "unit": "%",
                "min": 100,
                "max": BOOST_MAX,
                "step": 5,
            },
            "monitor.enabled": {
                "kind": "toggle",
                "label": "Direct monitoring (hear yourself)",
            },
            "device.serial": {"kind": "readout", "label": "Serial number"},
            "device.revision": {"kind": "readout", "label": "USB revision"},
            "device.rate": {"kind": "readout", "label": "Sample rate"},
        }
        panels = [
            {"id": "microphone", "label": "Microphone", "order": 0,
             "settings": ["mic.gain", "mic.mute", "mic.boost", "monitor.enabled"]},
            {"id": "headphones", "label": "Headphones", "order": 1,
             "settings": ["output.volume", "output.mute"]},
            {"id": "device", "label": "Device", "order": 2,
             "settings": ["device.serial", "device.revision", "device.rate"]},
        ]
        device = {
            "id": DEVICE_ID,
            "vendor": "RØDE",
            "model": "NT-USB Mini",
            "class": DEVICE_CLASS,
            "refresh_ms": 3000,
            "pid": PRODUCT_ID,
            "transport": "usb",
            "panels": panels,
            "settings": settings,
        }
        serial = self.usb_attrs()["serial"]
        if serial:
            device["unit_id"] = f"rode-{serial}"
        return device

    # -- reads --------------------------------------------------------------

    def amixer_get(self, card, control):
        rc, out = self.sys.run(["amixer", "-c", str(card), "cget", f"name={control}"])
        if rc != 0:
            raise Reject("busy", f"amixer could not read '{control}'")
        values = parse_amixer_values(out)
        if not values:
            raise Reject("protocol", f"unparsable amixer output for '{control}'")
        return values

    def amixer_set(self, card, control, value):
        rc, _out = self.sys.run(["amixer", "-c", str(card), "-q", "cset", f"name={control}", value])
        if rc != 0:
            raise Reject("rejected", f"amixer refused '{control}' = {value}")

    def read_node(self, node, what):
        rc, out = self.sys.run(["wpctl", "get-volume", str(node["id"])])
        parsed = parse_wpctl_volume(out) if rc == 0 else None
        if parsed is None:
            raise Reject("busy", f"wpctl could not read the {what}")
        return parsed

    def read_gain(self, card):
        raw = [int(v) for v in self.amixer_get(card, MIC_GAIN)]
        return round(sum(raw) / len(raw))

    def read_monitor(self, card):
        return self.amixer_get(card, MONITOR_SWITCH)[0] == "on"

    def read_rate(self, card):
        text = self.sys.read_text(f"/proc/asound/card{card}/stream0")
        rates = parse_stream_rates(text)
        if not rates:
            return None
        return " / ".join(f"{rate / 1000:g} kHz" for rate in rates)

    def read_state(self):
        nodes = self.require_nodes()
        card = nodes["card"]
        state = {
            "mic.gain": self.read_gain(card),
            "monitor.enabled": self.read_monitor(card),
        }
        if nodes["source"] is not None:
            volume, muted = self.read_node(nodes["source"], "microphone volume")
            state["mic.mute"] = muted
            state["mic.boost"] = round(volume * 100)
        if nodes["sink"] is not None:
            volume, muted = self.read_node(nodes["sink"], "headphone volume")
            state["output.volume"] = round(volume * 100)
            state["output.mute"] = muted
        attrs = self.usb_attrs()
        if attrs["serial"]:
            state["device.serial"] = attrs["serial"]
        if attrs["revision"]:
            state["device.revision"] = attrs["revision"]
        rate = self.read_rate(card)
        if rate:
            state["device.rate"] = rate
        return state

    # -- setters ------------------------------------------------------------

    @staticmethod
    def need_number(key, value, low, high):
        if number(value) is None:
            raise Reject("rejected", f"{key} must be a number")
        if not low <= value <= high:
            raise Reject("rejected", f"{key} must be between {low} and {high}")
        return value

    @staticmethod
    def need_bool(key, value):
        if not isinstance(value, bool):
            raise Reject("rejected", f"{key} must be true or false")
        return value

    def need_sink(self):
        sink = self.require_nodes()["sink"]
        if sink is None:
            raise Reject("disabled", "the headphone output is not available")
        return sink

    def need_source(self):
        source = self.require_nodes()["source"]
        if source is None:
            raise Reject("disabled", "the microphone input is not available")
        return source

    def set_output_volume(self, value):
        value = self.need_number("output.volume", value, 0, 100)
        sink = self.need_sink()
        rc, _ = self.sys.run(["wpctl", "set-volume", str(sink["id"]), f"{value / 100:.4f}"])
        if rc != 0:
            raise Reject("rejected", "wpctl refused the volume")
        return round(self.read_node(sink, "headphone volume")[0] * 100)

    def set_output_mute(self, value):
        value = self.need_bool("output.mute", value)
        sink = self.need_sink()
        rc, _ = self.sys.run(["wpctl", "set-mute", str(sink["id"]), "1" if value else "0"])
        if rc != 0:
            raise Reject("rejected", "wpctl refused the mute change")
        return self.read_node(sink, "headphone volume")[1]

    def set_mic_gain(self, value):
        value = self.need_number("mic.gain", value, 0, GAIN_MAX)
        card = self.require_nodes()["card"]
        self.amixer_set(card, MIC_GAIN, str(int(round(value))))
        return self.read_gain(card)

    def set_mic_mute(self, value):
        value = self.need_bool("mic.mute", value)
        source = self.need_source()
        rc, _ = self.sys.run(["wpctl", "set-mute", str(source["id"]), "1" if value else "0"])
        if rc != 0:
            raise Reject("rejected", "wpctl refused the mute change")
        return self.read_node(source, "microphone mute")[1]

    def set_mic_boost(self, value):
        value = self.need_number("mic.boost", value, 100, BOOST_MAX)
        source = self.need_source()
        rc, _ = self.sys.run(["wpctl", "set-volume", "-l", f"{BOOST_MAX / 100:.2f}",
                              str(source["id"]), f"{value / 100:.4f}"])
        if rc != 0:
            raise Reject("rejected", "wpctl refused the microphone boost")
        return round(self.read_node(source, "microphone volume")[0] * 100)

    def set_monitor(self, value):
        value = self.need_bool("monitor.enabled", value)
        card = self.require_nodes()["card"]
        self.amixer_set(card, MONITOR_SWITCH, "on" if value else "off")
        return self.read_monitor(card)

    def setter(self, key):
        return {
            "output.volume": self.set_output_volume,
            "output.mute": self.set_output_mute,
            "mic.gain": self.set_mic_gain,
            "mic.mute": self.set_mic_mute,
            "mic.boost": self.set_mic_boost,
            "monitor.enabled": self.set_monitor,
        }.get(key)


def handle(device, message):
    op = message.get("op")
    if op == "hello":
        return {
            "ok": True,
            "name": MODULE_NAME,
            "version": MODULE_VERSION,
            "os": ["linux"],
            "arch": ["x86_64"],
            "requires": {"abi": 1},
        }
    if op == "enumerate":
        return {"devices": [device.descriptor()] if device.find_nodes() else []}
    if op in ("open", "read", "apply", "events"):
        if message.get("id") != DEVICE_ID:
            return fail("disconnected", f"unknown device {message.get('id')!r}")
    if op == "open":
        device.require_nodes()
        return {"ok": True, "id": DEVICE_ID}
    if op == "read":
        return {"state": device.read_state(), "sensors": []}
    if op == "apply":
        key = message.get("key")
        action = device.setter(key) if isinstance(key, str) else None
        if action is None:
            return fail("unsupported", f"unknown or read-only setting {key!r}")
        actual = action(message.get("value"))
        return {"actual": actual, "state": device.read_state()}
    if op == "events":
        return {"timeout": True}
    if op == "shutdown":
        return {"ok": True}
    return fail("protocol", f"unknown op {op!r}")


def respond(device, message):
    """`handle` with every failure turned into a protocol error object."""
    try:
        return handle(device, message)
    except Reject as error:
        return fail(error.code, error.message)
    except Exception as error:  # a bug must not desynchronise the host
        print(f"rode-usb: internal error: {error!r}", file=sys.stderr)
        return fail("protocol", "internal error")


def emit(value):
    sys.stdout.write(json.dumps(value, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    device = RodeMic(System())
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("request must be an object")
        except ValueError as error:
            emit(fail("protocol", f"malformed request: {error}"))
            continue
        emit(respond(device, message))
        if message.get("op") == "shutdown":
            return


if __name__ == "__main__":
    main()
