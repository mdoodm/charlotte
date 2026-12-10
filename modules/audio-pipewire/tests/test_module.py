"""Tests for modules/audio-pipewire/module.py against a scripted fake system.

No hardware, PipeWire or ALSA needed:  python3 -m unittest discover -s modules/audio-pipewire/tests
"""

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MODULE_PATH = os.path.join(os.path.dirname(HERE), "module.py")
spec = importlib.util.spec_from_file_location("audio_pipewire", MODULE_PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

KRAKEN = "alsa_output.usb-Razer_Razer_Kraken_V4_X_000000000001-00.analog-stereo"
OTHER = "alsa_output.usb-RODE_NT-USB_Mini-00.analog-stereo"


class FakeSystem:
    """Models just enough of wpctl, amixer, pw-dump, pw-cli and a child process."""

    def __init__(self):
        self.present = True
        self.volume = 0.57
        self.muted = False
        self.source_volume = 1.0
        self.quantize_volume = None
        self.mixer = {
            "Mic Capture Volume": ["7680", "7680"],
            "Mic Capture Switch": ["on"],
            "Sidetone Playback Volume": ["0"],
            "Sidetone Playback Switch": ["on"],
        }
        self.default = KRAKEN
        self.eq_running = False
        self.eq_gains = {i: 0.0 for i in range(1, 7)}
        self.files = {}
        self.calls = []
        self.killed = []
        self.start_fails = False
        self.kraken_name = KRAKEN
        self.missing_pipewire = False
        self.extra_procs = {}

    # nodes: 118 Kraken, 119 other sink, 200 eq
    def ids(self):
        return {118: self.kraken_name, 119: OTHER, 200: mod.EQ_NODE}

    def run(self, argv, timeout=4.0):
        self.calls.append(list(argv))
        cmd = argv[0]
        if cmd == "pw-dump":
            return 0, json.dumps(self.dump())
        if cmd == "wpctl":
            return self.wpctl(argv[1:])
        if cmd == "amixer":
            return self.amixer(argv[1:])
        if cmd == "pw-cli":
            return self.pw_cli(argv[1:])
        return 127, ""

    def dump(self):
        nodes = [
            {
                "id": 119,
                "type": "PipeWire:Interface:Node",
                "info": {"props": {"media.class": "Audio/Sink", "node.name": OTHER,
                                   "alsa.components": "USB0d8c:0001", "alsa.card": 2}},
            }
        ]
        if self.present:
            nodes.append(
                {
                    "id": 118,
                    "type": "PipeWire:Interface:Node",
                    "info": {"props": {"media.class": "Audio/Sink", "node.name": self.kraken_name,
                                       "alsa.components": "USB1532:056d", "alsa.card": 3}},
                }
            )
        if self.present:
            nodes.append(
                {
                    "id": 120,
                    "type": "PipeWire:Interface:Node",
                    "info": {"props": {"media.class": "Audio/Source", "alsa.card": 3}},
                }
            )
        if self.eq_running:
            flat = []
            for i, (_l, _k, freq, _q) in enumerate(mod.BANDS, start=1):
                flat += [f"eq{i}:Freq", freq, f"eq{i}:Gain", self.eq_gains[i]]
            nodes.append(
                {
                    "id": 200,
                    "type": "PipeWire:Interface:Node",
                    "info": {"props": {"node.name": mod.EQ_NODE, "media.class": "Audio/Sink"},
                             "params": {"Props": [{"volume": 1.0}, {"params": flat}]}},
                }
            )
        return nodes

    def wpctl(self, args):
        if args[0] == "get-volume" and args[1] == "120":
            return 0, f"Volume: {self.source_volume:.2f}\n"
        if args[0] == "set-volume" and args[1] == "-l":
            assert args[3] == "120", args
            self.source_volume = float(args[4])
            return 0, ""
        if args[0] == "get-volume":
            return 0, f"Volume: {self.volume:.2f}" + (" [MUTED]" if self.muted else "") + "\n"
        if args[0] == "set-volume":
            value = float(args[2])
            self.volume = self.quantize_volume(value) if self.quantize_volume else value
            return 0, ""
        if args[0] == "set-mute":
            self.muted = args[2] == "1"
            return 0, ""
        if args[0] == "inspect":
            return 0, f'id 1, type PipeWire:Interface:Node\n  * node.name = "{self.default}"\n'
        if args[0] == "set-default":
            self.default = self.ids()[int(args[1])]
            return 0, ""
        if args[0] == "clear-default":
            # WirePlumber then picks a default by its own priority rules.
            assert int(args[1]) == 200, "must name the EQ node so only the sink default is cleared"
            self.default = OTHER
            return 0, ""
        return 1, ""

    def amixer(self, args):
        assert args[:2] == ["-c", "3"], args
        rest = [a for a in args[2:] if a != "-q"]
        name = rest[1][len("name="):]
        if rest[0] == "cget":
            return 0, f"numid=1,iface=MIXER,name='{name}'\n  ; type=X\n  : values={','.join(self.mixer[name])}\n"
        if rest[0] == "cset":
            self.mixer[name] = rest[2].split(",")
            return 0, ""
        return 1, ""

    def pw_cli(self, args):
        assert args[0] == "set-param" and args[2] == "Props"
        for index, gain in re.findall(r'"eq(\d+):Gain" (-?[0-9.]+)', args[3]):
            self.eq_gains[int(index)] = float(gain)
        return 0, ""

    def spawn(self, argv, log_path):
        self.calls.append(list(argv))
        if self.missing_pipewire:
            raise FileNotFoundError("pipewire")
        assert argv[0] == "pipewire" and argv[1] == "-c"
        self.files["spawned_conf"] = self.files[argv[2]]
        self.eq_running = not self.start_fails
        return 4242

    def cmdline(self, pid):
        if pid in self.extra_procs:
            return self.extra_procs[pid]
        if pid == 4242 and self.eq_running:
            return ["pipewire", "-c", f"/run/test/{mod.EQ_CONF_NAME}"]
        return None

    def list_pids(self):
        return sorted([1, 100, *self.extra_procs, *([4242] if self.eq_running else [])])

    def kill(self, pid, sig):
        self.killed.append((pid, sig))
        self.eq_running = False

    def reap(self, pid):
        pass

    def sleep(self, seconds):
        pass

    def state_dir(self):
        return "/run/test"

    def read_text(self, path):
        return self.files.get(path)

    def write_text(self, path, text):
        self.files[path] = text

    def remove(self, path):
        self.files.pop(path, None)


def make():
    fake = FakeSystem()
    return fake, mod.KrakenAudio(fake)


def apply(device, key, value):
    return mod.handle(device, {"op": "apply", "id": mod.DEVICE_ID, "key": key, "value": value})


class Descriptor(unittest.TestCase):
    def test_enumerate_reports_a_headset(self):
        _fake, device = make()
        info = mod.handle(device, {"op": "enumerate"})["devices"][0]
        self.assertEqual(info["class"], "headset")
        self.assertEqual(info["pid"], 0x056D)
        self.assertEqual(info["model"], "Kraken V4 X")
        self.assertEqual(info["unit_id"], "audio-000000000001")

    def test_no_dead_controls(self):
        _fake, device = make()
        info = mod.handle(device, {"op": "enumerate"})["devices"][0]
        paneled = [key for panel in info["panels"] for key in panel["settings"]]
        self.assertEqual(sorted(paneled), sorted(info["settings"]))
        for key in info["settings"]:
            self.assertIsNotNone(device.setter(key), key)

    def test_absent_headset_enumerates_nothing(self):
        fake, device = make()
        fake.present = False
        self.assertEqual(mod.handle(device, {"op": "enumerate"}), {"devices": []})
        self.assertEqual(apply_error(device, "output.volume", 10), "disconnected")
        with self.assertRaises(mod.Reject) as caught:
            mod.handle(device, {"op": "read", "id": mod.DEVICE_ID})
        self.assertEqual(caught.exception.code, "disconnected")


def apply_error(device, key, value):
    """The error code an apply produces, whether returned or raised."""
    try:
        reply = mod.handle(device, {"op": "apply", "id": mod.DEVICE_ID, "key": key, "value": value})
    except mod.Reject as error:
        return error.code
    return reply["error"]["code"]


class Reads(unittest.TestCase):
    def test_state_is_read_from_the_system(self):
        fake, device = make()
        fake.muted = True
        state = mod.handle(device, {"op": "read", "id": mod.DEVICE_ID})["state"]
        self.assertEqual(state["output.volume"], 57)
        self.assertTrue(state["output.mute"])
        self.assertEqual(state["mic.volume"], 100)
        self.assertFalse(state["mic.mute"])
        self.assertTrue(state["sidetone.enabled"])
        self.assertEqual(state["sidetone.volume"], 0)
        self.assertFalse(state["eq.enabled"])
        self.assertNotIn("eq.band.1", state)


class OutputAndMic(unittest.TestCase):
    def test_volume_is_written_and_read_back(self):
        fake, device = make()
        result = apply(device, "output.volume", 40)
        self.assertEqual(result["actual"], 40)
        self.assertIn(["wpctl", "set-volume", "118", "0.4000"], fake.calls)

    def test_actual_differs_when_the_device_quantises(self):
        fake, device = make()
        fake.quantize_volume = lambda v: round(v - 0.01, 2)
        result = apply(device, "output.volume", 40)
        self.assertEqual(result["actual"], 39)
        self.assertEqual(result["state"]["output.volume"], 39)

    def test_mute_round_trip(self):
        fake, device = make()
        self.assertTrue(apply(device, "output.mute", True)["actual"])
        self.assertTrue(fake.muted)
        self.assertFalse(apply(device, "output.mute", False)["actual"])

    def test_bad_values_are_rejected_not_clamped(self):
        fake, device = make()
        for key, value in [("output.volume", 101), ("output.volume", -1), ("output.volume", "x"),
                           ("output.volume", True), ("output.mute", 1), ("mic.volume", 150),
                           ("sidetone.volume", 43), ("sidetone.volume", 1.5), ("mic.mute", "yes")]:
            self.assertEqual(apply_error(device, key, value), "rejected", (key, value))
        self.assertEqual(fake.volume, 0.57)

    def test_unknown_key_and_device(self):
        _fake, device = make()
        self.assertEqual(apply_error(device, "nope", 1), "unsupported")
        self.assertEqual(apply_error(device, "eq.band.7", 1), "unsupported")
        reply = mod.handle(device, {"op": "read", "id": "other"})
        self.assertEqual(reply["error"]["code"], "disconnected")

    def test_mic_volume_maps_to_the_hardware_range(self):
        fake, device = make()
        self.assertEqual(apply(device, "mic.volume", 50)["actual"], 50)
        self.assertEqual(fake.mixer["Mic Capture Volume"], ["3840", "3840"])
        apply(device, "mic.volume", 0)
        self.assertEqual(fake.mixer["Mic Capture Volume"], ["0", "0"])

    def test_mic_boost_sets_source_volume_above_unity(self):
        fake, device = make()
        self.assertEqual(apply(device, "mic.boost", 500)["actual"], 500)
        self.assertEqual(fake.source_volume, 5.0)
        self.assertIn(["wpctl", "set-volume", "-l", "5.00", "120", "5.0000"], fake.calls)
        self.assertEqual(apply(device, "mic.boost", 100)["actual"], 100)

    def test_mic_boost_out_of_range_is_rejected(self):
        fake, device = make()
        for value in (99, 501, "x", True):
            self.assertEqual(apply_error(device, "mic.boost", value), "rejected", value)
        self.assertEqual(fake.source_volume, 1.0)

    def test_mic_mute_is_the_inverse_of_the_capture_switch(self):
        fake, device = make()
        self.assertTrue(apply(device, "mic.mute", True)["actual"])
        self.assertEqual(fake.mixer["Mic Capture Switch"], ["off"])
        self.assertFalse(apply(device, "mic.mute", False)["actual"])
        self.assertEqual(fake.mixer["Mic Capture Switch"], ["on"])

    def test_sidetone(self):
        fake, device = make()
        self.assertEqual(apply(device, "sidetone.volume", 20)["actual"], 20)
        self.assertFalse(apply(device, "sidetone.enabled", False)["actual"])
        self.assertEqual(fake.mixer["Sidetone Playback Switch"], ["off"])


class Equaliser(unittest.TestCase):
    def enable(self):
        fake, device = make()
        self.assertTrue(apply(device, "eq.enabled", True)["actual"])
        return fake, device

    def test_controls_need_the_eq_running(self):
        _fake, device = make()
        for key, value in [("eq.preset", "flat"), ("eq.band.1", 1), ("eq.route", True)]:
            self.assertEqual(apply_error(device, key, value), "disabled", key)

    def test_start_writes_a_config_targeting_only_the_kraken(self):
        fake, _device = self.enable()
        conf = fake.files["spawned_conf"]
        self.assertIn(f'target.object = "{KRAKEN}"', conf)
        self.assertIn("bq_lowshelf", conf)
        self.assertIn("bq_highshelf", conf)
        self.assertEqual(conf.count("label = bq_peaking"), 4)
        self.assertNotIn(OTHER, conf)
        self.assertEqual(fake.default, KRAKEN, "starting the EQ must not move the default")

    def test_start_failure_is_reported_and_cleaned_up(self):
        fake, device = make()
        fake.start_fails = True
        self.assertEqual(apply_error(device, "eq.enabled", True), "busy")
        self.assertNotIn(f"/run/test/{mod.EQ_PID_NAME}", fake.files)

    def test_band_gain_is_applied_and_read_back(self):
        fake, device = self.enable()
        result = apply(device, "eq.band.3", 4.5)
        self.assertEqual(result["actual"], 4.5)
        self.assertEqual(fake.eq_gains[3], 4.5)
        self.assertEqual(result["state"]["eq.band.3"], 4.5)
        self.assertEqual(result["state"]["eq.preset"], "custom")
        self.assertEqual(apply_error(device, "eq.band.3", 12.5), "rejected")
        self.assertEqual(apply_error(device, "eq.band.3", -12.5), "rejected")
        self.assertEqual(fake.eq_gains[3], 4.5)

    def test_presets(self):
        fake, device = self.enable()
        self.assertEqual(apply(device, "eq.preset", "bass_boost")["actual"], "bass_boost")
        self.assertEqual([fake.eq_gains[i] for i in range(1, 7)], [6, 4, 0, 0, 0, 0])
        self.assertEqual(apply(device, "eq.preset", "flat")["actual"], "flat")
        self.assertEqual(apply_error(device, "eq.preset", "loud"), "rejected")
        # `custom` is reported after a band edit but is not a selectable no-op.
        edited = apply(device, "eq.band.1", 1)
        self.assertEqual(edited["state"]["eq.preset"], "custom")
        self.assertEqual(apply_error(device, "eq.preset", "custom"), "rejected")
        self.assertEqual(fake.eq_gains[1], 1.0, "refusing custom must not change gains")
        info = mod.handle(device, {"op": "enumerate"})["devices"][0]
        offered = [option["value"] for option in info["settings"]["eq.preset"]["options"]]
        self.assertEqual(offered, list(mod.PRESETS))
        self.assertNotIn("custom", offered)

    def test_every_preset_is_within_range_and_distinct(self):
        seen = set()
        for name, gains in mod.PRESETS.items():
            self.assertEqual(len(gains), len(mod.BANDS))
            self.assertTrue(all(mod.GAIN_MIN <= g <= mod.GAIN_MAX for g in gains), name)
            seen.add(tuple(gains))
        self.assertEqual(len(seen), len(mod.PRESETS))

    def test_route_moves_the_default_and_puts_it_back(self):
        fake, device = self.enable()
        fake.default = OTHER  # the user's previous default was something else
        self.assertTrue(apply(device, "eq.route", True)["actual"])
        self.assertEqual(fake.default, mod.EQ_NODE)
        self.assertFalse(apply(device, "eq.route", False)["actual"])
        self.assertEqual(fake.default, OTHER)

    def test_disabling_while_routed_restores_the_default_and_kills_the_process(self):
        fake, device = self.enable()
        apply(device, "eq.route", True)
        self.assertFalse(apply(device, "eq.enabled", False)["actual"])
        self.assertEqual(fake.default, KRAKEN)
        self.assertIn((4242, mod.signal.SIGTERM), fake.killed)
        self.assertNotIn(f"/run/test/{mod.EQ_PID_NAME}", fake.files)
        state = mod.handle(device, {"op": "read", "id": mod.DEVICE_ID})["state"]
        self.assertFalse(state["eq.enabled"])
        self.assertFalse(state["eq.route"])

    def test_enabling_twice_does_not_spawn_twice(self):
        fake, device = self.enable()
        apply(device, "eq.enabled", True)
        self.assertEqual([c for c in fake.calls if c[0] == "pipewire"].__len__(), 1)

    def test_a_new_module_instance_adopts_the_running_eq(self):
        fake, _device = self.enable()
        fresh = mod.KrakenAudio(fake)
        state = mod.handle(fresh, {"op": "read", "id": mod.DEVICE_ID})["state"]
        self.assertTrue(state["eq.enabled"])
        self.assertFalse(apply(fresh, "eq.enabled", False)["actual"])
        self.assertIn((4242, mod.signal.SIGTERM), fake.killed)


class RouteSafety(unittest.TestCase):
    """Finding 1: `eq.route` off must never hijack the default sink."""

    def enable(self):
        fake, device = make()
        apply(device, "eq.enabled", True)
        return fake, device

    def set_defaults(self, fake):
        return [c for c in fake.calls if c[:2] in (["wpctl", "set-default"], ["wpctl", "clear-default"])]

    def test_route_off_when_not_routed_touches_nothing(self):
        fake, device = self.enable()
        fake.default = OTHER  # the user is listening on their speakers
        fake.calls.clear()
        result = apply(device, "eq.route", False)
        self.assertFalse(result["actual"])
        self.assertEqual(fake.default, OTHER)
        self.assertEqual(self.set_defaults(fake), [])

    def test_route_off_never_falls_back_to_the_kraken(self):
        fake, device = self.enable()
        fake.default = OTHER
        apply(device, "eq.route", True)
        fake.files.pop(f"/run/test/{mod.EQ_PREVIOUS_DEFAULT_NAME}")  # previous default lost
        fake.calls.clear()
        self.assertFalse(apply(device, "eq.route", False)["actual"])
        self.assertNotIn(["wpctl", "set-default", "118"], fake.calls)
        self.assertIn(["wpctl", "clear-default", "200"], fake.calls)
        self.assertNotEqual(fake.default, KRAKEN)

    def test_previous_default_survives_a_module_restart(self):
        fake, device = self.enable()
        fake.default = OTHER
        apply(device, "eq.route", True)
        self.assertEqual(fake.default, mod.EQ_NODE)
        fresh = mod.KrakenAudio(fake)  # module process restarted while routed
        self.assertFalse(apply(fresh, "eq.route", False)["actual"])
        self.assertEqual(fake.default, OTHER)
        self.assertNotIn(f"/run/test/{mod.EQ_PREVIOUS_DEFAULT_NAME}", fake.files)

    def test_disable_after_restart_restores_the_original_sink(self):
        fake, device = self.enable()
        fake.default = OTHER
        apply(device, "eq.route", True)
        fresh = mod.KrakenAudio(fake)
        apply(fresh, "eq.enabled", False)
        self.assertEqual(fake.default, OTHER)


class StateDir(unittest.TestCase):
    """Finding 2: the state directory must be private and ours."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.uid = os.getuid()

    def path(self, *parts):
        return os.path.join(self.tmp.name, *parts)

    def test_runtime_dir_is_used_and_created_private(self):
        got = mod.state_dir_for(self.tmp.name, self.uid)
        self.assertEqual(got, self.path("charlotte-audio"))
        self.assertEqual(stat.S_IMODE(os.lstat(got).st_mode), 0o700)
        self.assertEqual(mod.state_dir_for(self.tmp.name, self.uid), got)  # idempotent

    def test_open_permissions_are_refused(self):
        os.mkdir(self.path("charlotte-audio"), 0o755)
        os.chmod(self.path("charlotte-audio"), 0o755)
        with self.assertRaises(mod.Reject):
            mod.state_dir_for(self.tmp.name, self.uid)

    def test_symlink_is_refused(self):
        os.mkdir(self.path("elsewhere"), 0o700)
        os.symlink(self.path("elsewhere"), self.path("charlotte-audio"))
        with self.assertRaises(mod.Reject):
            mod.state_dir_for(self.tmp.name, self.uid)

    def test_directory_owned_by_someone_else_is_refused(self):
        os.mkdir(self.path("charlotte-audio"), 0o700)
        with self.assertRaises(mod.Reject) as caught:
            mod.state_dir_for(self.tmp.name, self.uid + 1)
        self.assertIn("another user", caught.exception.message)

    def test_tmp_fallback_is_per_uid_and_private(self):
        got = mod.state_dir_for(None, self.uid, tmp_root=self.tmp.name)
        self.assertEqual(got, self.path(f"charlotte-audio-{self.uid}"))
        self.assertEqual(stat.S_IMODE(os.lstat(got).st_mode), 0o700)

    def test_precreated_tmp_fallback_is_refused(self):
        attacker = self.path(f"charlotte-audio-{self.uid}")
        os.mkdir(attacker)
        os.chmod(attacker, 0o777)
        with self.assertRaises(mod.Reject):
            mod.state_dir_for(None, self.uid, tmp_root=self.tmp.name)

    def test_symlinked_tmp_fallback_is_refused(self):
        os.mkdir(self.path("target"), 0o700)
        os.symlink(self.path("target"), self.path(f"charlotte-audio-{self.uid}"))
        with self.assertRaises(mod.Reject):
            mod.state_dir_for(None, self.uid, tmp_root=self.tmp.name)

    def test_relative_runtime_dir_is_not_trusted(self):
        got = mod.state_dir_for("relative/dir", self.uid, tmp_root=self.tmp.name)
        self.assertEqual(got, self.path(f"charlotte-audio-{self.uid}"))

    def test_files_are_not_opened_through_symlinks(self):
        system = mod.System()
        secret = self.path("secret")
        with open(secret, "w") as handle:
            handle.write("keep")
        link = self.path("conf")
        os.symlink(secret, link)
        with self.assertRaises(OSError):
            system.write_text(link, "overwritten")
        self.assertIsNone(system.read_text(link))
        with self.assertRaises(OSError):
            system.spawn(["true"], link)
        with open(secret) as handle:
            self.assertEqual(handle.read(), "keep")

    def test_written_files_are_private(self):
        system = mod.System()
        target = self.path("file")
        system.write_text(target, "x")
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)


class SinkNameWhitelist(unittest.TestCase):
    """Finding 3: a hostile node name must never reach the generated config."""

    def test_normal_names_pass(self):
        for name in (KRAKEN, "alsa_output.usb-X_Y-00.analog-stereo", "a-b_c.d9"):
            self.assertTrue(mod.SAFE_NODE_NAME.fullmatch(name), name)

    def test_names_that_could_break_out_of_the_config_are_refused(self):
        _fake, device = make()
        for name in ('x" } evil = { a = "', "has space", "new\nline", "brace{", "", 'q"', "semi;colon", "$(id)"):
            with self.assertRaises(mod.Reject, msg=repr(name)) as caught:
                device.eq_config(name, [0] * 6)
            self.assertEqual(caught.exception.code, "rejected")

    def test_start_refuses_a_hostile_sink_without_writing_or_spawning(self):
        fake, device = make()
        fake.kraken_name = 'evil" } context.exec = [ { path = "/bin/sh" } ] x = "'
        self.assertEqual(apply_error(device, "eq.enabled", True), "rejected")
        self.assertFalse([c for c in fake.calls if c[0] == "pipewire"])
        self.assertNotIn(f"/run/test/{mod.EQ_CONF_NAME}", fake.files)


class ProcessIdentity(unittest.TestCase):
    """Finding 4: only our own pipewire process may be signalled."""

    CONF = f"/run/test/{mod.EQ_CONF_NAME}"

    def test_lookalike_processes_are_not_ours(self):
        fake, device = make()
        for argv in (["vim", self.CONF], ["pipewire"], ["pipewire", "-c", "/other/" + mod.EQ_CONF_NAME],
                     ["pipewire", "--config", self.CONF], ["sh", "-c", f"pipewire -c {self.CONF}"],
                     ["pipewire", self.CONF, "-c"], [], None):
            fake.extra_procs[777] = argv
            self.assertFalse(device.is_eq_process(777), argv)

    def test_the_real_command_line_matches(self):
        fake, device = make()
        for argv in (["pipewire", "-c", self.CONF], ["/usr/bin/pipewire", "-c", self.CONF]):
            fake.extra_procs[777] = argv
            self.assertTrue(device.is_eq_process(777), argv)

    def test_a_reused_pid_is_never_killed(self):
        fake, device = make()
        apply(device, "eq.enabled", True)
        fake.files[f"/run/test/{mod.EQ_PID_NAME}"] = "999\n"  # stale pid, now an editor
        fake.extra_procs[999] = ["vim", self.CONF]
        self.assertEqual(device.eq_pid(), 4242)  # found the real one by scanning
        apply(device, "eq.enabled", False)
        self.assertNotIn(999, [pid for pid, _sig in fake.killed])
        self.assertIn((4242, mod.signal.SIGTERM), fake.killed)

    def test_a_lost_pid_file_does_not_strand_the_equaliser(self):
        fake, device = make()
        apply(device, "eq.enabled", True)
        fake.files.pop(f"/run/test/{mod.EQ_PID_NAME}")
        self.assertFalse(apply(device, "eq.enabled", False)["actual"])
        self.assertIn((4242, mod.signal.SIGTERM), fake.killed)

    def test_nothing_running_means_nothing_killed(self):
        fake, device = make()
        fake.extra_procs[999] = ["vim", self.CONF]
        fake.files[f"/run/test/{mod.EQ_PID_NAME}"] = "999\n"
        self.assertIsNone(device.eq_pid())
        apply(device, "eq.enabled", False)
        self.assertEqual(fake.killed, [])

    def test_missing_pipewire_binary_is_a_clear_typed_error(self):
        fake, device = make()
        fake.missing_pipewire = True
        self.assertEqual(apply_error(device, "eq.enabled", True), "unsupported")
        self.assertNotIn(f"/run/test/{mod.EQ_PID_NAME}", fake.files)
        self.assertNotIn(f"/run/test/{mod.EQ_CONF_NAME}", fake.files)


class Protocol(unittest.TestCase):
    def run_module(self, lines):
        done = subprocess.run(
            [sys.executable, "-I", MODULE_PATH],
            input="\n".join(lines) + "\n",
            capture_output=True,
            text=True,
            timeout=10,
        )
        return [json.loads(line) for line in done.stdout.splitlines()]

    def test_hello_malformed_and_shutdown(self):
        replies = self.run_module(
            ['{"v":1,"op":"hello","core":"0.1.0","abi":1}', "not json", '{"op":"bogus"}', '{"op":"shutdown"}']
        )
        self.assertTrue(replies[0]["ok"])
        self.assertEqual(replies[0]["requires"], {"abi": 1})
        self.assertEqual(replies[1]["error"]["code"], "protocol")
        self.assertEqual(replies[2]["error"]["code"], "protocol")
        self.assertEqual(replies[3], {"ok": True})


if __name__ == "__main__":
    unittest.main()
