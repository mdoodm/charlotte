#!/usr/bin/env python3
"""Charlotte module: Razer Kraken V4 X audio controls through PipeWire and ALSA.

Speaks module protocol v1 (docs/MODULE-PROTOCOL.md) over stdin/stdout using only
the Python standard library. Nothing but protocol lines goes to stdout.

What it controls, and how every value is read back:

* output volume / mute: `wpctl set-volume|set-mute`, read back with
  `wpctl get-volume`.
* microphone volume / mute and sidetone: the headset's own USB mixer controls
  through `amixer cset`, read back with `amixer cget`. WirePlumber creates no
  capture node for this headset (its card profile is output-only), so the ALSA
  mixer is the only honest path to the microphone gain.
* equaliser: a six-band PipeWire filter-chain (builtin `bq_*` biquads) run as a
  detached `pipewire -c <conf>` process. Gains change live with
  `pw-cli set-param ... Props` and are read back from the filter node's
  `Props.params` in `pw-dump`.

Nothing here touches another device. The system default sink changes only when
the user turns on `eq.route`, and `eq.route` off (or `eq.enabled` off) puts it
back.
"""

import json
import os
import re
import signal
import stat
import subprocess
import sys
import time

MODULE_NAME = "Audio (PipeWire)"
MODULE_VERSION = "0.1.0"

DEVICE_ID = "kraken-audio"
KRAKEN_PID = 0x056D
# `alsa.components` of the sink node reads "USB1532:056d" for this headset.
KRAKEN_COMPONENT = "usb1532:056d"

EQ_NODE = "charlotte_eq"
EQ_CONF_NAME = "charlotte-audio-eq.conf"
EQ_PID_NAME = "charlotte-audio-eq.pid"
EQ_LOG_NAME = "charlotte-audio-eq.log"
EQ_PREVIOUS_DEFAULT_NAME = "charlotte-audio-previous-default"

# (label, biquad, centre/corner Hz, Q)
BANDS = [
    ("80 Hz", "bq_lowshelf", 80.0, 0.7),
    ("250 Hz", "bq_peaking", 250.0, 1.0),
    ("1 kHz", "bq_peaking", 1000.0, 1.0),
    ("3 kHz", "bq_peaking", 3000.0, 1.0),
    ("6 kHz", "bq_peaking", 6000.0, 1.0),
    ("10 kHz", "bq_highshelf", 10000.0, 0.7),
]
GAIN_MIN = -12.0
GAIN_MAX = 12.0

PRESETS = {
    "flat": [0, 0, 0, 0, 0, 0],
    "bass_boost": [6, 4, 0, 0, 0, 0],
    "treble_boost": [0, 0, 0, 2, 4, 6],
    "vocal": [-2, -1, 1, 3, 2, 0],
    "v_shape": [5, 2, -2, -2, 2, 5],
}
PRESET_LABELS = {
    "flat": "Flat",
    "bass_boost": "Bass boost",
    "treble_boost": "Treble boost",
    "vocal": "Vocal",
    "v_shape": "V-shape",
}
# `eq.preset` reads back this value when the band gains match no preset (for
# example after a band slider is moved). It is state only and cannot be chosen.
CUSTOM_PRESET = "custom"

BOOST_MAX = 500  # software gain on the capture node, percent; 100 = off
MIC_VOLUME = "Mic Capture Volume"
MIC_SWITCH = "Mic Capture Switch"
SIDETONE_VOLUME = "Sidetone Playback Volume"
SIDETONE_SWITCH = "Sidetone Playback Switch"
MIC_RAW_MAX = 7680  # -30 dB .. 0 dB in 1/256 dB, read from the control's range
SIDETONE_MAX = 42  # -64 dB .. -22 dB in 1 dB steps


class Reject(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def fail(code, message):
    return {"error": {"code": code, "message": message}}


# Never follow a symlink when opening our own files.
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)

