"""Read and switch the Mac's sound output, so system-audio capture hears something.

OmniStream records system audio on macOS from the BlackHole virtual device.
BlackHole only receives sound when the Mac's output goes to it, which in
practice means a Multi-Output Device that contains both the speakers and
BlackHole. If the output is left on "MacBook Pro Speakers", capture works but
records silence, and listeners hear nothing.

:class:`OutputRouter` fixes that when capture starts: if the current output
doesn't reach BlackHole, it switches to a Multi-Output Device that does
(preferring one that also contains the current speakers, so the Mac keeps
playing), and switches back when capture stops.

Talks to CoreAudio through ctypes, so nothing extra needs installing.
Every function fails soft (returns None/False) off macOS or on any error.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import sys
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


def _fourcc(code: str) -> int:
    return int.from_bytes(code.encode("ascii"), "big")


_SYSTEM_OBJECT = 1
_SCOPE_GLOBAL = _fourcc("glob")
_SCOPE_OUTPUT = _fourcc("outp")
_ELEMENT_MAIN = 0
_PROP_DEVICES = _fourcc("dev#")
_PROP_DEFAULT_OUTPUT = _fourcc("dOut")
_PROP_NAME = _fourcc("lnam")
_PROP_UID = _fourcc("uid ")
_PROP_STREAMS = _fourcc("stm#")
_PROP_SUBDEVICES = _fourcc("grup")  # kAudioAggregateDevicePropertyFullSubDeviceList
_PROP_NOMINAL_RATE = _fourcc("nsrt")
_PROP_AVAILABLE_RATES = _fourcc("nsr#")
_CF_UTF8 = 0x08000100


class _Address(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


_ca: Any = None
_cf: Any = None
if sys.platform == "darwin":
    try:
        _ca = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreAudio") or "")
        _cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation") or "")
        for fn in ("AudioObjectGetPropertyDataSize",):
            getattr(_ca, fn).argtypes = [
                ctypes.c_uint32, ctypes.POINTER(_Address), ctypes.c_uint32,
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
            ]
        _ca.AudioObjectGetPropertyData.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(_Address), ctypes.c_uint32, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        _ca.AudioObjectSetPropertyData.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(_Address), ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_void_p,
        ]
        _cf.CFStringGetCString.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32,
        ]
        _cf.CFStringGetCString.restype = ctypes.c_bool
        _cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        _cf.CFArrayGetCount.restype = ctypes.c_long
        _cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        _cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        _cf.CFRelease.argtypes = [ctypes.c_void_p]
    except Exception as e:  # pragma: no cover - depends on the machine
        logger.debug("CoreAudio unavailable: %s", e)
        _ca = _cf = None


def available() -> bool:
    return _ca is not None and _cf is not None


def _get_size(obj: int, selector: int, scope: int = _SCOPE_GLOBAL) -> int | None:
    addr = _Address(selector, scope, _ELEMENT_MAIN)
    size = ctypes.c_uint32(0)
    if _ca.AudioObjectGetPropertyDataSize(obj, ctypes.byref(addr), 0, None, ctypes.byref(size)):
        return None
    return size.value


def _get(obj: int, selector: int, buf: ctypes._CData, scope: int = _SCOPE_GLOBAL) -> bool:
    addr = _Address(selector, scope, _ELEMENT_MAIN)
    size = ctypes.c_uint32(ctypes.sizeof(buf))
    return bool(_ca.AudioObjectGetPropertyData(
        obj, ctypes.byref(addr), 0, None, ctypes.byref(size), ctypes.byref(buf)
    ) == 0)


def _cfstring(ref: int | None) -> str:
    if not ref:
        return ""
    buf = ctypes.create_string_buffer(512)
    if _cf.CFStringGetCString(ref, buf, len(buf), _CF_UTF8):
        return buf.value.decode("utf-8", "replace")
    return ""


def _string_prop(obj: int, selector: int) -> str:
    ref = ctypes.c_void_p()
    if not _get(obj, selector, ref):
        return ""
    try:
        return _cfstring(ref.value)
    finally:
        if ref.value:
            _cf.CFRelease(ref)


def _sub_device_uids(obj: int) -> list[str]:
    ref = ctypes.c_void_p()
    if not _get(obj, _PROP_SUBDEVICES, ref) or not ref.value:
        return []
    try:
        return [
            _cfstring(_cf.CFArrayGetValueAtIndex(ref, i))
            for i in range(_cf.CFArrayGetCount(ref))
        ]
    finally:
        _cf.CFRelease(ref)


@dataclass
class OutputDevice:
    id: int
    name: str
    uid: str
    sub_uids: list[str] = field(default_factory=list)

    @property
    def is_blackhole(self) -> bool:
        return "blackhole" in self.name.lower() or "blackhole" in self.uid.lower()

    @property
    def contains_blackhole(self) -> bool:
        return any("blackhole" in u.lower() for u in self.sub_uids)

    @property
    def reaches_blackhole(self) -> bool:
        """Sound sent here is also heard by BlackHole."""
        return self.is_blackhole or self.contains_blackhole


def list_output_devices() -> list[OutputDevice]:
    """All devices that can play sound, with their sub-devices if aggregate."""
    if not available():
        return []
    size = _get_size(_SYSTEM_OBJECT, _PROP_DEVICES)
    if not size:
        return []
    ids = (ctypes.c_uint32 * (size // 4))()
    if not _get(_SYSTEM_OBJECT, _PROP_DEVICES, ids):
        return []
    devices = []
    for dev_id in ids:
        if not _get_size(dev_id, _PROP_STREAMS, _SCOPE_OUTPUT):
            continue  # input-only device
        devices.append(OutputDevice(
            id=dev_id,
            name=_string_prop(dev_id, _PROP_NAME),
            uid=_string_prop(dev_id, _PROP_UID),
            sub_uids=_sub_device_uids(dev_id),
        ))
    return devices


def default_output() -> OutputDevice | None:
    if not available():
        return None
    dev_id = ctypes.c_uint32(0)
    if not _get(_SYSTEM_OBJECT, _PROP_DEFAULT_OUTPUT, dev_id):
        return None
    for dev in list_output_devices():
        if dev.id == dev_id.value:
            return dev
    return None


def set_default_output(device_id: int) -> bool:
    if not available():
        return False
    addr = _Address(_PROP_DEFAULT_OUTPUT, _SCOPE_GLOBAL, _ELEMENT_MAIN)
    value = ctypes.c_uint32(device_id)
    return bool(_ca.AudioObjectSetPropertyData(
        _SYSTEM_OBJECT, ctypes.byref(addr), 0, None, ctypes.sizeof(value), ctypes.byref(value)
    ) == 0)


def nominal_rate(device_id: int) -> float | None:
    """The sample rate a device is set to (Audio MIDI Setup's "Format")."""
    if not available():
        return None
    value = ctypes.c_double(0)
    return value.value if _get(device_id, _PROP_NOMINAL_RATE, value) and value.value else None


def supports_rate(device_id: int, rate: float) -> bool:
    if not available():
        return False
    size = _get_size(device_id, _PROP_AVAILABLE_RATES)
    if not size:
        return False
    ranges = (ctypes.c_double * (size // 8))()
    if not _get(device_id, _PROP_AVAILABLE_RATES, ranges):
        return False
    pairs = zip(ranges[0::2], ranges[1::2], strict=False)
    return any(lo - 1 <= rate <= hi + 1 for lo, hi in pairs)


def set_nominal_rate(device_id: int, rate: float) -> bool:
    if not available():
        return False
    addr = _Address(_PROP_NOMINAL_RATE, _SCOPE_GLOBAL, _ELEMENT_MAIN)
    value = ctypes.c_double(rate)
    return bool(_ca.AudioObjectSetPropertyData(
        device_id, ctypes.byref(addr), 0, None, ctypes.sizeof(value), ctypes.byref(value)
    ) == 0)


def align_rates(aggregate: OutputDevice, devices: list[OutputDevice]) -> list[tuple[int, float]]:
    """Put every device inside a Multi-Output Device on the same sample rate.

    In a Multi-Output Device the first device (usually the speakers) drives
    the clock. If the speakers run at 44.1 kHz while BlackHole is set to
    48 kHz, BlackHole only receives 44,100 samples a second but labels them
    48 kHz, so capture falls ~8% behind real time and listeners hear regular
    breaks. Returns ``(device_id, old_rate)`` for each device changed.
    """
    target = nominal_rate(aggregate.id)
    if not target:
        return []
    by_uid = {d.uid: d for d in devices}
    changed = []
    for uid in aggregate.sub_uids:
        dev = by_uid.get(uid)
        if dev is None:
            continue
        rate = nominal_rate(dev.id)
        if rate is None or abs(rate - target) < 1:
            continue
        if supports_rate(dev.id, target) and set_nominal_rate(dev.id, target):
            logger.info("Sample rate of %s: %.0f → %.0f Hz (to match %s)",
                        dev.name, rate, target, aggregate.name)
            changed.append((dev.id, rate))
        else:
            logger.warning("%s runs at %.0f Hz but %s is %.0f Hz; capture may skip",
                           dev.name, rate, aggregate.name, target)
    return changed


def pick_route(current: OutputDevice | None, devices: list[OutputDevice]) -> OutputDevice | None:
    """Choose the output to switch to so capture hears the Mac's sound.

    Only a Multi-Output (aggregate) device that contains BlackHole *and* a real
    output qualifies, so the Mac's own speakers or headphones keep playing.
    Prefer one that contains the current output.
    """
    candidates = [
        d for d in devices
        if d.contains_blackhole and any("blackhole" not in u.lower() for u in d.sub_uids)
    ]
    if not candidates:
        return None
    if current is not None:
        for d in candidates:
            if current.uid in d.sub_uids:
                return d
    return candidates[0]


@dataclass
class RouteResult:
    ok: bool                 # capture will hear the Mac's sound
    changed: bool            # we switched the output
    output: str              # output in use now
    message: str


class OutputRouter:
    """Switches the Mac's output to reach BlackHole during capture, then back."""

    def __init__(self) -> None:
        self._previous_id: int | None = None
        self._switched_to_id: int | None = None
        self._changed_rates: list[tuple[int, float]] = []

    def _align(self, device: OutputDevice) -> None:
        if device.sub_uids:
            self._changed_rates += align_rates(device, list_output_devices())

    def ensure_routed(self) -> RouteResult:
        current = default_output()
        if current is None:
            return RouteResult(False, False, "", "Couldn't read the Mac's sound output.")
        if current.reaches_blackhole:
            self._align(current)
            return RouteResult(True, False, current.name, f"Mac sound output is {current.name}.")

        target = pick_route(current, list_output_devices())
        if target is None:
            return RouteResult(
                False, False, current.name,
                f"The Mac is playing through {current.name}, which OmniStream can't hear. "
                "Open Audio MIDI Setup, create a Multi-Output Device with your speakers "
                "and BlackHole 2ch, then try again.",
            )
        if not set_default_output(target.id):
            return RouteResult(
                False, False, current.name,
                f"Couldn't switch the Mac's sound output to {target.name}. "
                "Choose it in System Settings → Sound → Output.",
            )
        self._previous_id = current.id
        self._switched_to_id = target.id
        self._align(target)
        logger.info("Sound output switched: %s → %s (for capture)", current.name, target.name)
        return RouteResult(
            True, True, target.name,
            f"Switched the Mac's sound output from {current.name} to {target.name} "
            "so OmniStream can hear it. It switches back when you stop.",
        )

    def restore(self) -> None:
        """Put the output (and any sample rates) back, unless the user changed
        the output themselves meanwhile."""
        for dev_id, rate in self._changed_rates:
            set_nominal_rate(dev_id, rate)
        self._changed_rates = []
        if self._previous_id is None:
            return
        previous, switched = self._previous_id, self._switched_to_id
        self._previous_id = self._switched_to_id = None
        current = default_output()
        if current is not None and current.id == switched and set_default_output(previous):
            logger.info("Sound output restored after capture")
