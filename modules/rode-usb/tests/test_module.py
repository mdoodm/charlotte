"""Tests for modules/rode-usb/module.py against a scripted fake system.

No hardware, PipeWire or ALSA needed:  python3 -m unittest discover -s modules/rode-usb/tests
"""

import importlib.util
import json
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MODULE_PATH = os.path.join(os.path.dirname(HERE), "module.py")
spec = importlib.util.spec_from_file_location("rode_usb", MODULE_PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

SINK = "alsa_output.usb-R__DE_Microphones_R__DE_NT-USB_Mini_0A1B2C3D-00.analog-stereo"
SOURCE = "alsa_input.usb-R__DE_Microphones_R__DE_NT-USB_Mini_0A1B2C3D-00.mono-fallback"
STREAM0 = """RØDE Microphones RØDE NT-USB Mini at usb-0000:02:00.0-3, full speed : USB Audio

Playback:
  Status: Stop
  Rates: 48000
Capture:
  Status: Stop
  Rates: 48000
"""


class FakeSystem:
    """Models just enough of wpctl, amixer, pw-dump and sysfs, with values
    captured from a real NT-USB Mini."""

    def __init__(self):
        self.present = True
        self.card = 2
        self.gain = 40
        self.monitor = "off"
        self.sink_volume = 0.36
        self.sink_muted = False
        self.source_muted = False
        self.refuse_amixer = False
        self.quantize_gain = None
        self.calls = []
        self.files = {
            "/sys/bus/usb/devices/1-3/idVendor": "19f7\n",
            "/sys/bus/usb/devices/1-3/idProduct": "0015\n",
            "/sys/bus/usb/devices/1-3/serial": "0A1B2C3D\n",
            "/sys/bus/usb/devices/1-3/bcdDevice": "0236\n",
            "/sys/bus/usb/devices/1-4/idVendor": "1532\n",
            "/sys/bus/usb/devices/1-4/idProduct": "056d\n",
            "/sys/bus/usb/devices/1-4/serial": "OTHER\n",
            "/proc/asound/card2/stream0": STREAM0,
        }

    def read_text(self, path):
        return self.files.get(path)

    def listdir(self, path):
        if path == mod.USB_ROOT:
            return ["1-3", "1-4"]
        return []

    def run(self, argv, timeout=4.0):
        self.calls.append(list(argv))
        cmd = argv[0]
        if cmd == "pw-dump":
            return 0, json.dumps(self.dump())
        if cmd == "wpctl":
            return self.wpctl(argv[1:])
        if cmd == "amixer":
            return self.amixer(argv[1:])
        return 127, ""

    def dump(self):
        nodes = [
            {"id": 61, "type": "PipeWire:Interface:Node",
             "info": {"props": {"media.class": "Audio/Sink", "node.name": "alsa_output.other",
                                "alsa.components": "USB1532:056d", "alsa.card": 3}}},
        ]
        if self.present:
            nodes += [
                {"id": 55, "type": "PipeWire:Interface:Node",
                 "info": {"props": {"media.class": "Audio/Sink", "node.name": SINK,
                                    "alsa.components": "USB19f7:0015", "alsa.card": self.card}}},
                {"id": 56, "type": "PipeWire:Interface:Node",
                 "info": {"props": {"media.class": "Audio/Source", "node.name": SOURCE,
                                    "alsa.components": "USB19f7:0015", "alsa.card": self.card}}},
            ]
        return nodes

    def wpctl(self, args):
        if args[0] == "get-volume":
            if args[1] == "55":
                return 0, f"Volume: {self.sink_volume:.2f}" + (" [MUTED]" if self.sink_muted else "") + "\n"
            if args[1] == "56":
                return 0, f"Volume: {getattr(self, 'source_volume', 1.0):.2f}" + (" [MUTED]" if self.source_muted else "") + "\n"
            return 1, ""
        if args[0] == "set-volume" and args[1] == "-l" and args[3] == "56":
            self.source_volume = float(args[4])
            return 0, ""
        if args[0] == "set-volume" and args[1] == "55":
            self.sink_volume = round(float(args[2]), 2)
            return 0, ""
        if args[0] == "set-mute":
            muted = args[2] == "1"
            if args[1] == "55":
                self.sink_muted = muted
            elif args[1] == "56":
                self.source_muted = muted
            else:
                return 1, ""
            return 0, ""
        return 1, ""

    def amixer(self, args):
        assert args[0] == "-c" and args[1] == str(self.card), args
        rest = args[2:]
        quiet = rest[0] == "-q"
        if quiet:
            rest = rest[1:]
        verb, name = rest[0], rest[1]
        if verb == "cget":
            if name == "name=Mic Capture Volume":
                return 0, f"numid=3\n  ; type=INTEGER\n  : values={self.gain}\n"
            if name == "name=Mic Playback Switch":
                return 0, f"numid=6\n  ; type=BOOLEAN\n  : values={self.monitor}\n"
            return 1, ""
        if verb == "cset":
            if self.refuse_amixer:
                return 1, ""
            if name == "name=Mic Capture Volume":
                value = int(rest[2])
                self.gain = self.quantize_gain if self.quantize_gain is not None else value
                return 0, ""
            if name == "name=Mic Playback Switch":
                self.monitor = rest[2]
                return 0, ""
        return 1, ""


def make():
    fake = FakeSystem()
    return fake, mod.RodeMic(fake)


class Discovery(unittest.TestCase):
    def test_finds_only_the_rode_nodes(self):
        fake, dev = make()
        nodes = dev.find_nodes()
        self.assertEqual(nodes["sink"]["id"], 55)
        self.assertEqual(nodes["source"]["id"], 56)
        self.assertEqual(nodes["card"], 2)

    def test_absent_device_enumerates_nothing(self):
        fake, dev = make()
        fake.present = False
        self.assertEqual(mod.respond(dev, {"op": "enumerate"}), {"devices": []})
        with self.assertRaises(mod.Reject) as ctx:
            dev.require_nodes()
        self.assertEqual(ctx.exception.code, "disconnected")

    def test_card_number_follows_the_device(self):
        fake, dev = make()
        fake.card = 5
        self.assertEqual(dev.find_nodes()["card"], 5)

    def test_non_numeric_card_is_refused(self):
        fake, dev = make()
        dump = fake.dump()
        for node in dump:
            node["info"]["props"]["alsa.card"] = "2; rm -rf /"
        self.assertIsNone(dev.find_nodes(dump))

    def test_descriptor(self):
        fake, dev = make()
        info = mod.respond(dev, {"op": "enumerate"})["devices"][0]
        # Only classes the app knows; an unknown one would show a keyboard icon.
        self.assertIn(
            info["class"], ("laptop", "keyboard", "mouse", "headset", "microphone")
        )
        self.assertEqual(info["class"], "microphone")
        self.assertEqual(info["pid"], 0x0015)
        self.assertEqual(info["unit_id"], "rode-0A1B2C3D")
        listed = {key for panel in info["panels"] for key in panel["settings"]}
        self.assertEqual(listed, set(info["settings"]))
        self.assertEqual(info["settings"]["mic.gain"]["max"], 40)

    def test_unsafe_serial_is_not_used_as_unit_id(self):
        fake, dev = make()
        fake.files["/sys/bus/usb/devices/1-3/serial"] = 'bad serial"; x\n'
        info = dev.descriptor()
        self.assertNotIn("unit_id", info)


class Reads(unittest.TestCase):
    def test_state(self):
        fake, dev = make()
        state = dev.read_state()
        self.assertEqual(state["mic.gain"], 40)
        self.assertIs(state["monitor.enabled"], False)
        self.assertIs(state["mic.mute"], False)
        self.assertEqual(state["output.volume"], 36)
        self.assertIs(state["output.mute"], False)
        self.assertEqual(state["device.serial"], "0A1B2C3D")
        self.assertEqual(state["device.revision"], "0236")
        self.assertEqual(state["device.rate"], "48 kHz")

    def test_parsers(self):
        self.assertEqual(mod.parse_wpctl_volume("Volume: 0.36 [MUTED]"), (0.36, True))
        self.assertIsNone(mod.parse_wpctl_volume("nonsense"))
        self.assertEqual(mod.parse_amixer_values("x\n  : values=7,7\n"), ["7", "7"])
        self.assertIsNone(mod.parse_amixer_values("nothing"))
        self.assertEqual(mod.parse_stream_rates("Rates: 44100, 48000\nRates: 48000"), [44100, 48000])


class Writes(unittest.TestCase):
    def apply(self, dev, key, value):
        return mod.respond(dev, {"op": "apply", "id": mod.DEVICE_ID, "key": key, "value": value})

    def test_gain_writes_and_reads_back(self):
        fake, dev = make()
        reply = self.apply(dev, "mic.gain", 25)
        self.assertEqual(reply["actual"], 25)
        self.assertEqual(fake.gain, 25)
        self.assertEqual(reply["state"]["mic.gain"], 25)

    def test_gain_reports_what_the_device_kept(self):
        fake, dev = make()
        fake.quantize_gain = 30
        self.assertEqual(self.apply(dev, "mic.gain", 25)["actual"], 30)

    def test_gain_bounds_and_types(self):
        fake, dev = make()
        for bad in (-1, 41, "20", True, None, [1]):
            reply = self.apply(dev, "mic.gain", bad)
            self.assertEqual(reply["error"]["code"], "rejected", bad)
        self.assertEqual(fake.gain, 40)
        self.assertFalse([c for c in fake.calls if c[0] == "amixer" and "cset" in c])

    def test_monitor_toggle(self):
        fake, dev = make()
        self.assertIs(self.apply(dev, "monitor.enabled", True)["actual"], True)
        self.assertEqual(fake.monitor, "on")
        self.assertIs(self.apply(dev, "monitor.enabled", False)["actual"], False)
        self.assertEqual(fake.monitor, "off")
        self.assertEqual(self.apply(dev, "monitor.enabled", 1)["error"]["code"], "rejected")

    def test_mic_boost_sets_source_volume_and_rejects_out_of_range(self):
        fake, device = make()
        self.assertEqual(self.apply(device, "mic.boost", 500)["actual"], 500)
        self.assertEqual(fake.source_volume, 5.0)
        self.assertIn(["wpctl", "set-volume", "-l", "5.00", "56", "5.0000"], fake.calls)
        for value in (99, 501, "x", True):
            self.assertEqual(self.apply(device, "mic.boost", value)["error"]["code"], "rejected", value)

    def test_mic_mute_uses_the_source_node(self):
        fake, dev = make()
        self.assertIs(self.apply(dev, "mic.mute", True)["actual"], True)
        self.assertTrue(fake.source_muted)
        self.assertFalse(fake.sink_muted)
        self.assertIs(self.apply(dev, "mic.mute", False)["actual"], False)

    def test_output_volume_and_mute_use_the_sink_node(self):
        fake, dev = make()
        self.assertEqual(self.apply(dev, "output.volume", 50)["actual"], 50)
        self.assertEqual(self.apply(dev, "output.volume", 101)["error"]["code"], "rejected")
        self.assertIs(self.apply(dev, "output.mute", True)["actual"], True)
        self.assertTrue(fake.sink_muted)
        self.assertFalse(fake.source_muted)

    def test_device_refusal_is_typed(self):
        fake, dev = make()
        fake.refuse_amixer = True
        self.assertEqual(self.apply(dev, "mic.gain", 10)["error"]["code"], "rejected")

    def test_unknown_and_read_only_keys_are_unsupported(self):
        fake, dev = make()
        for key in ("nope", "device.serial", "device.revision", "device.rate", 5):
            self.assertEqual(self.apply(dev, key, 1)["error"]["code"], "unsupported")

    def test_unknown_device_and_disconnect(self):
        fake, dev = make()
        reply = mod.respond(dev, {"op": "read", "id": "other"})
        self.assertEqual(reply["error"]["code"], "disconnected")
        fake.present = False
        reply = mod.respond(dev, {"op": "apply", "id": mod.DEVICE_ID, "key": "mic.gain", "value": 3})
        self.assertEqual(reply["error"]["code"], "disconnected")

    def test_only_argv_lists_and_no_shell_metacharacters(self):
        fake, dev = make()
        self.apply(dev, "mic.gain", 12)
        self.apply(dev, "monitor.enabled", True)
        self.apply(dev, "output.volume", 20)
        for call in fake.calls:
            self.assertIsInstance(call, list)
            for part in call:
                self.assertIsInstance(part, str)
                self.assertNotRegex(part, r"[;|&$`]")


class Protocol(unittest.TestCase):
    def test_handshake_and_shutdown(self):
        fake, dev = make()
        hello = mod.respond(dev, {"op": "hello"})
        self.assertTrue(hello["ok"])
        self.assertEqual(hello["requires"], {"abi": 1})
        self.assertEqual(mod.respond(dev, {"op": "events", "id": mod.DEVICE_ID}), {"timeout": True})
        self.assertEqual(mod.respond(dev, {"op": "shutdown"}), {"ok": True})
        self.assertEqual(mod.respond(dev, {"op": "bogus"})["error"]["code"], "protocol")


if __name__ == "__main__":
    unittest.main()