# PipeWire node names that may be written into the generated config. This is
# the set WirePlumber produces; anything else (quotes, braces, spaces) could
# break out of the quoted string in the config, so it is refused.
SAFE_NODE_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def require_private_dir(path, uid):
    """Create `path` (mode 0700) or accept it only if it is ours and private.

    Refuses a symlink, a non-directory, a directory owned by someone else, and
    one that group/others can touch, so another local user cannot pre-create
    the place the generated PipeWire config and log are written.
    """
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as error:
        raise Reject("disabled", f"cannot create the state directory {path}: {error}")
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise Reject("disabled", f"{path} is not a plain directory; refusing to use it")
    if info.st_uid != uid:
        raise Reject("disabled", f"{path} is owned by another user; refusing to use it")
    if info.st_mode & 0o077:
        raise Reject("disabled", f"{path} is accessible to other users (mode "
                                 f"{stat.S_IMODE(info.st_mode):o}); refusing to use it")
    return path


def state_dir_for(runtime_dir, uid, tmp_root="/tmp"):
    """Private per-user state directory.

    Prefers `$XDG_RUNTIME_DIR/charlotte-audio`. Without a runtime dir it falls
    back to a per-uid directory in /tmp that is only used if `require_private_dir`
    is satisfied.
    """
    if runtime_dir and os.path.isabs(runtime_dir):
        return require_private_dir(os.path.join(runtime_dir, "charlotte-audio"), uid)
    return require_private_dir(os.path.join(tmp_root, f"charlotte-audio-{uid}"), uid)


# ---------------------------------------------------------------------------
# System access. Everything that touches the machine goes through this class so
# the tests can replace it with a scripted fake.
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

    def spawn(self, argv, log_path):
        """Start a detached process. Raises FileNotFoundError when argv[0] is missing."""
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "ab") as log:
                fd = None
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
        finally:
            if fd is not None:
                os.close(fd)
        return proc.pid

    def cmdline(self, pid):
        """The process's argv as a list of strings, or None when it is gone."""
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                raw = handle.read()
        except OSError:
            return None
        parts = raw.split(b"\0")
        if parts and parts[-1] == b"":
            parts.pop()
        return [part.decode(errors="replace") for part in parts]

    def list_pids(self):
        try:
            return sorted(int(name) for name in os.listdir("/proc") if name.isdigit())
        except OSError:
            return []

    def kill(self, pid, sig):
        try:
            os.kill(pid, sig)
        except OSError:
            pass

    def reap(self, pid):
        # The spawned child is ours until it exits; reap it so it never lingers
        # as a zombie that still shows up in /proc.
        try:
            os.waitpid(pid, os.WNOHANG)
        except OSError:
            pass

    def sleep(self, seconds):
        time.sleep(seconds)

    def state_dir(self):
        return state_dir_for(os.environ.get("XDG_RUNTIME_DIR"), os.getuid())

    def read_text(self, path):
        try:
            fd = os.open(path, os.O_RDONLY | NOFOLLOW)
        except OSError:
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()

    def write_text(self, path, text):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)

    def remove(self, path):
        try:
            os.remove(path)
        except OSError:
            pass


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


def parse_inspect_node_name(text):
    match = re.search(r'node\.name\s*=\s*"([^"]*)"', text or "")
    return match.group(1) if match else None


def number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


# ---------------------------------------------------------------------------
# The device
# ---------------------------------------------------------------------------


