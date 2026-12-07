#!/usr/bin/env python3
"""
AudioGuard — Automated macOS Anti-Crackle Helper (User LaunchAgent, no sudo)

Designed for MacBookPro14,2 running macOS Tahoe via OCLP (legacy AppleHDA / CS8409):
  1. Globally matches Built-in Output & Built-in Input at 48,000 Hz (eliminates
     continuous 48 -> 44.1 kHz real-time software resampling in coreaudiod).
  2. Hooks IOKit sleep/wake events (kIOMessageSystemHasPoweredOn) to re-sync device
     listeners and perform a clean 44.1 -> 48 kHz pipeline flush on idle Built-in
     Output after AppleHDAController's post-wake reset (the user-space equivalent
     of toggling sample rate in Audio MIDI Setup, requiring no sudo).
  3. Subscribes to CoreAudio's native kAudioDeviceProcessorOverload callback to detect
     dropped IO cycles in real time, log system telemetry (CPU load, coreaudiod CPU,
     Low Power Mode, top processes), and automatically flush the hardware stream if an
     overload storm occurs (>= 3 overloads in 15s, 60s cooldown).
  4. Automatically enters hands-off bypass mode whenever a DAW (e.g., GarageBand) is
     running, Hog Mode is active, or an external USB audio device (e.g., Rocksmith USB
     Guitar Adapter, HyperX SoloCast) is connected/active.

Note on CoreAudio buffer frame size:
  In macOS CoreAudio HAL, kAudioDevicePropertyBufferFrameSize is per-client-process
  (the hardware runs at the minimum requested by active audio apps), so a background
  helper cannot force a larger buffer onto other apps like Safari or Firefox. AudioGuard
  therefore focuses on what genuinely works system-wide without sudo: global sample-rate
  alignment, post-wake & overload-storm pipeline resets, and real-time overload telemetry.
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import signal
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from typing import Deque, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
TARGET_SAMPLE_RATE = 48000.0
FLUSH_BOUNCE_RATE = 44100.0
FLUSH_SETTLE_SEC = 0.18

OVERLOAD_STORM_COUNT = 3
OVERLOAD_STORM_WINDOW_SEC = 15.0
OVERLOAD_FLUSH_COOLDOWN_SEC = 60.0

MONITOR_INTERVAL_SEC = 15.0
WAKE_SETTLE_DELAY_SEC = 1.8
WRITE_MIN_INTERVAL_SEC = 4.0

# Low-latency apps that trigger automatic hands-off bypass
BYPASS_APP_NAMES = (
    "GarageBand",
    "Logic Pro",
    "Ableton Live",
    "REAPER",
    "MainStage",
    "Audacity",
    "Guitar Rig",
    "AmpliTube",
    "Rocksmith",
)

# USB audio devices whose presence (or being default/active) triggers bypass
BYPASS_USB_KEYWORDS = (
    "rocksmith",
    "solocast",
    "scarlett",
    "focusrite",
    "steinberg",
    "audient",
    "behringer",
    "motu",
    "universal audio",
    "presonus",
)

APP_SUPPORT_DIR = os.path.expanduser("~/Library/Application Support/AudioGuard")
STATE_PATH = os.path.join(APP_SUPPORT_DIR, "state.json")
LOG_PATH = os.path.expanduser("~/Library/Logs/audio-guard.log")
MAX_LOG_BYTES = 2 * 1024 * 1024


# ---------------------------------------------------------------------------
# Constants & FourCC helpers
# ---------------------------------------------------------------------------
def fcc(s: str) -> int:
    return struct.unpack(">I", s.encode("ascii"))[0]


kAudioObjectSystemObject = 1

kAudioObjectPropertyScopeGlobal = fcc("glob")
kAudioObjectPropertyScopeInput = fcc("inpt")
kAudioObjectPropertyScopeOutput = fcc("outp")

kAudioHardwarePropertyDevices = fcc("dev#")
kAudioHardwarePropertyDefaultInputDevice = fcc("dIn ")
kAudioHardwarePropertyDefaultOutputDevice = fcc("dOut")
kAudioHardwarePropertyRunLoop = fcc("rnlp")

kAudioDevicePropertyDeviceNameCFString = fcc("lnam")
kAudioDevicePropertyDeviceUID = fcc("uid ")
kAudioDevicePropertyTransportType = fcc("tran")
kAudioDevicePropertyNominalSampleRate = fcc("nsrt")
kAudioDevicePropertyAvailableNominalSampleRates = fcc("nsr#")
kAudioDevicePropertyBufferFrameSize = fcc("fsiz")
kAudioDevicePropertyLatency = fcc("ltnc")
kAudioDevicePropertySafetyOffset = fcc("saft")
kAudioDevicePropertyDeviceIsRunningSomewhere = fcc("gone")
kAudioDevicePropertyHogMode = fcc("oink")
kAudioDeviceProcessorOverload = fcc("over")
kAudioDevicePropertyStreams = fcc("stm#")

kAudioDeviceTransportTypeBuiltIn = fcc("bltn")
kAudioDeviceTransportTypeUSB = fcc("usb ")

# IOKit power messages
kIOMessageCanSystemSleep = 0xE0000270
kIOMessageSystemWillSleep = 0xE0000280
kIOMessageSystemHasPoweredOn = 0xE0000300

kCFStringEncodingUTF8 = 0x08000100

# ---------------------------------------------------------------------------
# Framework bindings
# ---------------------------------------------------------------------------
ca = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")


class AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


PROP_LISTENER_CB = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    ctypes.c_void_p,
)

POWER_CB = ctypes.CFUNCTYPE(
    None,
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.c_void_p,
)

# CoreAudio prototypes
ca.AudioObjectHasProperty.argtypes = [ctypes.c_uint32, ctypes.POINTER(AudioObjectPropertyAddress)]
ca.AudioObjectHasProperty.restype = ctypes.c_ubyte

ca.AudioObjectGetPropertyDataSize.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32),
]
ca.AudioObjectGetPropertyDataSize.restype = ctypes.c_int32

ca.AudioObjectGetPropertyData.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32),
    ctypes.c_void_p,
]
ca.AudioObjectGetPropertyData.restype = ctypes.c_int32

ca.AudioObjectSetPropertyData.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_void_p,
]
ca.AudioObjectSetPropertyData.restype = ctypes.c_int32

ca.AudioObjectAddPropertyListener.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    PROP_LISTENER_CB,
    ctypes.c_void_p,
]
ca.AudioObjectAddPropertyListener.restype = ctypes.c_int32

ca.AudioObjectRemovePropertyListener.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    PROP_LISTENER_CB,
    ctypes.c_void_p,
]
ca.AudioObjectRemovePropertyListener.restype = ctypes.c_int32

# CoreFoundation prototypes
cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
cf.CFStringGetCString.restype = ctypes.c_bool
cf.CFRelease.argtypes = [ctypes.c_void_p]
cf.CFRelease.restype = None
cf.CFRunLoopGetCurrent.argtypes = []
cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
cf.CFRunLoopAddSource.restype = None
cf.CFRunLoopRun.argtypes = []
cf.CFRunLoopRun.restype = None
kCFRunLoopDefaultMode = ctypes.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode")

# IOKit prototypes
iokit.IORegisterForSystemPower.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
    POWER_CB,
    ctypes.POINTER(ctypes.c_uint32),
]
iokit.IORegisterForSystemPower.restype = ctypes.c_uint32
iokit.IONotificationPortGetRunLoopSource.argtypes = [ctypes.c_void_p]
iokit.IONotificationPortGetRunLoopSource.restype = ctypes.c_void_p
iokit.IOAllowPowerChange.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
iokit.IOAllowPowerChange.restype = ctypes.c_int32

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
_log_lock = threading.Lock()


def rotate_log_if_needed() -> None:
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > MAX_LOG_BYTES:
            old = LOG_PATH + ".1"
            if os.path.exists(old):
                os.remove(old)
            os.rename(LOG_PATH, old)
    except OSError:
        pass


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _log_lock:
        print(f"[{ts}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# CoreAudio Helpers
# ---------------------------------------------------------------------------
def configure_hal_runloop() -> None:
    """Tell CoreAudio HAL to deliver notifications on its own internal thread."""
    addr = AudioObjectPropertyAddress(
        kAudioHardwarePropertyRunLoop, kAudioObjectPropertyScopeGlobal, 0
    )
    null_rl = ctypes.c_void_p(0)
    ca.AudioObjectSetPropertyData(
        kAudioObjectSystemObject,
        ctypes.byref(addr),
        0,
        None,
        ctypes.sizeof(null_rl),
        ctypes.byref(null_rl),
    )


def get_u32(obj_id: int, selector: int, scope: int = kAudioObjectPropertyScopeGlobal) -> Optional[int]:
    addr = AudioObjectPropertyAddress(selector, scope, 0)
    val = ctypes.c_uint32(0)
    sz = ctypes.c_uint32(ctypes.sizeof(val))
    err = ca.AudioObjectGetPropertyData(obj_id, ctypes.byref(addr), 0, None, ctypes.byref(sz), ctypes.byref(val))
    return val.value if err == 0 else None


def get_i32(obj_id: int, selector: int, scope: int = kAudioObjectPropertyScopeGlobal) -> Optional[int]:
    addr = AudioObjectPropertyAddress(selector, scope, 0)
    val = ctypes.c_int32(-1)
    sz = ctypes.c_uint32(ctypes.sizeof(val))
    err = ca.AudioObjectGetPropertyData(obj_id, ctypes.byref(addr), 0, None, ctypes.byref(sz), ctypes.byref(val))
    return val.value if err == 0 else None


def get_f64(obj_id: int, selector: int, scope: int = kAudioObjectPropertyScopeGlobal) -> Optional[float]:
    addr = AudioObjectPropertyAddress(selector, scope, 0)
    val = ctypes.c_double(0.0)
    sz = ctypes.c_uint32(ctypes.sizeof(val))
    err = ca.AudioObjectGetPropertyData(obj_id, ctypes.byref(addr), 0, None, ctypes.byref(sz), ctypes.byref(val))
    return val.value if err == 0 else None


def set_f64(obj_id: int, selector: int, value: float, scope: int = kAudioObjectPropertyScopeGlobal) -> int:
    addr = AudioObjectPropertyAddress(selector, scope, 0)
    val = ctypes.c_double(value)
    return ca.AudioObjectSetPropertyData(
        obj_id, ctypes.byref(addr), 0, None, ctypes.sizeof(val), ctypes.byref(val)
    )


def get_cfstr(obj_id: int, selector: int, scope: int = kAudioObjectPropertyScopeGlobal) -> Optional[str]:
    addr = AudioObjectPropertyAddress(selector, scope, 0)
    val = ctypes.c_void_p(0)
    sz = ctypes.c_uint32(ctypes.sizeof(val))
    err = ca.AudioObjectGetPropertyData(obj_id, ctypes.byref(addr), 0, None, ctypes.byref(sz), ctypes.byref(val))
    if err != 0 or not val.value:
        return None
    buf = ctypes.create_string_buffer(512)
    ok = cf.CFStringGetCString(val, buf, len(buf), kCFStringEncodingUTF8)
    cf.CFRelease(val)
    return buf.value.decode("utf-8", errors="replace") if ok else None


def has_streams(dev_id: int, scope: int) -> bool:
    addr = AudioObjectPropertyAddress(kAudioDevicePropertyStreams, scope, 0)
    sz = ctypes.c_uint32(0)
    err = ca.AudioObjectGetPropertyDataSize(dev_id, ctypes.byref(addr), 0, None, ctypes.byref(sz))
    return err == 0 and sz.value > 0


def list_audio_devices() -> List[int]:
    addr = AudioObjectPropertyAddress(kAudioHardwarePropertyDevices, kAudioObjectPropertyScopeGlobal, 0)
    sz = ctypes.c_uint32(0)
    if ca.AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, ctypes.byref(addr), 0, None, ctypes.byref(sz)) != 0:
        return []
    count = sz.value // 4
    if count <= 0:
        return []
    arr = (ctypes.c_uint32 * count)()
    if ca.AudioObjectGetPropertyData(kAudioObjectSystemObject, ctypes.byref(addr), 0, None, ctypes.byref(sz), arr) != 0:
        return []
    return list(arr)


def get_available_sample_rates(dev_id: int) -> List[Tuple[float, float]]:
    addr = AudioObjectPropertyAddress(
        kAudioDevicePropertyAvailableNominalSampleRates, kAudioObjectPropertyScopeGlobal, 0
    )
    sz = ctypes.c_uint32(0)
    if ca.AudioObjectGetPropertyDataSize(dev_id, ctypes.byref(addr), 0, None, ctypes.byref(sz)) != 0 or sz.value == 0:
        return []
    n = sz.value // 16
    arr = (ctypes.c_double * (n * 2))()
    if ca.AudioObjectGetPropertyData(dev_id, ctypes.byref(addr), 0, None, ctypes.byref(sz), arr) != 0:
        return []
    return [(arr[2 * i], arr[2 * i + 1]) for i in range(n)]


def supports_sample_rate(dev_id: int, rate: float) -> bool:
    for lo, hi in get_available_sample_rates(dev_id):
        if lo - 0.5 <= rate <= hi + 0.5:
            return True
    return False


def transport_str(tran: Optional[int]) -> str:
    if tran is None:
        return "????"
    try:
        return struct.pack(">I", tran).decode("ascii")
    except Exception:
        return hex(tran)


# ---------------------------------------------------------------------------
# System Telemetry Helpers
# ---------------------------------------------------------------------------
def get_load_avg_1m() -> float:
    try:
        return os.getloadavg()[0]
    except OSError:
        return 0.0


def get_coreaudiod_cpu() -> float:
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-Ao", "pcpu,comm"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
        for line in out.splitlines():
            if "/usr/sbin/coreaudiod" in line:
                parts = line.strip().split(None, 1)
                if parts:
                    return float(parts[0])
    except Exception:
        pass
    return 0.0


def get_running_bypass_apps() -> List[str]:
    found: List[str] = []
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-Ao", "comm"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
        lines = [ln.strip() for ln in out.splitlines()]
        for app in BYPASS_APP_NAMES:
            needle = f"/{app}.app/"
            alt = f"/{app}"
            if any(needle in ln or ln.endswith(alt) for ln in lines):
                found.append(app)
    except Exception:
        pass
    return found


def get_top_cpu_summary(limit: int = 4) -> str:
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-Ao", "pcpu,comm", "-r"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
        items = []
        for line in out.splitlines()[1 : limit + 4]:
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                cpu, comm = parts
                name = os.path.basename(comm)
                if name in ("ps", "Python", "python3"):
                    continue
                items.append(f"{name}:{cpu}%")
                if len(items) >= limit:
                    break
        return ", ".join(items)
    except Exception:
        return "n/a"


def get_low_power_mode() -> Optional[int]:
    try:
        out = subprocess.check_output(
            ["/usr/bin/pmset", "-g"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
        for line in out.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0] == "lowpowermode":
                return int(parts[1])
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# AudioGuard Controller
# ---------------------------------------------------------------------------
class AudioGuard:
    def __init__(self) -> None:
        self.events: "queue.Queue[Tuple[str, Optional[int]]]" = queue.Queue()
        self._lock = threading.Lock()
        self._device_listeners: Dict[int, List[AudioObjectPropertyAddress]] = {}
        self._system_listeners: List[AudioObjectPropertyAddress] = []

        self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.overload_count = 0
        self.wake_flush_count = 0
        self.overload_flush_count = 0
        self.last_overload_at: Optional[str] = None
        self.last_flush_at: Optional[str] = None
        self.bypass_active = False
        self.bypass_reason = ""

        self._recent_overloads: Deque[float] = deque()
        self._last_overload_flush_ts = 0.0
        self._last_write_ts: Dict[Tuple[int, int], float] = {}
        self._suppress_rate_events_until = 0.0
        self._wake_gen = 0
        self._last_wake_ts = 0.0

        # Keep ctypes callback alive for process lifetime
        self._hal_cb = PROP_LISTENER_CB(self._on_hal_property_changed)

    def _save_state(self) -> None:
        try:
            os.makedirs(APP_SUPPORT_DIR, exist_ok=True)
            data = {
                "pid": os.getpid(),
                "started_at": self.started_at,
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "target_sample_rate": TARGET_SAMPLE_RATE,
                "bypass_active": self.bypass_active,
                "bypass_reason": self.bypass_reason,
                "overload_count": self.overload_count,
                "last_overload_at": self.last_overload_at,
                "wake_flush_count": self.wake_flush_count,
                "overload_flush_count": self.overload_flush_count,
                "last_flush_at": self.last_flush_at,
            }
            tmp = STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, STATE_PATH)
        except OSError:
            pass

    def _on_hal_property_changed(
        self,
        obj_id: int,
        num_addresses: int,
        addresses_ptr,
        _client_data,
    ) -> int:
        # Must remain ultra-fast & non-blocking (runs on CoreAudio HAL thread)
        try:
            for i in range(num_addresses):
                sel = addresses_ptr[i].mSelector
                if sel == kAudioDeviceProcessorOverload:
                    self.events.put_nowait(("overload", obj_id))
                elif sel == kAudioHardwarePropertyDevices:
                    self.events.put_nowait(("devices_changed", None))
                elif sel in (
                    kAudioHardwarePropertyDefaultOutputDevice,
                    kAudioHardwarePropertyDefaultInputDevice,
                ):
                    self.events.put_nowait(("default_changed", None))
                elif sel == kAudioDevicePropertyNominalSampleRate:
                    if time.monotonic() >= self._suppress_rate_events_until:
                        self.events.put_nowait(("rate_changed", obj_id))
        except Exception:
            pass
        return 0

    def install_system_listeners(self) -> None:
        for sel in (
            kAudioHardwarePropertyDevices,
            kAudioHardwarePropertyDefaultOutputDevice,
            kAudioHardwarePropertyDefaultInputDevice,
        ):
            addr = AudioObjectPropertyAddress(sel, kAudioObjectPropertyScopeGlobal, 0)
            err = ca.AudioObjectAddPropertyListener(
                kAudioObjectSystemObject, ctypes.byref(addr), self._hal_cb, None
            )
            if err == 0:
                self._system_listeners.append(addr)

    def refresh_device_listeners(self) -> None:
        current_devs = set(list_audio_devices())
        for dev_id in list(self._device_listeners.keys()):
            if dev_id not in current_devs:
                for addr in self._device_listeners.pop(dev_id, []):
                    ca.AudioObjectRemovePropertyListener(dev_id, ctypes.byref(addr), self._hal_cb, None)

        default_out = get_u32(kAudioObjectSystemObject, kAudioHardwarePropertyDefaultOutputDevice)
        for dev_id in current_devs:
            if dev_id in self._device_listeners:
                continue
            tran = get_u32(dev_id, kAudioDevicePropertyTransportType)
            if tran != kAudioDeviceTransportTypeBuiltIn and dev_id != default_out:
                continue
            addrs = [
                AudioObjectPropertyAddress(kAudioDeviceProcessorOverload, kAudioObjectPropertyScopeGlobal, 0),
                AudioObjectPropertyAddress(kAudioDevicePropertyNominalSampleRate, kAudioObjectPropertyScopeGlobal, 0),
            ]
            installed = []
            for addr in addrs:
                if ca.AudioObjectHasProperty(dev_id, ctypes.byref(addr)):
                    err = ca.AudioObjectAddPropertyListener(dev_id, ctypes.byref(addr), self._hal_cb, None)
                    if err == 0:
                        installed.append(addr)
            self._device_listeners[dev_id] = installed

    def _inspect_devices(self) -> Tuple[List[dict], Optional[int], Optional[int]]:
        default_out = get_u32(kAudioObjectSystemObject, kAudioHardwarePropertyDefaultOutputDevice)
        default_in = get_u32(kAudioObjectSystemObject, kAudioHardwarePropertyDefaultInputDevice)
        infos = []
        for d in list_audio_devices():
            name = get_cfstr(d, kAudioDevicePropertyDeviceNameCFString) or f"Device {d}"
            uid = get_cfstr(d, kAudioDevicePropertyDeviceUID) or ""
            tran = get_u32(d, kAudioDevicePropertyTransportType)
            sr = get_f64(d, kAudioDevicePropertyNominalSampleRate)
            has_out = has_streams(d, kAudioObjectPropertyScopeOutput)
            has_in = has_streams(d, kAudioObjectPropertyScopeInput)
            lat_out = get_u32(d, kAudioDevicePropertyLatency, kAudioObjectPropertyScopeOutput) if has_out else None
            safe_out = get_u32(d, kAudioDevicePropertySafetyOffset, kAudioObjectPropertyScopeOutput) if has_out else None
            hog = get_i32(d, kAudioDevicePropertyHogMode)
            running = get_u32(d, kAudioDevicePropertyDeviceIsRunningSomewhere)
            infos.append(
                {
                    "id": d,
                    "name": name,
                    "uid": uid,
                    "transport": tran,
                    "transport_str": transport_str(tran),
                    "sample_rate": sr,
                    "has_out": has_out,
                    "has_in": has_in,
                    "lat_out": lat_out,
                    "safe_out": safe_out,
                    "hog_pid": hog,
                    "running": bool(running),
                    "is_default_out": d == default_out,
                    "is_default_in": d == default_in,
                }
            )
        return infos, default_out, default_in

    def check_bypass(self, infos: List[dict]) -> Tuple[bool, str]:
        apps = get_running_bypass_apps()
        if apps:
            return True, f"app active ({', '.join(apps)})"

        for info in infos:
            name_l = info["name"].lower()
            uid_l = info["uid"].lower()
            is_usb = info["transport"] == kAudioDeviceTransportTypeUSB or "usbaudio" in uid_l
            if is_usb:
                if info["is_default_out"] or info["is_default_in"] or info["running"]:
                    return True, f"USB audio active ({info['name']})"
                if any(k in name_l or k in uid_l for k in BYPASS_USB_KEYWORDS):
                    return True, f"USB audio connected ({info['name']})"

        for info in infos:
            if info["is_default_out"] and info["hog_pid"] is not None and info["hog_pid"] != -1:
                return True, f"hog mode held by pid {info['hog_pid']}"

        return False, ""

    def _can_write(self, dev_id: int, selector: int, force: bool = False) -> bool:
        if force:
            return True
        now = time.monotonic()
        return (now - self._last_write_ts.get((dev_id, selector), 0.0)) >= WRITE_MIN_INTERVAL_SEC

    def _apply_sample_rate(self, info: dict, target_rate: float, force: bool = False) -> bool:
        dev_id = info["id"]
        cur = info["sample_rate"]
        if cur is not None and abs(cur - target_rate) < 1.0:
            return False
        if not supports_sample_rate(dev_id, target_rate):
            return False
        if not self._can_write(dev_id, kAudioDevicePropertyNominalSampleRate, force=force):
            return False
        self._suppress_rate_events_until = time.monotonic() + 1.0
        err = set_f64(dev_id, kAudioDevicePropertyNominalSampleRate, target_rate)
        self._last_write_ts[(dev_id, kAudioDevicePropertyNominalSampleRate)] = time.monotonic()
        if err == 0:
            log(f"SampleRate [{info['name']}]: {cur or 0:.0f} Hz -> {target_rate:.0f} Hz")
            return True
        log(f"WARN: Failed setting sample rate {target_rate:.0f} Hz on {info['name']} (err={err})")
        return False

    def flush_builtin_output(self, reason: str, allow_while_running: bool = False) -> bool:
        """Cleanly bounce Built-in Output sample rate (44.1 -> 48 kHz) to reset IOAudioEngine pipeline."""
        infos, _, _ = self._inspect_devices()
        target = next(
            (i for i in infos if i["transport"] == kAudioDeviceTransportTypeBuiltIn and i["has_out"]),
            None,
        )
        if not target:
            return False
        if target["running"] and not allow_while_running:
            log(f"Pipeline flush ({reason}) skipped: Built-in Output is actively playing")
            return False
        dev_id = target["id"]
        if not (supports_sample_rate(dev_id, FLUSH_BOUNCE_RATE) and supports_sample_rate(dev_id, TARGET_SAMPLE_RATE)):
            return False

        self._suppress_rate_events_until = time.monotonic() + 2.0
        err1 = set_f64(dev_id, kAudioDevicePropertyNominalSampleRate, FLUSH_BOUNCE_RATE)
        time.sleep(FLUSH_SETTLE_SEC)
        err2 = set_f64(dev_id, kAudioDevicePropertyNominalSampleRate, TARGET_SAMPLE_RATE)
        time.sleep(FLUSH_SETTLE_SEC)
        final_sr = get_f64(dev_id, kAudioDevicePropertyNominalSampleRate)
        self._last_write_ts[(dev_id, kAudioDevicePropertyNominalSampleRate)] = time.monotonic()

        if err1 == 0 and err2 == 0:
            self.last_flush_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            log(
                f"Pipeline flush ({reason}) on [{target['name']}]: "
                f"{FLUSH_BOUNCE_RATE:.0f} -> {final_sr or TARGET_SAMPLE_RATE:.0f} Hz OK"
            )
            self._save_state()
            return True
        log(f"WARN: Pipeline flush ({reason}) returned err1={err1}, err2={err2}")
        return False

    def reconcile(self, reason: str, force: bool = False) -> None:
        with self._lock:
            self.refresh_device_listeners()
            infos, _, _ = self._inspect_devices()
            bypass, bypass_reason = self.check_bypass(infos)

            if bypass and not self.bypass_active:
                self.bypass_active = True
                self.bypass_reason = bypass_reason
                log(f"Bypass ENABLED ({bypass_reason}) — hands-off mode")
                self._save_state()
                return

            if bypass:
                if bypass_reason != self.bypass_reason:
                    self.bypass_reason = bypass_reason
                    log(f"Bypass continues ({bypass_reason})")
                    self._save_state()
                return

            if not bypass and self.bypass_active:
                self.bypass_active = False
                self.bypass_reason = ""
                log("Bypass ENDED — resuming 48 kHz anti-crackle guard")
                force = True

            for info in infos:
                if info["transport"] != kAudioDeviceTransportTypeBuiltIn:
                    continue
                self._apply_sample_rate(info, TARGET_SAMPLE_RATE, force=force)

            self._save_state()

    def handle_overload(self, dev_id: Optional[int]) -> None:
        with self._lock:
            now = time.monotonic()
            self.overload_count += 1
            self.last_overload_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._recent_overloads.append(now)
            while self._recent_overloads and (now - self._recent_overloads[0]) > OVERLOAD_STORM_WINDOW_SEC:
                self._recent_overloads.popleft()

            load1 = get_load_avg_1m()
            ca_cpu = get_coreaudiod_cpu()
            lpm = get_low_power_mode()
            dev_name = get_cfstr(dev_id, kAudioDevicePropertyDeviceNameCFString) if dev_id else "unknown"
            log(
                f"OVERLOAD #{self.overload_count} on [{dev_name}] "
                f"(burst={len(self._recent_overloads)}/{OVERLOAD_STORM_COUNT} in {OVERLOAD_STORM_WINDOW_SEC:.0f}s, "
                f"load1m={load1:.2f}, coreaudiod={ca_cpu:.1f}%, lowpowermode={lpm}, "
                f"top=[{get_top_cpu_summary()}])"
            )

            if (
                not self.bypass_active
                and len(self._recent_overloads) >= OVERLOAD_STORM_COUNT
                and (now - self._last_overload_flush_ts) >= OVERLOAD_FLUSH_COOLDOWN_SEC
            ):
                self._last_overload_flush_ts = now
                self._recent_overloads.clear()
                if self.flush_builtin_output("overload_storm", allow_while_running=True):
                    self.overload_flush_count += 1
            self._save_state()

    def handle_wake(self, event_name: str) -> None:
        now = time.monotonic()
        if (now - self._last_wake_ts) < 3.0:
            return
        self._last_wake_ts = now
        self._wake_gen += 1
        gen = self._wake_gen
        log(f"System wake detected ({event_name}); scheduling post-wake audio sync in {WAKE_SETTLE_DELAY_SEC:.1f}s")

        def wake_worker() -> None:
            time.sleep(WAKE_SETTLE_DELAY_SEC)
            if gen != self._wake_gen:
                return
            self.events.put(("wake_resync", None))

        threading.Thread(target=wake_worker, daemon=True).start()

    def worker_loop(self) -> None:
        next_poll = time.monotonic() + MONITOR_INTERVAL_SEC
        while True:
            timeout = max(0.2, next_poll - time.monotonic())
            try:
                ev, dev_id = self.events.get(timeout=timeout)
                if ev == "overload":
                    self.handle_overload(dev_id)
                elif ev == "wake_resync":
                    self.reconcile("wake", force=True)
                    with self._lock:
                        if not self.bypass_active:
                            if self.flush_builtin_output("post_wake", allow_while_running=False):
                                self.wake_flush_count += 1
                                self._save_state()
                elif ev in ("devices_changed", "default_changed"):
                    time.sleep(0.3)
                    self.reconcile(ev, force=False)
                elif ev == "rate_changed":
                    self.reconcile(ev, force=False)
            except queue.Empty:
                pass
            except Exception as exc:
                log(f"ERROR in worker_loop: {exc}")

            if time.monotonic() >= next_poll:
                try:
                    self.reconcile("periodic", force=False)
                except Exception as exc:
                    log(f"ERROR in periodic reconcile: {exc}")
                next_poll = time.monotonic() + MONITOR_INTERVAL_SEC

    def print_status(self) -> None:
        infos, _, _ = self._inspect_devices()
        bypass, bypass_reason = self.check_bypass(infos)
        load1 = get_load_avg_1m()
        lpm = get_low_power_mode()
        print(f"AudioGuard Status @ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"  Load (1m): {load1:.2f} | LowPowerMode: {lpm}")
        print(f"  Bypass: {bypass}" + (f" ({bypass_reason})" if bypass else ""))
        if os.path.exists(STATE_PATH):
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as f:
                    st = json.load(f)
                print(
                    f"  Daemon PID: {st.get('pid')} (since {st.get('started_at')}) | "
                    f"Overloads: {st.get('overload_count', 0)} | "
                    f"Wake flushes: {st.get('wake_flush_count', 0)} | "
                    f"Overload flushes: {st.get('overload_flush_count', 0)}"
                )
            except Exception:
                pass
        for info in infos:
            tags = []
            if info["is_default_out"]:
                tags.append("DEFAULT_OUT")
            if info["is_default_in"]:
                tags.append("DEFAULT_IN")
            if info["running"]:
                tags.append("RUNNING")
            tag_s = f" [{', '.join(tags)}]" if tags else ""
            sr = info["sample_rate"] or 0.0
            print(
                f"  Device {info['id']}: {info['name']} ({info['transport_str']}){tag_s}\n"
                f"    UID: {info['uid']}\n"
                f"    SampleRate: {sr:.0f} Hz | Latency: {info['lat_out']} | SafetyOffset: {info['safe_out']}"
            )

    def reset_defaults(self) -> None:
        infos, _, _ = self._inspect_devices()
        for info in infos:
            if info["transport"] != kAudioDeviceTransportTypeBuiltIn:
                continue
            self._apply_sample_rate(info, 44100.0, force=True)


def main() -> int:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    rotate_log_if_needed()
    configure_hal_runloop()
    guard = AudioGuard()

    if "--status" in sys.argv:
        guard.print_status()
        return 0

    if "--flush" in sys.argv:
        guard.flush_builtin_output("manual", allow_while_running=True)
        guard.print_status()
        return 0

    if "--once" in sys.argv:
        guard.reconcile("once", force=True)
        guard.print_status()
        return 0

    if "--reset-defaults" in sys.argv:
        guard.reset_defaults()
        guard.print_status()
        return 0

    log(f"Starting AudioGuard (target={TARGET_SAMPLE_RATE:.0f} Hz, wake_flush=on, overload_storm_flush=3/15s)")
    guard.install_system_listeners()
    guard.reconcile("startup", force=True)

    threading.Thread(target=guard.worker_loop, daemon=True).start()

    root_port_holder = [0]

    @POWER_CB
    def power_callback(_refcon, _service, message_type, message_arg):
        if message_type == kIOMessageCanSystemSleep:
            iokit.IOAllowPowerChange(root_port_holder[0], message_arg)
        elif message_type == kIOMessageSystemWillSleep:
            iokit.IOAllowPowerChange(root_port_holder[0], message_arg)
        elif message_type == kIOMessageSystemHasPoweredOn:
            guard.handle_wake("HasPoweredOn")

    notify_port = ctypes.c_void_p(0)
    notifier = ctypes.c_uint32(0)
    root_port = iokit.IORegisterForSystemPower(
        None,
        ctypes.byref(notify_port),
        power_callback,
        ctypes.byref(notifier),
    )
    if root_port == 0:
        log("WARN: IORegisterForSystemPower failed; continuing without wake hook")
        while True:
            time.sleep(3600)
    else:
        root_port_holder[0] = root_port
        source = iokit.IONotificationPortGetRunLoopSource(notify_port)
        cf.CFRunLoopAddSource(cf.CFRunLoopGetCurrent(), source, kCFRunLoopDefaultMode)
        log("Listening for CoreAudio overload/device events and IOKit sleep/wake events")
        cf.CFRunLoopRun()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