class KrakenAudio:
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

    def find_sink(self, dump=None):
        for obj in dump if dump is not None else self.dump():
            if not str(obj.get("type", "")).endswith("Node"):
                continue
            props = obj.get("info", {}).get("props", {})
            if props.get("media.class") != "Audio/Sink":
                continue
            if KRAKEN_COMPONENT not in str(props.get("alsa.components", "")).lower():
                continue
            name = str(props.get("node.name", ""))
            match = re.search(r"Kraken_V4_X_([A-Za-z0-9]+)-", name)
            return {
                "id": obj["id"],
                "name": name,
                "card": props.get("alsa.card"),
                "serial": match.group(1) if match else None,
            }
        return None

    def find_source(self, card, dump=None):
        """Capture node of the same ALSA card as the sink, else None."""
        for obj in dump if dump is not None else self.dump():
            if not str(obj.get("type", "")).endswith("Node"):
                continue
            props = obj.get("info", {}).get("props", {})
            if props.get("media.class") != "Audio/Source":
                continue
            if str(props.get("alsa.card")) == str(card):
                return {"id": obj["id"]}
        return None

    def require_sink(self):
        sink = self.find_sink()
        if sink is None or sink["card"] is None:
            raise Reject("disconnected", "Razer Kraken V4 X audio device not found")
        return sink

    def find_eq(self, dump=None):
        """(node id, {band index: gain}) of the running EQ node, else None."""
        for obj in dump if dump is not None else self.dump():
            if not str(obj.get("type", "")).endswith("Node"):
                continue
            props = obj.get("info", {}).get("props", {})
            if props.get("node.name") != EQ_NODE:
                continue
            gains = {}
            for block in obj.get("info", {}).get("params", {}).get("Props", []):
                flat = block.get("params", []) if isinstance(block, dict) else []
                it = iter(flat)
                for key in it:
                    val = next(it, None)
                    match = re.fullmatch(r"eq(\d+):Gain", key) if isinstance(key, str) else None
                    if match and isinstance(val, (int, float)):
                        gains[int(match.group(1))] = round(float(val), 2)
            if len(gains) == len(BANDS):
                return obj["id"], gains
        return None

    # -- descriptor ---------------------------------------------------------

    def descriptor(self, sink):
        settings = {
            "output.volume": {
                "kind": "slider",
                "label": "Output volume",
                "unit": "%",
                "min": 0,
                "max": 100,
                "step": 1,
            },
            "output.mute": {"kind": "toggle", "label": "Mute output"},
            "mic.volume": {
                "kind": "slider",
                "label": "Microphone volume",
                "unit": "%",
                "min": 0,
                "max": 100,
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
            "sidetone.enabled": {"kind": "toggle", "label": "Sidetone (hear yourself)"},
            "sidetone.volume": {
                "kind": "slider",
                "label": "Sidetone level",
                "unit": "step",
                "min": 0,
                "max": SIDETONE_MAX,
                "step": 1,
            },
            "eq.enabled": {"kind": "toggle", "label": "Equaliser"},
            "eq.route": {"kind": "toggle", "label": "System audio through EQ"},
            "eq.preset": {
                "kind": "enum",
                "label": "Equaliser preset",
                "options": [
                    {"value": name, "label": PRESET_LABELS[name]} for name in PRESETS
                ],
            },
        }
        band_keys = []
        for index, (label, _kind, _freq, _q) in enumerate(BANDS, start=1):
            key = f"eq.band.{index}"
            band_keys.append(key)
            settings[key] = {
                "kind": "slider",
                "label": label,
                "unit": "dB",
                "min": GAIN_MIN,
                "max": GAIN_MAX,
                "step": 0.5,
            }
        panels = [
            {"id": "audio", "label": "Audio", "order": 0,
             "settings": ["output.volume", "output.mute"]},
            {"id": "microphone", "label": "Microphone", "order": 1,
             "settings": ["mic.volume", "mic.mute", "mic.boost", "sidetone.enabled", "sidetone.volume"]},
            {"id": "equaliser", "label": "Equaliser", "order": 2,
             "settings": ["eq.enabled", "eq.route", "eq.preset", *band_keys]},
        ]
        device = {
            "id": DEVICE_ID,
            "vendor": "Razer",
            "model": "Kraken V4 X",
            "class": "headset",
            "refresh_ms": 2500,
            "pid": KRAKEN_PID,
            "transport": "usb",
            "panels": panels,
            "settings": settings,
        }
        if sink["serial"]:
            device["unit_id"] = f"audio-{sink['serial']}"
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

    def read_volume(self, sink):
        rc, out = self.sys.run(["wpctl", "get-volume", str(sink["id"])])
        parsed = parse_wpctl_volume(out) if rc == 0 else None
        if parsed is None:
            raise Reject("busy", "wpctl could not read the output volume")
        return parsed

    def default_sink_name(self):
        rc, out = self.sys.run(["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"])
        return parse_inspect_node_name(out) if rc == 0 else None

    def read_mic(self, card):
        raw = [int(v) for v in self.amixer_get(card, MIC_VOLUME)]
        percent = round(sum(raw) / len(raw) * 100 / MIC_RAW_MAX)
        muted = self.amixer_get(card, MIC_SWITCH)[0] != "on"
        return percent, muted

    def read_boost(self, card, dump=None):
        source = self.find_source(card, dump)
        if source is None:
            return None
        rc, out = self.sys.run(["wpctl", "get-volume", str(source["id"])])
        parsed = parse_wpctl_volume(out) if rc == 0 else None
        return round(parsed[0] * 100) if parsed else None

    def read_sidetone(self, card):
        raw = [int(v) for v in self.amixer_get(card, SIDETONE_VOLUME)]
        enabled = self.amixer_get(card, SIDETONE_SWITCH)[0] == "on"
        return round(sum(raw) / len(raw)), enabled

    def preset_for(self, gains):
        for name, values in PRESETS.items():
            if all(abs(gains[i + 1] - values[i]) < 0.05 for i in range(len(BANDS))):
                return name
        return CUSTOM_PRESET

    def read_state(self):
        dump = self.dump()
        sink = self.find_sink(dump)
        if sink is None or sink["card"] is None:
            raise Reject("disconnected", "Razer Kraken V4 X audio device not found")
        volume, muted = self.read_volume(sink)
        mic_percent, mic_muted = self.read_mic(sink["card"])
        side_level, side_on = self.read_sidetone(sink["card"])
        boost = self.read_boost(sink["card"], dump)
        state = {
            "output.volume": round(volume * 100),
            "output.mute": muted,
            "mic.volume": mic_percent,
            "mic.mute": mic_muted,
            "sidetone.enabled": side_on,
            "sidetone.volume": side_level,
            "eq.enabled": False,
            "eq.route": False,
        }
        if boost is not None:
            state["mic.boost"] = boost
        eq = self.find_eq(dump)
        if eq is not None:
            _node, gains = eq
            state["eq.enabled"] = True
            state["eq.route"] = self.default_sink_name() == EQ_NODE
            state["eq.preset"] = self.preset_for(gains)
            for index in range(1, len(BANDS) + 1):
                state[f"eq.band.{index}"] = gains[index]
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

    def set_output_volume(self, value):
        value = self.need_number("output.volume", value, 0, 100)
        sink = self.require_sink()
        rc, _ = self.sys.run(["wpctl", "set-volume", str(sink["id"]), f"{value / 100:.4f}"])
        if rc != 0:
            raise Reject("rejected", "wpctl refused the volume")
        return round(self.read_volume(sink)[0] * 100)

    def set_output_mute(self, value):
        value = self.need_bool("output.mute", value)
        sink = self.require_sink()
        rc, _ = self.sys.run(["wpctl", "set-mute", str(sink["id"]), "1" if value else "0"])
        if rc != 0:
            raise Reject("rejected", "wpctl refused the mute change")
        return self.read_volume(sink)[1]

    def set_mic_volume(self, value):
        value = self.need_number("mic.volume", value, 0, 100)
        card = self.require_sink()["card"]
        raw = round(value * MIC_RAW_MAX / 100)
        self.amixer_set(card, MIC_VOLUME, f"{raw},{raw}")
        return self.read_mic(card)[0]

    def set_mic_boost(self, value):
        value = self.need_number("mic.boost", value, 100, BOOST_MAX)
        sink = self.require_sink()
        source = self.find_source(sink["card"])
        if source is None:
            raise Reject("disconnected", "Kraken microphone capture node not found")
        rc, _ = self.sys.run(["wpctl", "set-volume", "-l", f"{BOOST_MAX / 100:.2f}",
                              str(source["id"]), f"{value / 100:.4f}"])
        if rc != 0:
            raise Reject("rejected", "wpctl refused the microphone boost")
        read = self.read_boost(sink["card"])
        if read is None:
            raise Reject("rejected", "could not read the microphone boost back")
        return read

    def set_mic_mute(self, value):
        value = self.need_bool("mic.mute", value)
        card = self.require_sink()["card"]
        self.amixer_set(card, MIC_SWITCH, "off" if value else "on")
        return self.read_mic(card)[1]

    def set_sidetone_volume(self, value):
        value = self.need_number("sidetone.volume", value, 0, SIDETONE_MAX)
        if value != int(value):
            raise Reject("rejected", "sidetone.volume must be a whole step")
        card = self.require_sink()["card"]
        self.amixer_set(card, SIDETONE_VOLUME, f"{int(value)},{int(value)}")
        return self.read_sidetone(card)[0]

    def set_sidetone_enabled(self, value):
        value = self.need_bool("sidetone.enabled", value)
        card = self.require_sink()["card"]
        self.amixer_set(card, SIDETONE_SWITCH, "on" if value else "off")
        return self.read_sidetone(card)[1]

    # -- equaliser ----------------------------------------------------------

    def eq_paths(self):
        base = self.sys.state_dir()
        return (
            os.path.join(base, EQ_CONF_NAME),
            os.path.join(base, EQ_PID_NAME),
            os.path.join(base, EQ_LOG_NAME),
        )

    def is_eq_process(self, pid):
        """True only for `pipewire ... -c <our exact conf path>`.

        A bare substring match on the command line could signal an unrelated
        process after a pid is reused (an editor with the conf open, say).
        """
        argv = self.sys.cmdline(pid)
        if not argv or os.path.basename(argv[0]) != "pipewire":
            return False
        conf = self.eq_paths()[0]
        return any(flag == "-c" and path == conf for flag, path in zip(argv, argv[1:]))

    def eq_pid(self):
        """Pid of our equaliser process: from the pid file, else found in /proc."""
        _conf, pid_path, _log = self.eq_paths()
        text = self.sys.read_text(pid_path)
        try:
            pid = int(text.strip()) if text else None
        except ValueError:
            pid = None
        if pid is not None and self.is_eq_process(pid):
            return pid
        # The pid file is missing, stale or wrong. Without this the equaliser
        # could never be switched off again.
        own = os.getpid()
        for candidate in self.sys.list_pids():
            if candidate != own and self.is_eq_process(candidate):
                return candidate
        return None

    # -- previous default sink (kept on disk so a module restart can undo routing) --

    def previous_default_path(self):
        return os.path.join(self.sys.state_dir(), EQ_PREVIOUS_DEFAULT_NAME)

    def get_previous_default(self):
        text = self.sys.read_text(self.previous_default_path())
        name = text.strip() if text else ""
        return name if SAFE_NODE_NAME.fullmatch(name) else None

    def set_previous_default(self, name):
        path = self.previous_default_path()
        if name:
            self.sys.write_text(path, name + "\n")
        else:
            self.sys.remove(path)

    def eq_config(self, target, gains):
        if not SAFE_NODE_NAME.fullmatch(target or ""):
            raise Reject("rejected", f"refusing to write sink name {target!r} into the "
                                     "equaliser config: only letters, digits, '_', '.' and '-' are allowed")
        nodes = []
        links = []
        for index, (_label, kind, freq, q) in enumerate(BANDS, start=1):
            nodes.append(
                f'{{ type = builtin name = eq{index} label = {kind} '
                f'control = {{ Freq = {freq:.1f} Q = {q:.2f} Gain = {gains[index - 1]:.2f} }} }}'
            )
            if index > 1:
                links.append(f'{{ output = "eq{index - 1}:Out" input = "eq{index}:In" }}')
        return (
            "# Written by Charlotte (modules/audio-pipewire). Safe to delete.\n"
            "context.properties = { log.level = 0 }\n"
            "context.spa-libs = {\n"
            "  audio.convert.* = audioconvert/libspa-audioconvert\n"
            "  support.* = support/libspa-support\n"
            "}\n"
            "context.modules = [\n"
            "  { name = libpipewire-module-rt args = { } flags = [ ifexists nofail ] }\n"
            "  { name = libpipewire-module-protocol-native }\n"
            "  { name = libpipewire-module-client-node }\n"
            "  { name = libpipewire-module-adapter }\n"
            "  { name = libpipewire-module-filter-chain\n"
            "    args = {\n"
            '      node.description = "Charlotte EQ (Kraken V4 X)"\n'
            '      media.name = "Charlotte EQ"\n'
            "      filter.graph = {\n"
            f"        nodes = [ {' '.join(nodes)} ]\n"
            f"        links = [ {' '.join(links)} ]\n"
            f'        inputs = [ "eq1:In" ] outputs = [ "eq{len(BANDS)}:Out" ]\n'
            "      }\n"
            "      audio.channels = 2\n"
            "      audio.position = [ FL FR ]\n"
            f'      capture.props = {{ node.name = "{EQ_NODE}" media.class = Audio/Sink }}\n'
            f'      playback.props = {{ node.name = "{EQ_NODE}_out" node.passive = true '
            f'target.object = "{target}" }}\n'
            "    }\n"
            "  }\n"
            "]\n"
        )

    def wait_for(self, check, seconds, step=0.2):
        result = check()
        for _ in range(int(seconds / step)):
            if result:
                return result
            self.sys.sleep(step)
            result = check()
        return result

    def start_eq(self):
        sink = self.require_sink()
        if self.find_eq() is not None:
            return
        conf, pid_path, log = self.eq_paths()
        # eq_config validates the sink name before anything is written.
        self.sys.write_text(conf, self.eq_config(sink["name"], PRESETS["flat"]))
        try:
            pid = self.sys.spawn(["pipewire", "-c", conf], log)
        except FileNotFoundError:
            self.sys.remove(conf)
            raise Reject("unsupported", "the 'pipewire' program was not found on this "
                                        "system, so the equaliser cannot start")
        except OSError as error:
            self.sys.remove(conf)
            raise Reject("busy", f"could not start the equaliser: {error}")
        self.sys.write_text(pid_path, f"{pid}\n")
        if not self.wait_for(self.find_eq, 3.2):
            self.sys.kill(pid, signal.SIGTERM)
            self.sys.reap(pid)
            self.sys.remove(pid_path)
            raise Reject("busy", f"the equaliser did not start; see {log}")

    def restore_default(self):
        """Undo `eq.route`. Does nothing unless the equaliser is the current default.

        Goes back to the sink that was the default before routing (remembered on
        disk). If that is unknown or gone it clears the sink default so WirePlumber
        picks its own, and never makes the headset the default on its own.
        """
        eq = self.find_eq()
        if self.default_sink_name() != EQ_NODE or eq is None:
            self.set_previous_default(None)
            return
        target = self.get_previous_default()
        node_id = None
        if target:
            for obj in self.dump():
                props = obj.get("info", {}).get("props", {})
                if (str(obj.get("type", "")).endswith("Node")
                        and props.get("node.name") == target
                        and props.get("media.class") == "Audio/Sink"):
                    node_id = obj["id"]
        if node_id is not None:
            self.sys.run(["wpctl", "set-default", str(node_id)])
        else:
            # Naming the equaliser's id clears only the audio-sink default.
            self.sys.run(["wpctl", "clear-default", str(eq[0])])
        self.set_previous_default(None)

    def stop_eq(self):
        self.restore_default()
        pid = self.eq_pid()
        if pid is not None:
            self.sys.kill(pid, signal.SIGTERM)
            if not self.wait_for(lambda: self.find_eq() is None, 2.0):
                self.sys.kill(pid, signal.SIGKILL)
            self.sys.reap(pid)
        _conf, pid_path, _log = self.eq_paths()
        self.sys.remove(pid_path)

    def set_eq_enabled(self, value):
        value = self.need_bool("eq.enabled", value)
        if value:
            self.start_eq()
        else:
            self.stop_eq()
        return self.find_eq() is not None

    def need_eq(self):
        eq = self.find_eq()
        if eq is None:
            raise Reject("disabled", "turn the equaliser on first")
        return eq

    def write_gains(self, node_id, wanted):
        """Push {band index: gain} to the running node and return what it reports."""
        pairs = " ".join(f'"eq{i}:Gain" {g:.2f}' for i, g in sorted(wanted.items()))
        rc, _ = self.sys.run(
            ["pw-cli", "set-param", str(node_id), "Props", f"{{ params = [ {pairs} ] }}"]
        )
        if rc != 0:
            raise Reject("rejected", "pw-cli refused the equaliser change")

        def settled():
            eq = self.find_eq()
            if eq is None:
                return None
            gains = eq[1]
            if all(abs(gains[i] - g) < 0.05 for i, g in wanted.items()):
                return gains
            return None

        gains = self.wait_for(settled, 1.5, step=0.1)
        if gains:
            return gains
        eq = self.find_eq()
        if eq is None:
            raise Reject("disconnected", "the equaliser stopped")
        return eq[1]

    def set_eq_preset(self, value):
        if value == CUSTOM_PRESET:
            raise Reject("rejected", "'custom' is reported when you move a band; "
                                     "it cannot be chosen as a preset")
        if not isinstance(value, str) or value not in PRESETS:
            raise Reject("rejected", "unknown equaliser preset")
        node_id, _gains = self.need_eq()
        wanted = {i + 1: float(g) for i, g in enumerate(PRESETS[value])}
        return self.preset_for(self.write_gains(node_id, wanted))

    def set_eq_band(self, index, value):
        key = f"eq.band.{index}"
        value = self.need_number(key, value, GAIN_MIN, GAIN_MAX)
        node_id, _gains = self.need_eq()
        return self.write_gains(node_id, {index: float(value)})[index]

    def set_eq_route(self, value):
        value = self.need_bool("eq.route", value)
        self.require_sink()
        eq = self.need_eq()
        if value:
            current = self.default_sink_name()
            if current != EQ_NODE:
                self.set_previous_default(current)
                self.sys.run(["wpctl", "set-default", str(eq[0])])
        else:
            self.restore_default()
        return self.default_sink_name() == EQ_NODE

    # -- dispatch -----------------------------------------------------------

    def setter(self, key):
        fixed = {
            "output.volume": self.set_output_volume,
            "output.mute": self.set_output_mute,
            "mic.volume": self.set_mic_volume,
            "mic.mute": self.set_mic_mute,
            "mic.boost": self.set_mic_boost,
            "sidetone.enabled": self.set_sidetone_enabled,
            "sidetone.volume": self.set_sidetone_volume,
            "eq.enabled": self.set_eq_enabled,
            "eq.route": self.set_eq_route,
            "eq.preset": self.set_eq_preset,
        }
        if key in fixed:
            return fixed[key]
        match = re.fullmatch(r"eq\.band\.(\d+)", key)
        if match and 1 <= int(match.group(1)) <= len(BANDS):
            index = int(match.group(1))
            return lambda value: self.set_eq_band(index, value)
        return None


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
        sink = device.find_sink()
        return {"devices": [device.descriptor(sink)] if sink else []}
    if op in ("open", "read", "apply", "events"):
        if message.get("id") != DEVICE_ID:
            return fail("disconnected", f"unknown device {message.get('id')!r}")
    if op == "open":
        device.require_sink()
        return {"ok": True, "id": DEVICE_ID}
    if op == "read":
        return {"state": device.read_state(), "sensors": []}
    if op == "apply":
        key = message.get("key")
        action = device.setter(key) if isinstance(key, str) else None
        if action is None:
            return fail("unsupported", f"unknown setting {key!r}")
        actual = action(message.get("value"))
        return {"actual": actual, "state": device.read_state()}
    if op == "events":
        device.sys.sleep(min(max(int(message.get("timeout_ms", 0) or 0), 0), 250) / 1000.0)
        return {"timeout": True}
    if op == "shutdown":
        return {"ok": True}
    return fail("protocol", f"unknown op {op!r}")


def emit(value):
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main():
    device = KrakenAudio(System())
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
        try:
            response = handle(device, message)
        except Reject as error:
            response = fail(error.code, error.message)
        except Exception as error:  # a bug must not desynchronise the host
            print(f"audio-pipewire: internal error: {error!r}", file=sys.stderr)
            response = fail("protocol", "internal error")
        emit(response)
        if message.get("op") == "shutdown":
            return


if __name__ == "__main__":
    main()
