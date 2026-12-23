"""Windows Raw Input adapter for the RC003's ordinary buttons.

Replaces the earlier hidapi-based adapter (removed after XRBM-014 review
RETRY P1 #5: opening the BLE HID-over-GATT collection directly with hidapi
does not match how the upstream reference project actually reads ordinary
RC003 buttons on Windows, and this candidate must not claim "hidapi reads
all 12 keys" without evidence). This module instead uses the standard
Win32 Raw Input API (``RegisterRawInputDevices``/``WM_INPUT``), which is
the mechanism the cited upstream project's own ``raw_input_bridge.py`` is
built on for its (different) supported device family.

Device scoping: every Raw Input event is filtered by the *device path* of
the physical HID collection that produced it (``GetRawInputDeviceInfoW``
with ``RIDI_DEVICENAME``), matched against the RC003 VID/PID via
``hid_identity.device_path_matches_rc003``. Before starting the listener,
``enumerate_matching_device_paths()`` lists every currently attached
Raw-Input-visible device path and ``hid_identity.select_single_device_path``
fails closed (raises) if zero or more than one match - this replaces the
previous "return the first match" behavior.

HONEST, DISCLOSED UNCERTAINTY (not something this candidate claims to have
proven - see this package's top-level README.md "Known gaps" section):

Windows delivers Raw Input events in two shapes, and which shape a given
BLE HID-over-GATT collection actually produces for THIS device has not been
verified against real hardware:

- ``RIM_TYPEKEYBOARD``: an already-translated keyboard event (a VK code +
  up/down flag). Windows only produces this for HID Keyboard-page usages it
  recognizes and has a standard VK translation for. ``KEYBOARD_VK_TO_BUTTON``
  below covers the RC003 buttons whose HID usage IDs have standard or
  real-device-observed Windows VK translations (arrows, Enter, Home,
  Application/Menu, microphone as F5, TV as OEM_3, power as Sleep, and the
  three keyboard-page volume usages). The "back" button's usage (0x00F1)
  is known from upstream's own research to fall outside the translated
  range entirely (see frida_compat.py), so it may produce no event via
  this path; that is a safe/inert failure (the button does nothing) rather
  than a crash.
- ``RIM_TYPEHID``: raw, untranslated report bytes, decodable via
  ``hid_identity.decode_active_usages``. Windows only takes this path for
  usage pages it does not have a specific input-class driver for. Whether
  the RC003's BLE HID collection is exposed this way at all - and, if so,
  under which registered usage page - is unverified; this path is kept as
  defense-in-depth and does no harm if it never fires.

Importing this module never fails on a machine without the Win32 APIs
available; only starting the listener does, with a clear error.
"""

from __future__ import annotations

import ctypes
import struct
import sys
import threading
import time
import uuid
import weakref
from ctypes import wintypes
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import hid_identity, key_mapping


# Module-level (not a function-local class) so tests/test_win32_ctypes_argtypes.py
# can exercise the exact production struct type in a cross-platform ctypes
# argtype-compatibility regression test without needing ``ctypes.windll``
# (which does not exist off Windows) - only the struct/POINTER machinery is
# needed for that, and ``ctypes``/``ctypes.wintypes`` are importable on any
# host (see win32_input.py's module docstring for the same point about
# ``INPUT``).
class RAWINPUTDEVICELIST(ctypes.Structure):
    _fields_ = [
        ("hDevice", wintypes.HANDLE),
        ("dwType", wintypes.DWORD),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


# HID Keyboard/Keypad page (0x07) usage -> standard Windows virtual-key code,
# for the RC003 button usages that have a well-documented standard
# translation, plus the real-device-observed microphone fallback where
# Windows reports the physical voice key as VK_F5.
KEYBOARD_VK_TO_BUTTON = {
    0x74: "mic",  # VK_F5, observed for the RC003 microphone/voice key
    0x27: "right",  # VK_RIGHT
    0x25: "left",  # VK_LEFT
    0x28: "down",  # VK_DOWN
    0x26: "up",  # VK_UP
    0x0D: "ok",  # VK_RETURN
    0x24: "home",  # VK_HOME
    0x5D: "menu",  # VK_APPS (the standard "Application"/context-menu key)
    0xC0: "tv",  # VK_OEM_3, HID usage 0x35 on US layouts
    0x5F: "power",  # VK_SLEEP, common translation for keyboard power usage
    0xAD: "volume_mute",  # VK_VOLUME_MUTE
    0xAF: "volume_up",  # VK_VOLUME_UP
    0xAE: "volume_down",  # VK_VOLUME_DOWN
}

# Windows can surface the RC003's non-text remote controls as RAWKEYBOARD
# events with VKey=0xFF (no translated virtual key) while retaining the HID
# keyboard scan code.  These are the standard extended-key scan codes used by
# Windows for the same consumer controls.  Keeping this mapping at the Raw
# Input seam preserves the physical-device event instead of suppressing it or
# guessing from the active foreground window.
KEYBOARD_MAKECODE_TO_BUTTON = {
    0x5E: "power",       # E0 5E / Power
    0x6A: "back",        # E0 6A / Browser Back
    0x30: "volume_up",   # E0 30 / Volume Up
    0x2E: "volume_down", # E0 2E / Volume Down
    0x20: "volume_mute", # E0 20 / Volume Mute
}

RAW_INPUT_USAGE_PAGES = (
    (0x01, 0x06),  # Generic Desktop / Keyboard
    (0x0C, 0x01),  # Consumer Control
)

_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_INPUT_DEVICE_CHANGE = 0x00FE
_WM_INPUT = 0x00FF
_WM_REFRESH_BUTTON_OBSERVATION = 0x8001
_WM_BUTTON_OBSERVATION_COMMAND = 0x8002
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_SYSKEYDOWN = 0x0104
_WM_SYSKEYUP = 0x0105
_HWND_MESSAGE = -3
_RIDEV_INPUTSINK = 0x00000100
_RIDEV_DEVNOTIFY = 0x00002000
_RIDEV_REMOVE = 0x00000001
_GIDC_REMOVAL = 2
_DEFAULT_START_TIMEOUT_SECONDS = 5.0
_STOP_JOIN_TIMEOUT_SECONDS = 2.0
_OBSERVATION_SNAPSHOT_TIMEOUT_SECONDS = 0.5
_observation_listeners = weakref.WeakSet()
_observation_listeners_lock = threading.Lock()


def snapshot_button_observations(directory):
    """Flush only live observations belonging to the log directory being exported."""
    directory = directory.resolve()
    with _observation_listeners_lock:
        listeners = tuple(_observation_listeners)
    selected = []
    for listener in listeners:
        observer = listener._button_observer
        handlers = getattr(getattr(observer, "logger", None), "handlers", ())
        if not isinstance(handlers, (list, tuple)):
            continue
        if any(isinstance(name := getattr(handler, "baseFilename", None), (str, Path))
               and Path(name).parent.resolve() == directory for handler in handlers):
            selected.append(listener)
    captured = sum(listener.report_button_observation("export", wait=True) for listener in selected)
    return dict(state="inactive" if not selected else "captured" if captured == len(selected) else "incomplete",
                listeners=len(selected), captured=captured)


def _register_raw_input(user32, rows):
    devices = (RAWINPUTDEVICE * len(rows))(*(RAWINPUTDEVICE(*row) for row in rows))
    user32.RegisterRawInputDevices.argtypes = (
        ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT,
    )
    user32.RegisterRawInputDevices.restype = wintypes.BOOL
    return bool(user32.RegisterRawInputDevices(devices, len(devices), ctypes.sizeof(RAWINPUTDEVICE)))


class RawInputUnavailableError(Exception):
    """Raised when the Win32 Raw Input APIs are invoked on a non-Windows
    platform, or when a required Windows API call fails unexpectedly.
    """


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RawInputUnavailableError(
            "Raw Input is only available on Windows"
        )


def enumerate_matching_device_paths(*, matches=None, diagnostic: dict | None = None,
                                    on_collection=None) -> List[str]:
    """Return every currently attached Raw-Input-visible device path whose
    matches the supplied predicate; the default remains RC003 VID/PID matching.

    Uses the standard two-pass GetRawInputDeviceList pattern. Windows-only;
    raises RawInputUnavailableError elsewhere.
    """

    if diagnostic is not None:
        diagnostic.update(reason="raw_input_unavailable", device_count=0, returned_devices=0,
                          matching_paths=0, name_failures=0, error_samples=[], errors_omitted=0)
    _require_windows()

    matches = matches or hid_identity.device_path_matches_rc003

    RIDI_DEVICENAME = 0x20000007

    # Own these declarations and capture the thread-local error immediately.
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
    except OSError as exc:
        _record_enumeration_error(diagnostic, "load_user32", None, getattr(exc, "winerror", None))
        raise
    user32.GetRawInputDeviceList.argtypes = (
        ctypes.POINTER(RAWINPUTDEVICELIST),
        ctypes.POINTER(wintypes.UINT),
        wintypes.UINT,
    )
    user32.GetRawInputDeviceList.restype = ctypes.c_uint

    count = wintypes.UINT(0)
    ctypes.set_last_error(0)
    result = user32.GetRawInputDeviceList(
        None, ctypes.byref(count), ctypes.sizeof(RAWINPUTDEVICELIST)
    )
    if result != 0:
        _record_enumeration_error(diagnostic, "device_list_count", result, ctypes.get_last_error())
        raise RawInputUnavailableError(
            f"GetRawInputDeviceList (count pass) failed: {result}"
        )
    if diagnostic is not None:
        diagnostic.update(reason="enumerated", device_count=count.value)
    if count.value == 0:
        return []

    device_list = (RAWINPUTDEVICELIST * count.value)()
    # XRBM-018 RETRY 1 P1 #1: argtypes declares the first parameter as
    # POINTER(RAWINPUTDEVICELIST) (pointer to one element); passing the
    # array instance directly lets it decay to that pointer type, exactly
    # like SendInput's INPUT array above. ``ctypes.byref(device_list)``
    # instead yields a pointer-to-array (``LP_RAWINPUTDEVICELIST_Array_N``),
    # which ctypes' argument-type checking rejects with ``ArgumentError``.
    ctypes.set_last_error(0)
    written = user32.GetRawInputDeviceList(
        device_list, ctypes.byref(count), ctypes.sizeof(RAWINPUTDEVICELIST)
    )
    if written == 0xFFFFFFFF or written < 0:
        _record_enumeration_error(diagnostic, "device_list_fill", written, ctypes.get_last_error())
        raise RawInputUnavailableError("GetRawInputDeviceList (fill pass) failed")

    paths: List[str] = []
    if diagnostic is not None:
        diagnostic["returned_devices"] = written
    for index in range(written if isinstance(written, int) else count.value):
        device_handle = device_list[index].hDevice
        name_details = {} if diagnostic is not None else None
        path = _get_device_name(user32, device_handle, RIDI_DEVICENAME, diagnostic=name_details)
        if diagnostic is not None and name_details:
            diagnostic["name_failures"] += 1
            _record_enumeration_error(diagnostic, **name_details)
        if path and matches(path):
            paths.append(path)
            if on_collection is not None:
                kind = device_list[index].dwType
                usage = (1, 6) if kind == 1 else None
                if kind == 2:
                    # RID_DEVICE_INFO: cbSize, dwType, then the HID union.
                    info = ctypes.create_string_buffer(32)
                    struct.pack_into("<I", info, 0, len(info))
                    size = wintypes.UINT(len(info))
                    if user32.GetRawInputDeviceInfoW(device_handle, 0x2000000B, info, ctypes.byref(size)) != 0xFFFFFFFF:
                        usage = struct.unpack_from("<HH", info, 20)
                on_collection(path, usage)
    if diagnostic is not None:
        diagnostic.update(reason="partial_name_read" if diagnostic["name_failures"] else "enumerated",
                          matching_paths=len(paths))
    return paths


def _record_enumeration_error(diagnostic, stage, result, winerror):
    if diagnostic is None:
        return
    diagnostic["reason"] = "native_api_failed"
    if len(diagnostic["error_samples"]) < 3:
        diagnostic["error_samples"].append({"stage": stage, "result": result, "winerror": winerror})
    else:
        diagnostic["errors_omitted"] += 1


def _get_device_name(user32, device_handle, ridi_devicename: int, *, diagnostic=None) -> Optional[str]:
    import ctypes
    from ctypes import wintypes

    user32.GetRawInputDeviceInfoW.argtypes = (
        wintypes.HANDLE,
        wintypes.UINT,
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.UINT),
    )
    user32.GetRawInputDeviceInfoW.restype = ctypes.c_uint

    size = wintypes.UINT(0)
    if diagnostic is not None:
        ctypes.set_last_error(0)
    result = user32.GetRawInputDeviceInfoW(
        device_handle, ridi_devicename, None, ctypes.byref(size)
    )
    error = ctypes.get_last_error() if diagnostic is not None else None
    if diagnostic is not None and result == 0xFFFFFFFF:
        diagnostic.update(stage="device_name_count", result=result, winerror=error)
    if size.value == 0:
        if diagnostic is not None:
            diagnostic.update(stage="device_name_count", result=result,
                              winerror=error if result == 0xFFFFFFFF else None)
        return None
    buffer = ctypes.create_unicode_buffer(size.value)
    if diagnostic is not None:
        ctypes.set_last_error(0)
    written = user32.GetRawInputDeviceInfoW(
        device_handle, ridi_devicename, buffer, ctypes.byref(size)
    )
    error = ctypes.get_last_error() if diagnostic is not None else None
    if written in (0, 0xFFFFFFFF):
        if diagnostic is not None and not diagnostic:
            diagnostic.update(stage="device_name_fill", result=written,
                              winerror=error if written == 0xFFFFFFFF else None)
        return None
    if diagnostic is not None and not diagnostic and not buffer.value:
        diagnostic.update(stage="device_name_empty", result=written, winerror=None)
    return buffer.value


ButtonEventCallback = Callable[[str, bool], None]  # (button_id, is_pressed)
SourcedButtonEventCallback = Callable[[str, bool, str, Optional[str]], None]
DeviceRemovedCallback = Callable[[], None]
InputCorruptionCallback = Callable[[str], None]
PhysicalKeyboardTrackingLostCallback = Callable[[str], None]


_PHYSICAL_KEY_STATE_LOCK = threading.Lock()
_PHYSICAL_KEYS_BY_DEVICE: dict[int, set[int]] = {}
_PHYSICAL_KEY_OWNER_HISTORY: dict[int, set[int]] = {}
_PHYSICAL_KEY_REVISIONS: dict[int, int] = {}
_PHYSICAL_KEY_LAST_EDGE_AT: dict[int, float] = {}
_PHYSICAL_KEY_TRACKER_EPOCH = 0
_PHYSICAL_KEY_TRACKER_ACTIVE = False
_PHYSICAL_KEY_TRACKER_HEALTHY = False
# A low-level hook may delay the Windows async state by up to one second.
# Reconcile only an older hold; ordinary key transitions remain protected.
_STALE_KEY_OWNER_GRACE_SECONDS = 2.0


@dataclass(frozen=True)
class StaleKeyOwnerSnapshot:
    vk_code: int
    device_handle: int
    tracker_epoch: int
    key_revision: int
    age_ms: int

_VK_SHIFT = 0x10
_VK_CONTROL = 0x11
_VK_MENU = 0x12
_VK_LSHIFT = 0xA0
_VK_RSHIFT = 0xA1
_VK_LCONTROL = 0xA2
_VK_RCONTROL = 0xA3
_VK_LMENU = 0xA4
_VK_RMENU = 0xA5
_RI_KEY_BREAK = 0x0001
_RI_KEY_E0 = 0x0002
_GENERIC_KEY_VARIANTS = {
    _VK_SHIFT: (_VK_LSHIFT, _VK_RSHIFT),
    _VK_CONTROL: (_VK_LCONTROL, _VK_RCONTROL),
    _VK_MENU: (_VK_LMENU, _VK_RMENU),
}


def _normalize_physical_keyboard_vk(
    vkey: int,
    make_code: int,
    flags: int,
) -> Optional[int]:
    vkey = int(vkey)
    if vkey == _VK_SHIFT:
        return _VK_RSHIFT if int(make_code) == 0x36 else _VK_LSHIFT
    if vkey == _VK_CONTROL:
        return _VK_RCONTROL if int(flags) & _RI_KEY_E0 else _VK_LCONTROL
    if vkey == _VK_MENU:
        return _VK_RMENU if int(flags) & _RI_KEY_E0 else _VK_LMENU
    if 0 < vkey < 0xFF:
        return vkey
    return None


def _set_physical_keyboard_tracker_active(active: bool) -> bool:
    """Reset tracker ownership and return whether availability was lost."""

    global _PHYSICAL_KEY_TRACKER_ACTIVE, _PHYSICAL_KEY_TRACKER_HEALTHY
    global _PHYSICAL_KEY_TRACKER_EPOCH
    with _PHYSICAL_KEY_STATE_LOCK:
        was_available = (
            _PHYSICAL_KEY_TRACKER_ACTIVE and _PHYSICAL_KEY_TRACKER_HEALTHY
        )
        _PHYSICAL_KEYS_BY_DEVICE.clear()
        _PHYSICAL_KEY_OWNER_HISTORY.clear()
        _PHYSICAL_KEY_LAST_EDGE_AT.clear()
        _PHYSICAL_KEY_TRACKER_EPOCH += 1
        _PHYSICAL_KEY_TRACKER_ACTIVE = bool(active)
        _PHYSICAL_KEY_TRACKER_HEALTHY = bool(active)
        return was_available and not active


def _mark_physical_keyboard_tracker_unhealthy() -> bool:
    """Reject new holds while retaining the last physical-key snapshot."""

    global _PHYSICAL_KEY_TRACKER_HEALTHY, _PHYSICAL_KEY_TRACKER_EPOCH
    with _PHYSICAL_KEY_STATE_LOCK:
        changed = (
            _PHYSICAL_KEY_TRACKER_ACTIVE and _PHYSICAL_KEY_TRACKER_HEALTHY
        )
        _PHYSICAL_KEY_TRACKER_HEALTHY = False
        _PHYSICAL_KEY_TRACKER_EPOCH += 1
        return changed


def _clear_physical_keyboard_snapshot() -> None:
    global _PHYSICAL_KEY_TRACKER_EPOCH
    with _PHYSICAL_KEY_STATE_LOCK:
        _PHYSICAL_KEYS_BY_DEVICE.clear()
        _PHYSICAL_KEY_OWNER_HISTORY.clear()
        _PHYSICAL_KEY_LAST_EDGE_AT.clear()
        _PHYSICAL_KEY_TRACKER_EPOCH += 1


def physical_keyboard_tracking_available() -> bool:
    with _PHYSICAL_KEY_STATE_LOCK:
        return bool(
            _PHYSICAL_KEY_TRACKER_ACTIVE and _PHYSICAL_KEY_TRACKER_HEALTHY
        )


def record_physical_keyboard_event(
    device_handle: int,
    *,
    vkey: int,
    make_code: int,
    flags: int,
    message: int,
) -> bool:
    """Track one edge from a verified non-RC003 keyboard device."""

    handle = int(device_handle)
    vk_code = _normalize_physical_keyboard_vk(vkey, make_code, flags)
    if handle <= 0 or vk_code is None:
        return False
    normalized_message = int(message)
    if normalized_message in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
        is_pressed = True
    elif normalized_message in (_WM_KEYUP, _WM_SYSKEYUP):
        is_pressed = False
    else:
        return False
    with _PHYSICAL_KEY_STATE_LOCK:
        if not (
            _PHYSICAL_KEY_TRACKER_ACTIVE and _PHYSICAL_KEY_TRACKER_HEALTHY
        ):
            return False
        keys = _PHYSICAL_KEYS_BY_DEVICE.setdefault(handle, set())
        _PHYSICAL_KEY_REVISIONS[vk_code] = (
            _PHYSICAL_KEY_REVISIONS.get(vk_code, 0) + 1
        )
        _PHYSICAL_KEY_LAST_EDGE_AT[vk_code] = time.monotonic()
        if is_pressed:
            keys.add(vk_code)
            _PHYSICAL_KEY_OWNER_HISTORY.setdefault(vk_code, set()).add(handle)
        else:
            keys.discard(vk_code)
            if not keys:
                _PHYSICAL_KEYS_BY_DEVICE.pop(handle, None)
            if not any(vk_code in held for held in _PHYSICAL_KEYS_BY_DEVICE.values()):
                _PHYSICAL_KEY_OWNER_HISTORY.pop(vk_code, None)
    return True


def remove_physical_keyboard_device(device_handle: int) -> None:
    handle = int(device_handle)
    if handle <= 0:
        return
    with _PHYSICAL_KEY_STATE_LOCK:
        removed_keys = _PHYSICAL_KEYS_BY_DEVICE.pop(handle, ())
        for vk_code in removed_keys:
            _PHYSICAL_KEY_REVISIONS[vk_code] = (
                _PHYSICAL_KEY_REVISIONS.get(vk_code, 0) + 1
            )
            _PHYSICAL_KEY_LAST_EDGE_AT[vk_code] = time.monotonic()
            if not any(vk_code in held for held in _PHYSICAL_KEYS_BY_DEVICE.values()):
                _PHYSICAL_KEY_OWNER_HISTORY.pop(vk_code, None)


def snapshot_stale_key_owners(vk_codes: Sequence[int]) -> tuple[StaleKeyOwnerSnapshot, ...]:
    """Find old, unambiguous Raw owners for independent key-state checks."""

    variants = dict.fromkeys(
        variant
        for vk in vk_codes
        for variant in _GENERIC_KEY_VARIANTS.get(vk, (vk,))
    )
    with _PHYSICAL_KEY_STATE_LOCK:
        if not (_PHYSICAL_KEY_TRACKER_ACTIVE and _PHYSICAL_KEY_TRACKER_HEALTHY):
            return ()
        now = time.monotonic()
        snapshots = []
        for vk in variants:
            history = _PHYSICAL_KEY_OWNER_HISTORY.get(vk)
            if not history or len(history) != 1:
                continue
            handle = next(iter(history))
            if vk not in _PHYSICAL_KEYS_BY_DEVICE.get(handle, ()):
                continue
            age = now - _PHYSICAL_KEY_LAST_EDGE_AT.get(vk, now)
            if age <= _STALE_KEY_OWNER_GRACE_SECONDS:
                continue
            snapshots.append(StaleKeyOwnerSnapshot(
                vk_code=vk,
                device_handle=handle,
                tracker_epoch=_PHYSICAL_KEY_TRACKER_EPOCH,
                key_revision=_PHYSICAL_KEY_REVISIONS.get(vk, 0),
                age_ms=int(age * 1000),
            ))
        return tuple(snapshots)


def clear_stale_key_owner_if_unchanged(snapshot: StaleKeyOwnerSnapshot) -> bool:
    """Drop only the verified Raw owner after an external UP observation."""

    vk = snapshot.vk_code
    with _PHYSICAL_KEY_STATE_LOCK:
        if not (
            _PHYSICAL_KEY_TRACKER_ACTIVE
            and _PHYSICAL_KEY_TRACKER_HEALTHY
            and _PHYSICAL_KEY_TRACKER_EPOCH == snapshot.tracker_epoch
            and _PHYSICAL_KEY_REVISIONS.get(vk, 0) == snapshot.key_revision
            and _PHYSICAL_KEY_OWNER_HISTORY.get(vk) == {snapshot.device_handle}
            and vk in _PHYSICAL_KEYS_BY_DEVICE.get(snapshot.device_handle, ())
        ):
            return False
        keys = _PHYSICAL_KEYS_BY_DEVICE[snapshot.device_handle]
        keys.remove(vk)
        if not keys:
            _PHYSICAL_KEYS_BY_DEVICE.pop(snapshot.device_handle)
        _PHYSICAL_KEY_OWNER_HISTORY.pop(vk, None)
        _PHYSICAL_KEY_REVISIONS[vk] = snapshot.key_revision + 1
        _PHYSICAL_KEY_LAST_EDGE_AT[vk] = time.monotonic()
        return True


def physical_key_has_ambiguous_owners(vk_code: int) -> bool:
    """Keep overlapping device holds protected until every owner releases.

    A global hook cannot identify which keyboard produced an UP. Even after
    one device releases or disconnects, another device can still own the key.
    """

    variants = _GENERIC_KEY_VARIANTS.get(int(vk_code), (int(vk_code),))
    with _PHYSICAL_KEY_STATE_LOCK:
        return _PHYSICAL_KEY_TRACKER_ACTIVE and any(
            len(_PHYSICAL_KEY_OWNER_HISTORY.get(vk, ())) > 1 for vk in variants
        )


def physical_key_is_down(vk_code: int) -> bool:
    normalized = int(vk_code)
    variants = _GENERIC_KEY_VARIANTS.get(normalized, (normalized,))
    with _PHYSICAL_KEY_STATE_LOCK:
        if not _PHYSICAL_KEY_TRACKER_ACTIVE:
            return False
        return any(
            variant in keys
            for keys in _PHYSICAL_KEYS_BY_DEVICE.values()
            for variant in variants
        )


def _real_async_key_is_down(vk_code: int) -> bool:
    _require_windows()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    user32.GetAsyncKeyState.restype = ctypes.c_short
    return bool(user32.GetAsyncKeyState(int(vk_code)) & 0x8000)


def physical_key_is_down_before_injection(
    vk_code: int,
    *,
    _query: Optional[Callable[[int], bool]] = None,
) -> bool:
    """Combine device-scoped state with a last-moment Windows preflight."""

    normalized = int(vk_code)
    variants = _GENERIC_KEY_VARIANTS.get(normalized, (normalized,))
    if physical_key_is_down(normalized):
        return True
    query = _query or _real_async_key_is_down
    return any(bool(query(variant)) for variant in variants)


@dataclass(frozen=True)
class RawInputEvent:
    """One physical RC003 Raw Input edge, including its observed values.

    ``button_id`` is optional because the settings page must be able to show
    an unknown real event instead of silently discarding it before the user
    can decide how to map it.
    """

    source: str
    is_pressed: bool
    button_id: Optional[str] = None
    # The key Windows would translate before a physical-signature override
    # changes ``button_id``. Runtime safety releases must use this value so a
    # taught "physical Up means OK" binding can never release Enter while the
    # real Up key remains down.
    windows_button_id: Optional[str] = None
    vkey: Optional[int] = None
    make_code: Optional[int] = None
    flags: Optional[int] = None
    message: Optional[int] = None
    report: bytes = b""
    # The active HID usages are retained independently of ``button_id`` so a
    # newly observed usage can be assigned by the physical adapter. For a
    # release edge this contains the usage that was released, not just the
    # now-empty report snapshot.
    usages: Tuple[int, ...] = ()
    # Runtime-only metadata. Capture files may deliberately omit the path;
    # it is useful in a live diagnostic session but is a device identity.
    device_path: Optional[str] = None
    decode_error: Optional[str] = None


RawInputEventCallback = Callable[[RawInputEvent], None]


def physical_signature(event: RawInputEvent) -> str:
    """Return a stable, edge-independent signature for one physical key.

    The signature contains only the values needed to recognize the physical
    input. It intentionally excludes ``button_id`` so an unknown event can be
    assigned later, and excludes key-up/message state so one binding handles
    both edges. Device paths are also excluded because they are runtime
    identity, not a portable button mapping.
    """

    if event.source == "keyboard":
        vkey = "none" if event.vkey is None else f"0x{event.vkey:04x}"
        make_code = "none" if event.make_code is None else f"0x{event.make_code:04x}"
        # RI_KEY_BREAK is the edge bit; the extended-key bits identify the
        # physical key and must remain part of the signature.
        flags = "none" if event.flags is None else f"0x{event.flags & ~0x0001:04x}"
        return f"keyboard:vkey={vkey};make={make_code};flags={flags}"

    if event.source == "hid":
        usages = tuple(sorted(set(event.usages)))
        if not usages and event.report:
            try:
                usages = tuple(sorted(hid_identity.decode_report_usages(event.report)))
            except ValueError:
                usages = ()
        usage_text = ",".join(f"0x{usage:04x}" for usage in usages) or "none"
        return f"hid:usages={usage_text}"

    return f"{event.source}:unclassified"


class RawInputButtonListener:
    """Owns a hidden message-only window, registers Raw Input for the
    RC003's device-scoped events, and emits button press/release edges.

    Device scoping happens on every event (not just at registration time,
    since Raw Input registration itself has no per-device-instance filter -
    see RIDEV/RAWINPUTDEVICE in Microsoft's documentation): every event's
    resolved device path must equal (after normalization) the *exact* single
    path ``start()`` was given - not merely re-match the RC003 VID/PID -
    fixed after XRBM-014 review round 2 P1 #4: a second matching RC003
    collection/device that appeared after startup would previously also be
    accepted.

    Stop semantics (fixed after XRBM-014 review round 2 P1 #3): Microsoft's
    own documentation states ``WM_QUIT`` is not associated with a window and
    must not be posted with ``PostMessage``. ``stop()`` instead posts the
    ordinary, window-associated ``WM_CLOSE``; the window procedure's
    ``WM_CLOSE`` handler calls ``DestroyWindow``, whose synchronous
    ``WM_DESTROY`` handler (running on the same message-loop thread, per
    Win32's ``SendMessage``-style destroy-notification contract) is the one
    that calls ``PostQuitMessage`` - the only Windows-sanctioned way to make
    ``GetMessageW`` return 0 and end the loop.

    Window class lifecycle (XRBM-018 RETRY 1 P1 #2): every ``start()`` call
    registers a freshly-generated, unique window class name (not the same
    process-wide literal every time), so a second ``start()`` can never
    collide with ``RegisterClassW`` failing with
    ``ERROR_CLASS_ALREADY_EXISTS`` even if a previous run's class somehow
    was never unregistered. ``_run()`` still explicitly calls
    ``UnregisterClassW`` once its window is destroyed (on every exit path,
    including a startup failure after ``RegisterClassW`` succeeded), so
    classes don't accumulate indefinitely across many reconnect cycles
    either - the unique name is defense in depth, not a substitute for
    actually unregistering.

    Honest thread-liveness bookkeeping (XRBM-018 RETRY 1 P1 #2): ``stop()``
    and a failed/timed-out ``start()`` both join the background thread with
    a bounded timeout, but if the thread is genuinely still alive afterward,
    ``self._thread``/``self._hwnd`` are deliberately left populated instead
    of being cleared - clearing them would make ``is_running`` silently
    report ``False`` for a thread (and its window/message loop) that is
    still actually running, which is exactly the failure mode this fixes.
    ``stop()`` raises in that case instead of returning as if it succeeded.
    """

    def __init__(
        self,
        on_button_event: ButtonEventCallback,
        on_raw_event: Optional[RawInputEventCallback] = None,
        physical_bindings: Optional[Mapping[str, str]] = None,
        on_sourced_button_event: Optional[SourcedButtonEventCallback] = None,
    ):
        self._on_button_event = on_button_event
        self._on_sourced_button_event = on_sourced_button_event
        self._on_raw_event = on_raw_event
        self._physical_bindings = dict(physical_bindings or {})
        self._physical_bindings_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._hwnd = None
        self._active_hid_usages: FrozenSet[int] = frozenset()
        self._active_hid_buttons: FrozenSet[str] = frozenset()
        self._active_keyboard_buttons: FrozenSet[str] = frozenset()
        self._active_hid_usage_buttons: dict[int, Optional[str]] = {}
        self._active_keyboard_signature_buttons: dict[str, Optional[str]] = {}
        self._logical_button_sources: dict[str, str] = {}
        self._logical_button_windows_buttons: dict[str, Optional[str]] = {}
        self._selected_device_handles: set[int] = set()
        self._on_device_removed: Optional[DeviceRemovedCallback] = None
        self._on_input_corruption: Optional[InputCorruptionCallback] = None
        self._on_physical_keyboard_tracking_lost: Optional[
            PhysicalKeyboardTrackingLostCallback
        ] = None
        self._ready_event = threading.Event()
        self._start_error: Optional[BaseException] = None
        self._device_path: Optional[str] = None
        self._normalized_device_path: Optional[str] = None
        self._class_name: Optional[str] = None
        self._raw_input_header_healthy = True
        self._button_observer = None
        self._observed_usages = set()
        self._observation_commands = {}
        self._observation_command_lock = threading.Lock()
        self._observation_command_serial = 0
        self._message_time = None
        self._observation_boundary_time = None

    def set_button_observer(self, observer) -> None:
        self._button_observer = observer
        with _observation_listeners_lock:
            if observer is None:
                _observation_listeners.discard(self)
            else:
                _observation_listeners.add(self)

    def start_button_observation(self, run) -> None:
        self._queue_button_observation("start", run=run)

    def report_button_observation(self, stage, run=None, *, end_connection=False, wait=False) -> bool:
        return self._queue_button_observation("snapshot", stage=stage, run=run,
                                              end_connection=end_connection, wait=wait)

    def _apply_button_observation(self, kind, options):
        observer = self._button_observer
        if observer is not None:
            if kind == "start":
                if options["run"] != observer.receiver_run:
                    self._observation_boundary_time = self._message_time
                observer.start_connection(options["run"])
            else:
                observer.snapshot(**options)

    def _queue_button_observation(self, kind, *, wait=False, **options):
        if self._button_observer is None:
            return True
        if self._thread is None or threading.current_thread() is self._thread or not self.is_running:
            self._apply_button_observation(kind, options)
            return True
        done = threading.Event()
        with self._observation_command_lock:
            self._observation_command_serial += 1
            token = self._observation_command_serial
            self._observation_commands[token] = (kind, options, done)
            posted = self._hwnd is not None and self._post_window_message(_WM_BUTTON_OBSERVATION_COMMAND, token)
            if not posted:
                self._observation_commands.clear()
        if not posted:
            # A failed boundary must not leave the old connection feeding a new receiver.
            if kind == "start" or options.get("end_connection"):
                self._button_observer.start_connection(None)
            self._button_observer.snapshot("observation_command_post_failed")
            return False
        return done.wait(_OBSERVATION_SNAPSHOT_TIMEOUT_SECONDS) if wait else True

    def refresh_button_observation(self) -> None:
        # An unregistered usage cannot generate a Raw Input arrival message.
        # Recheck also when the receiver confirms a connection.
        if (self._button_observer is not None and self._hwnd is not None
                and not self._stop_event.is_set()
                and not self._post_window_message(_WM_REFRESH_BUTTON_OBSERVATION)):
            self.report_button_observation("observation_refresh_post_failed")

    def _sync_button_observation(self, stage, user32) -> None:
        observer = self._button_observer
        if observer is None:
            return
        base_usages = set(self._base_usages())
        collections, enumeration = observer.discover()
        registration = "not_updated"
        if collections is not None:
            desired = {usage for usage in collections if usage is not None} - base_usages
            if enumeration != "enumerated" or None in collections:
                # A failed lookup cannot prove that an existing usage disappeared.
                desired.update(self._observed_usages)
            registration = "unchanged"
            if desired != self._observed_usages:
                rows = [(page, usage, _RIDEV_INPUTSINK | _RIDEV_DEVNOTIFY, self._hwnd)
                        for page, usage in sorted(desired)]
                rows.extend((page, usage, _RIDEV_REMOVE, None)
                            for page, usage in sorted(self._observed_usages - desired))
                if _register_raw_input(user32, rows):
                    self._observed_usages = desired
                    registration = "updated"
                else:
                    registration = "batch_failed"
        observer.registered(stage, collections, enumeration, base_usages | self._observed_usages,
                            registration=registration)

    def _base_usages(self):
        return RAW_INPUT_USAGE_PAGES if self._device_path is not None else RAW_INPUT_USAGE_PAGES[:1]

    def set_physical_bindings(
        self, physical_bindings: Optional[Mapping[str, str]]
    ) -> None:
        """Replace physical signature overrides without changing actions.

        This is intentionally separate from semantic key bindings. A user
        can teach the decoder that an observed keyboard/HID signature means
        ``back`` while keeping the configured ``back`` action unchanged.
        """

        with self._physical_bindings_lock:
            self._physical_bindings = dict(physical_bindings or {})

    def set_raw_event_callback(self, callback: Optional[RawInputEventCallback]) -> None:
        """Replace the optional observability callback after construction.

        Keeping this setter separate preserves the physical-learning and
        diagnostic path without mixing it into logical button dispatch.
        """

        self._on_raw_event = callback

    def set_sourced_button_event_callback(
        self,
        callback: Optional[SourcedButtonEventCallback],
    ) -> None:
        """Expose the Raw Input transport that produced a logical edge."""

        self._on_sourced_button_event = callback

    def set_device_removed_callback(
        self,
        callback: Optional[DeviceRemovedCallback],
    ) -> None:
        """Receive loss of the selected Raw Input device on its owner thread."""

        self._on_device_removed = callback

    def set_input_corruption_callback(
        self,
        callback: Optional[InputCorruptionCallback],
    ) -> None:
        """Report malformed selected-device input without discarding state.

        The last known physical state is retained so a later real release can
        still be emitted. The owner cancels the current logical gesture and
        blocks it from rearming until that release arrives.
        """

        self._on_input_corruption = callback

    def set_physical_keyboard_tracking_lost_callback(
        self,
        callback: Optional[PhysicalKeyboardTrackingLostCallback],
    ) -> None:
        """Report loss of trustworthy non-RC003 keyboard state."""

        self._on_physical_keyboard_tracking_lost = callback

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(
        self,
        device_path: Optional[str],
        *,
        start_timeout: float = _DEFAULT_START_TIMEOUT_SECONDS,
        _run_target: Optional[Callable[[], None]] = None,
    ) -> None:
        """Starts the background message-loop thread scoped to
        ``device_path`` (the single device path the caller already resolved
        via enumerate_matching_device_paths + hid_identity.select_single_device_path).

        None explicitly selects keyboard-safety-only mode: register keyboard
        input, track physical ownership, and never decode a remote button.
        This mode needs no RC003 device or device selection.

        Fail-closed on startup timeout (XRBM-014 review round 2 P1 #3): a
        stall waiting for ``_ready_event`` used to be silently treated as
        success. ``start()`` now raises and best-effort tears down the
        half-started thread/window instead, so a caller never believes a
        listener is running when it never became ready.

        Fail-closed if already running (XRBM-018 RETRY 1 P1 #2): calling
        ``start()`` again while a previous listener is still active used to
        silently overwrite ``self._thread``, orphaning (leaking) the first
        thread/window with no way to ever stop it. It now raises instead.

        ``_run_target`` is a test-only injection seam (same pattern as
        win32_input.py's ``_sender``): production callers never pass it, so
        the real ``self._run`` (which needs ``ctypes.windll``, Windows-only)
        is used. Tests can pass a fake target that never signals ready, to
        deterministically exercise the startup-timeout path (a controlled
        block, not a race against how fast a real window/thread would
        start) without touching any Win32 API - see
        tests/test_raw_input_pure.py.
        """

        if self.is_running:
            raise RawInputUnavailableError(
                "Raw Input listener is already running; call stop() first"
            )
        if _run_target is None:
            _require_windows()
        self._device_path = device_path
        self._normalized_device_path = (
            hid_identity.normalize_device_path(device_path) if device_path is not None else None
        )
        self._selected_device_handles.clear()
        self._raw_input_header_healthy = True
        self._class_name = f"RemoteMicRC003RawInputWindow-{uuid.uuid4().hex}"
        self._stop_event.clear()
        self._ready_event.clear()
        self._start_error = None
        self._thread = threading.Thread(target=_run_target or self._run, daemon=True)
        self._thread.start()
        became_ready = self._ready_event.wait(timeout=start_timeout)
        if self._start_error is not None:
            error = self._start_error
            self._abandon_failed_start()
            raise error
        if not became_ready:
            self._abandon_failed_start()
            raise RawInputUnavailableError(
                f"Raw Input listener did not become ready within {start_timeout}s"
            )

    def _join_thread_or_report_alive(self) -> bool:
        """Joins ``self._thread`` with the stop-join timeout. Returns
        whether it actually exited. Never clears ``self._thread``/
        ``self._hwnd`` when the thread is still alive - see the class
        docstring's "Honest thread-liveness bookkeeping" note.
        """

        if self._thread is None:
            return True
        self._thread.join(timeout=_STOP_JOIN_TIMEOUT_SECONDS)
        if self._thread.is_alive():
            return False
        self._thread = None
        return True

    def _post_close_message(self) -> bool:
        return self._post_window_message(_WM_CLOSE)

    def _post_window_message(self, message, wparam=0) -> bool:
        """Post to the owner thread while preserving the full x64 window handle."""
        hwnd = self._hwnd
        if hwnd is None:
            return True
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        user32.PostMessageW.argtypes = (
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        user32.PostMessageW.restype = wintypes.BOOL
        try:
            posted = user32.PostMessageW(hwnd, message, wparam, 0)
        except Exception:
            return False
        return bool(posted)

    def _abandon_failed_start(self) -> None:
        """Best-effort cleanup for a start() that raised or timed out: never
        leave a thread/window behind that a later start()/is_running check
        could mistake for a live listener - unless the ``WM_CLOSE`` post
        itself failed or the thread genuinely would not stop, in which case
        ``is_running`` must keep reporting the truth (see the class
        docstring).
        """

        self._stop_event.set()
        posted = self._post_close_message()
        stopped = self._join_thread_or_report_alive()
        if posted and stopped:
            self._hwnd = None
        # else: leave self._thread/self._hwnd populated - start() already
        # raises regardless of this internal outcome (fail-closed), but
        # is_running must keep reporting the truth if the window/thread
        # genuinely didn't get torn down (a failed WM_CLOSE post or an
        # unjoined thread, either one).

    def stop(self) -> None:
        """Stops the listener, joins the background thread, and releases any
        stuck buttons. Safe to call repeatedly and safe to ``start()`` again
        afterwards (XRBM-014 review round 2 P1 #3: start/stop must be
        repeatable without leaking a thread).

        Raises ``RawInputUnavailableError`` if ``WM_CLOSE`` could not be
        posted (XRBM-019 P1 #1) or the background thread does not actually
        exit within the join timeout, instead of silently returning as if
        it had (XRBM-018 RETRY 1 P1 #2) - button state is only
        force-released once the thread is confirmed stopped, since that
        state is otherwise only safe to mutate from the listener thread
        itself. The join is still attempted with its full bounded timeout
        even when the post itself already failed, since the thread may
        still exit for an unrelated reason and the join is the only
        authoritative way to observe that.
        """

        self._stop_event.set()
        posted = self._post_close_message()
        stopped = self._join_thread_or_report_alive()
        if not posted or not stopped:
            reasons = []
            if not posted:
                reasons.append("WM_CLOSE could not be posted to the listener window")
            if not stopped:
                reasons.append(
                    f"the listener thread did not stop within {_STOP_JOIN_TIMEOUT_SECONDS}s"
                )
            raise RawInputUnavailableError(
                "Raw Input listener did not stop cleanly: " + "; ".join(reasons)
            )
        self._hwnd = None
        # Force-release any still-active buttons so nothing gets stuck down
        # on disconnect/shutdown, mirroring the previous hidapi adapter's
        # cleanup guarantee. Only reached once the listener thread is
        # confirmed to have actually stopped touching this state.
        self._release_all()

    def _release_all(self) -> None:
        active_buttons = self._clear_active_state()
        for button, source, windows_button in active_buttons:
            self._emit_button_event(
                button,
                False,
                source,
                windows_button,
            )

    def _clear_active_state(
        self,
    ) -> List[Tuple[str, str, Optional[str]]]:
        active_hid_buttons = self._active_hid_buttons
        active_keyboard_buttons = self._active_keyboard_buttons
        active_buttons = active_hid_buttons | active_keyboard_buttons
        logical_button_sources = dict(self._logical_button_sources)
        logical_button_windows_buttons = dict(
            self._logical_button_windows_buttons
        )
        self._active_hid_usages = frozenset()
        self._active_hid_buttons = frozenset()
        self._active_keyboard_buttons = frozenset()
        self._active_hid_usage_buttons.clear()
        self._active_keyboard_signature_buttons.clear()
        self._logical_button_sources.clear()
        self._logical_button_windows_buttons.clear()
        self._selected_device_handles.clear()
        return [
            (
                button,
                logical_button_sources.get(
                    button,
                    "hid" if button in active_hid_buttons else "keyboard",
                ),
                logical_button_windows_buttons.get(button),
            )
            for button in sorted(active_buttons)
        ]

    def _handle_device_change(self, wparam, lparam) -> None:
        raw_handle = getattr(lparam, "value", lparam)
        device_handle = int(raw_handle or 0)
        observer = self._button_observer
        if observer is not None and device_handle:
            try:
                path = _get_device_name(ctypes.windll.user32, device_handle, 0x20000007)
                if observer.matches_path(path) or (not path and int(wparam) == _GIDC_REMOVAL):
                    self._sync_button_observation("device_change", ctypes.windll.user32)
            except Exception:
                observer.snapshot("device_change_failed")
        if int(wparam) != _GIDC_REMOVAL:
            return
        remove_physical_keyboard_device(device_handle)
        if not device_handle or device_handle not in self._selected_device_handles:
            return

        self._notify_input_ownership_lost()

    def _notify_input_ownership_lost(self) -> None:
        """Cancel active state when the selected input stream disappears."""

        callback = self._on_device_removed
        if callback is None:
            self._release_all()
            return
        self._clear_active_state()
        try:
            callback()
        except Exception:
            pass

    def _notify_input_corruption(self, reason: str) -> None:
        callback = self._on_input_corruption
        if callback is None:
            return
        try:
            callback(reason)
        except BaseException:
            pass

    def _notify_physical_keyboard_tracking_lost(self, reason: str) -> None:
        callback = self._on_physical_keyboard_tracking_lost
        if callback is None:
            return
        try:
            callback(reason)
        except BaseException:
            pass

    def _reject_physical_keyboard_tracking(self, reason: str) -> None:
        if _mark_physical_keyboard_tracker_unhealthy():
            try:
                self._notify_physical_keyboard_tracking_lost(reason)
            finally:
                _clear_physical_keyboard_snapshot()

    def _reject_raw_input_header(self) -> None:
        if not self._raw_input_header_healthy:
            return
        self._raw_input_header_healthy = False
        if self._on_input_corruption is None:
            self._release_all()
        else:
            self._clear_active_state()
            self._notify_input_corruption("raw_input_header_unavailable")
        self._reject_physical_keyboard_tracking(
            "raw_input_header_unavailable"
        )

    def _emit_button_event(
        self,
        button: str,
        is_pressed: bool,
        source: str,
        windows_button: Optional[str] = None,
    ) -> None:
        callback = self._on_sourced_button_event
        if callback is not None:
            callback(button, is_pressed, source, windows_button)
            return
        self._on_button_event(button, is_pressed)

    def _update_source_button(
        self,
        source: str,
        button: str,
        is_pressed: bool,
        windows_button: Optional[str],
    ) -> None:
        """Update one input source and emit only a logical button edge.

        Windows may expose one physical RC003 button through both the
        translated keyboard path and the raw HID path.  It can also deliver
        repeated keyboard key-down messages while a key is held.  Keep the
        source-specific state, then compare the union before/after the
        update.  The mapped action therefore sees one press and one release
        for one physical hold, without a timing threshold that could eat a
        legitimate quick second press.
        """

        before = self._active_keyboard_buttons | self._active_hid_buttons
        if source == "keyboard":
            # The signature table is the authoritative keyboard state. Two
            # observed signatures may intentionally map to the same logical
            # button; releasing either one must not release that button while
            # the other signature is still physically down.
            self._active_keyboard_buttons = frozenset(
                candidate
                for candidate in self._active_keyboard_signature_buttons.values()
                if candidate
            )
        elif source == "hid":
            if is_pressed:
                self._active_hid_buttons = self._active_hid_buttons | {button}
            else:
                self._active_hid_buttons = self._active_hid_buttons - {button}
        else:
            raise ValueError(f"unknown Raw Input source: {source!r}")

        after = self._active_keyboard_buttons | self._active_hid_buttons
        was_active = button in before
        is_active = button in after
        if not was_active and is_active:
            self._logical_button_sources[button] = source
            self._logical_button_windows_buttons[button] = windows_button
            self._emit_button_event(
                button,
                True,
                source,
                windows_button,
            )
        elif was_active and not is_active:
            owner = self._logical_button_sources.pop(button, source)
            original_windows_button = self._logical_button_windows_buttons.pop(
                button,
                windows_button,
            )
            self._emit_button_event(
                button,
                False,
                owner,
                original_windows_button,
            )

    # -- background thread: window creation + message loop ----------------

    def _run(self) -> None:
        # Declared before the try block so the except handler and the
        # post-message-loop cleanup can both safely reference them
        # regardless of exactly how far startup got (XRBM-018 RETRY 1 P1
        # #2: the class, if ever registered, must always be unregistered
        # once its window is gone, on every exit path).
        hinstance = None
        class_registered = False
        observer = self._button_observer
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

            # Pointer-sized LRESULT (XRBM-014 review round 2 P1 #8): the
            # window procedure's return type - and DefWindowProcW's/
            # DispatchMessageW's - is a pointer-sized signed integer, not
            # ``ctypes.c_long`` (which ctypes treats as a 32-bit ``int`` on
            # Windows regardless of process bitness). A callback declared
            # with the wrong (narrower) restype corrupts how ctypes marshals
            # the return value back across the callback thunk on x64.
            LRESULT = ctypes.c_ssize_t

            WNDPROC = ctypes.WINFUNCTYPE(
                LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
            )
            wndproc = WNDPROC(self._wndproc)
            # ctypes does not keep the callback thunk alive on its own;
            # losing this reference while Windows can still call back into
            # it (any time up to DestroyWindow) would crash the process.
            self._wndproc_keepalive = wndproc

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                ]

            # Explicit argtypes/restype (XRBM-014 review round 2 P1 #8)
            # rather than ctypes defaults, which assume a 32-bit ``int``
            # return and can marshal pointer-sized handles/results
            # incorrectly on 64-bit Windows.
            kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE

            user32.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
            user32.RegisterClassW.restype = wintypes.ATOM

            user32.CreateWindowExW.argtypes = (
                wintypes.DWORD,
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.DWORD,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.HWND,
                wintypes.HMENU,
                wintypes.HINSTANCE,
                wintypes.LPVOID,
            )
            user32.CreateWindowExW.restype = wintypes.HWND

            user32.DefWindowProcW.argtypes = (
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            )
            user32.DefWindowProcW.restype = LRESULT

            user32.DestroyWindow.argtypes = (wintypes.HWND,)
            user32.DestroyWindow.restype = wintypes.BOOL

            user32.PostQuitMessage.argtypes = (ctypes.c_int,)
            user32.PostQuitMessage.restype = None

            user32.GetMessageW.argtypes = (
                ctypes.POINTER(wintypes.MSG),
                wintypes.HWND,
                wintypes.UINT,
                wintypes.UINT,
            )
            user32.GetMessageW.restype = ctypes.c_int

            user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
            user32.TranslateMessage.restype = wintypes.BOOL

            user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
            user32.DispatchMessageW.restype = LRESULT

            user32.UnregisterClassW.argtypes = (wintypes.LPCWSTR, wintypes.HINSTANCE)
            user32.UnregisterClassW.restype = wintypes.BOOL

            # A fresh, unique class name every start() call (see class
            # docstring) - never the same literal across restarts, so this
            # RegisterClassW call can never collide with a still-registered
            # class from a previous run.
            class_name = self._class_name
            hinstance = kernel32.GetModuleHandleW(None)
            wndclass = WNDCLASSW(
                style=0,
                lpfnWndProc=wndproc,
                cbClsExtra=0,
                cbWndExtra=0,
                hInstance=hinstance,
                hIcon=None,
                hCursor=None,
                hbrBackground=None,
                lpszMenuName=None,
                lpszClassName=class_name,
            )
            if not user32.RegisterClassW(ctypes.byref(wndclass)):
                raise RawInputUnavailableError(
                    "RegisterClassW failed for the Raw Input listener window"
                )
            class_registered = True

            self._hwnd = user32.CreateWindowExW(
                0, class_name, class_name, 0, 0, 0, 0, 0,
                _HWND_MESSAGE, None, hinstance, None,
            )
            if not self._hwnd:
                raise RawInputUnavailableError("CreateWindowExW failed for the Raw Input listener window")

            flags = _RIDEV_INPUTSINK | _RIDEV_DEVNOTIFY
            rows = [(page, usage, flags, self._hwnd) for page, usage in self._base_usages()]
            if not _register_raw_input(user32, rows):
                raise RawInputUnavailableError("RegisterRawInputDevices failed")

            _set_physical_keyboard_tracker_active(True)

        except BaseException as exc:  # noqa: BLE001 - surfaced to start()
            # A failure after CreateWindowExW already succeeded (e.g.
            # RegisterRawInputDevices) must not leak the window: _run()
            # returns without ever reaching the message loop below on this
            # path, so nothing else will ever destroy it.
            if self._hwnd is not None:
                try:
                    user32.DestroyWindow(self._hwnd)
                except Exception:
                    pass
                self._hwnd = None
            # Same reasoning for the class itself (XRBM-018 RETRY 1 P1 #2):
            # RegisterClassW may have succeeded even though a later step
            # failed, and this thread is about to exit without ever
            # reaching the post-loop cleanup below.
            if class_registered:
                try:
                    user32.UnregisterClassW(class_name, hinstance)
                except Exception:
                    pass
            _set_physical_keyboard_tracker_active(False)
            self._start_error = exc
            self._ready_event.set()
            return

        self._ready_event.set()

        if observer is not None:
            try:
                self._sync_button_observation("registered", user32)
            except Exception:
                observer.snapshot("observation_setup_failed")

        msg = wintypes.MSG()
        unexpected_exit = False
        try:
            while not self._stop_event.is_set():
                try:
                    result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if result < 0:
                        unexpected_exit = True
                        break
                    if result == 0:
                        unexpected_exit = not self._stop_event.is_set()
                        break
                    user32.TranslateMessage(ctypes.byref(msg))
                    self._message_time = int(msg.time)
                    try:
                        user32.DispatchMessageW(ctypes.byref(msg))
                    finally:
                        self._message_time = None
                except BaseException:  # noqa: BLE001 - thread must fail closed
                    unexpected_exit = not self._stop_event.is_set()
                    break
        finally:
            # Fallback only: the normal stop() path already clears self._hwnd
            # from the WM_DESTROY handler below. This covers a failed message
            # loop that never went through WM_CLOSE/WM_DESTROY.
            if self._hwnd is not None:
                try:
                    user32.DestroyWindow(self._hwnd)
                except Exception:
                    pass
                self._hwnd = None

            if class_registered:
                try:
                    user32.UnregisterClassW(class_name, hinstance)
                except Exception:
                    pass

            tracking_lost = _mark_physical_keyboard_tracker_unhealthy()
            if observer is not None:
                try:
                    rows = [(page, usage, _RIDEV_REMOVE, None)
                            for page, usage in sorted(self._observed_usages)]
                    if rows and not _register_raw_input(user32, rows):
                        observer.snapshot("observation_unregister_failed")
                except Exception:
                    observer.snapshot("observation_unregister_failed")
                finally:
                    self._observed_usages.clear()
                if unexpected_exit:
                    observer.registered("listener_unavailable", None, "not_run", set(), registration="not_updated")
                self.report_button_observation("listener_exited" if unexpected_exit else "listener_stopped",
                                               end_connection=True)
            with self._observation_command_lock:
                self._observation_commands.clear()
            if unexpected_exit:
                if tracking_lost:
                    self._notify_physical_keyboard_tracking_lost(
                        "raw_input_listener_exited"
                    )
                if self._on_input_corruption is None:
                    self._release_all()
                else:
                    self._clear_active_state()
                    self._notify_input_corruption(
                        "raw_input_listener_exited"
                    )
            _set_physical_keyboard_tracker_active(False)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        import ctypes

        if msg == _WM_BUTTON_OBSERVATION_COMMAND:
            with self._observation_command_lock:
                command = self._observation_commands.pop(int(wparam), None)
            if command is not None:
                kind, options, done = command
                try:
                    self._apply_button_observation(kind, options)
                    done.set()
                except Exception:
                    self.report_button_observation("observation_command_failed")
            return 0
        if msg == _WM_INPUT:
            try:
                self._handle_raw_input(lparam)
            except BaseException:
                pass  # never let a decode error kill the message loop
            return 0
        if msg == _WM_INPUT_DEVICE_CHANGE:
            try:
                self._handle_device_change(wparam, lparam)
            except Exception:
                pass  # device loss must not terminate the message loop
            return 0
        if msg == _WM_REFRESH_BUTTON_OBSERVATION:
            if not self._stop_event.is_set():
                try:
                    self._sync_button_observation("receiver_ready", ctypes.windll.user32)
                except Exception:
                    self.report_button_observation("observation_refresh_failed")
            return 0
        if msg == _WM_CLOSE:
            # DestroyWindow synchronously delivers WM_DESTROY to this same
            # wndproc (on this same thread) before returning - see the
            # WM_DESTROY branch below for where PostQuitMessage actually
            # happens, which is the Windows-sanctioned replacement for
            # posting WM_QUIT directly (not associated with any window, and
            # documented as invalid to PostMessage).
            ctypes.windll.user32.DestroyWindow(hwnd)  # type: ignore[attr-defined]
            return 0
        if msg == _WM_DESTROY:
            self._hwnd = None
            ctypes.windll.user32.PostQuitMessage(0)  # type: ignore[attr-defined]
            return 0
        return ctypes.windll.user32.DefWindowProcW(hwnd, msg, wparam, lparam)  # type: ignore[attr-defined]

    def _is_selected_device_path(self, normalized_device_path: str) -> bool:
        return (self._normalized_device_path is not None
                and normalized_device_path == self._normalized_device_path)

    def _handle_raw_input(self, lparam, *, _user32=None) -> None:
        import ctypes
        from ctypes import wintypes

        observer = self._button_observer
        observed_run = observer.receiver_run if observer is not None else None

        RID_INPUT = 0x10000003
        RID_HEADER = 0x10000005
        RIDI_DEVICENAME = 0x20000007
        RIM_TYPEMOUSE = 0
        RIM_TYPEKEYBOARD = 1
        RIM_TYPEHID = 2
        UINT_ERROR = 0xFFFFFFFF

        if not self._raw_input_header_healthy:
            return

        user32 = _user32 or ctypes.windll.user32  # type: ignore[attr-defined]
        user32.GetRawInputData.argtypes = (
            wintypes.HANDLE,
            wintypes.UINT,
            wintypes.LPVOID,
            ctypes.POINTER(wintypes.UINT),
            wintypes.UINT,
        )
        user32.GetRawInputData.restype = ctypes.c_uint

        class RAWINPUTHEADER(ctypes.Structure):
            _fields_ = [
                ("dwType", wintypes.DWORD),
                ("dwSize", wintypes.DWORD),
                ("hDevice", wintypes.HANDLE),
                ("wParam", wintypes.WPARAM),
            ]

        header_size = ctypes.sizeof(RAWINPUTHEADER)
        header_probe = RAWINPUTHEADER()
        probe_bytes = wintypes.UINT(header_size)
        probe_written = user32.GetRawInputData(
            lparam,
            RID_HEADER,
            ctypes.byref(header_probe),
            ctypes.byref(probe_bytes),
            header_size,
        )
        if probe_written == UINT_ERROR or probe_written != header_size:
            # A failed RID_HEADER probe means no following packet can be
            # attributed safely. Disable this listener generation until it
            # is restarted instead of continuing with stale ownership.
            self._reject_raw_input_header()
            return

        raw_handle = getattr(header_probe.hDevice, "value", header_probe.hDevice)
        device_handle = int(raw_handle or 0)
        packet_type = int(header_probe.dwType)
        if device_handle == 0:
            # SendInput and other unattributed packets cannot prove physical
            # ownership and must never enter the device-scoped state.
            return
        selected_handle = (
            device_handle in self._selected_device_handles
        )
        device_path = _get_device_name(
            user32,
            header_probe.hDevice,
            RIDI_DEVICENAME,
        )
        if not device_path:
            if selected_handle:
                self._notify_input_corruption("selected_device_name_unavailable")
            if packet_type == RIM_TYPEKEYBOARD:
                self._reject_physical_keyboard_tracking(
                    "physical_keyboard_device_name_unavailable"
                )
            return
        normalized_device_path = hid_identity.normalize_device_path(device_path)
        selected_device = self._is_selected_device_path(normalized_device_path)
        rc003_device = hid_identity.device_path_matches_rc003(device_path)
        physical_keyboard = (
            packet_type == RIM_TYPEKEYBOARD
            and not selected_device
            and not rc003_device
        )
        observed_collection = 0
        if observer is not None and packet_type in (RIM_TYPEKEYBOARD, RIM_TYPEHID):
            try:
                observed_collection = observer.collection(device_path)
            except Exception:
                observer.snapshot("collection_error")
        if (observed_collection and self._message_time is not None
                and self._observation_boundary_time is not None
                and ctypes.c_int32(self._message_time - self._observation_boundary_time).value <= 0):
            # Posted commands can precede older hardware input in GetMessage.
            # Keep that timing ambiguity out of both key counts and fallback actions.
            observer.record(observed_collection, "connection_boundary_packet", run=observed_run)
            observed_collection = 0
        if not selected_device and not physical_keyboard and not observed_collection:
            return
        if selected_device:
            self._selected_device_handles.add(device_handle)

        stamp = time.monotonic()
        if observed_collection and observer.on_private_report is not None and self._message_time is not None:
            # Convert the Windows queue time into the clock used by the
            # primary path, so a delayed raw press cannot repeat an old action.
            age = max(0, ctypes.c_int32(ctypes.windll.kernel32.GetTickCount() - self._message_time).value)
            stamp -= age / 1000

        def rejected(reason):
            if observed_collection:
                observer.record(observed_collection, reason, run=observed_run)
                observer.interrupt_private_report(observed_collection, observed_run, stamp)
            if selected_device:
                self._notify_input_corruption("raw_input_" + reason)
            elif physical_keyboard:
                self._reject_physical_keyboard_tracking("physical_keyboard_" + reason)

        size = wintypes.UINT(0)
        size_result = user32.GetRawInputData(
            lparam,
            RID_INPUT,
            None,
            ctypes.byref(size),
            header_size,
        )
        if size_result != 0 or size.value < header_size:
            rejected("size_unavailable")
            return
        if observed_collection and not selected_device and not physical_keyboard and size.value > 4096:
            rejected("packet_too_large")
            return
        buffer = ctypes.create_string_buffer(size.value)
        written = user32.GetRawInputData(
            lparam,
            RID_INPUT,
            buffer,
            ctypes.byref(size),
            header_size,
        )
        if written == UINT_ERROR or written != size.value:
            rejected("packet_truncated")
            return

        try:
            header = RAWINPUTHEADER.from_buffer_copy(buffer, 0)
        except (TypeError, ValueError):
            rejected("header_invalid")
            return
        packet_handle = getattr(header.hDevice, "value", header.hDevice)
        if (
            int(packet_handle or 0) != device_handle
            or int(header.dwSize) != int(size.value)
            or int(header.dwType) != packet_type
        ):
            rejected("header_mismatch")
            return

        body = bytes(buffer.raw[header_size:])

        if observed_collection:
            try:
                observer.input(observed_collection, packet_type, body, run=observed_run, stamp=stamp)
            except Exception:
                observer.snapshot("report_observation_failed")
        try:
            if header.dwType == RIM_TYPEKEYBOARD:
                if selected_device:
                    self._handle_keyboard_body(body, device_path=device_path)
                else:
                    self._handle_physical_keyboard_body(
                        body,
                        device_handle=device_handle,
                    )
            elif header.dwType == RIM_TYPEHID and selected_device:
                self._handle_hid_body(body, device_path=device_path)
            elif header.dwType == RIM_TYPEMOUSE and selected_device:
                return  # RC003 has no mouse-usage buttons in this candidate
        except BaseException:
            if selected_device:
                self._notify_input_corruption("raw_input_handler_exception")
            else:
                self._reject_physical_keyboard_tracking(
                    "physical_keyboard_handler_exception"
                )
            raise

    def _handle_physical_keyboard_body(
        self,
        body: bytes,
        *,
        device_handle: int,
    ) -> None:
        import struct

        if len(body) < 16:
            self._reject_physical_keyboard_tracking(
                "physical_keyboard_body_too_short"
            )
            return
        make_code, flags, _reserved, vkey, message, _extra = struct.unpack_from(
            "<HHHHII", body, 0
        )
        if message not in (
            _WM_KEYDOWN,
            _WM_KEYUP,
            _WM_SYSKEYDOWN,
            _WM_SYSKEYUP,
        ):
            self._reject_physical_keyboard_tracking(
                "physical_keyboard_message_invalid"
            )
            return
        message_is_release = message in (_WM_KEYUP, _WM_SYSKEYUP)
        flags_is_release = bool(flags & _RI_KEY_BREAK)
        if message_is_release != flags_is_release:
            self._reject_physical_keyboard_tracking(
                "physical_keyboard_edge_mismatch"
            )
            return
        record_physical_keyboard_event(
            device_handle,
            vkey=vkey,
            make_code=make_code,
            flags=flags,
            message=message,
        )

    def _handle_keyboard_body(
        self, body: bytes, *, device_path: Optional[str] = None
    ) -> None:
        import struct

        # RAWKEYBOARD: MakeCode(u16), Flags(u16), Reserved(u16), VKey(u16),
        # Message(u32), ExtraInformation(u32) - little-endian.
        if len(body) < 16:
            self._notify_input_corruption("keyboard_body_too_short")
            return
        _make_code, flags, _reserved, vkey, message, _extra = struct.unpack_from(
            "<HHHHII", body, 0
        )
        default_button = KEYBOARD_VK_TO_BUTTON.get(vkey)
        if default_button is None and vkey == 0xFF:
            default_button = KEYBOARD_MAKECODE_TO_BUTTON.get(_make_code)
        WM_KEYUP = 0x0101
        WM_SYSKEYUP = 0x0105
        is_pressed = message not in (WM_KEYUP, WM_SYSKEYUP)
        event = RawInputEvent(
            source="keyboard",
            is_pressed=is_pressed,
            button_id=default_button,
            windows_button_id=default_button,
            vkey=vkey,
            make_code=_make_code,
            flags=flags,
            message=message,
            device_path=device_path,
        )
        signature = physical_signature(event)
        if is_pressed:
            if signature in self._active_keyboard_signature_buttons:
                button = self._active_keyboard_signature_buttons[signature]
            else:
                button = self._resolve_button(event, default_button)
                self._active_keyboard_signature_buttons[signature] = button
        else:
            if signature in self._active_keyboard_signature_buttons:
                button = self._active_keyboard_signature_buttons.pop(signature)
            else:
                button = self._resolve_button(event, default_button)
        if button != event.button_id:
            event = replace(event, button_id=button)
        self._emit_raw_event(event)
        if button is None:
            return
        self._update_source_button(
            "keyboard",
            button,
            is_pressed,
            default_button,
        )

    def _handle_hid_body(
        self, body: bytes, *, device_path: Optional[str] = None
    ) -> None:
        try:
            reports = hid_identity.parse_rawinput_hid_payload(body)
        except ValueError as exc:
            # Keep malformed input visible to the capture path. It cannot be
            # mapped, but losing it here makes a report-shape mismatch look
            # exactly like a dead button.
            self._emit_raw_event(
                RawInputEvent(
                    source="hid",
                    is_pressed=False,
                    report=body,
                    device_path=device_path,
                    decode_error=str(exc),
                )
            )
            self._notify_input_corruption("hid_payload_invalid")
            return
        for report in reports:
            try:
                current = hid_identity.decode_report_usages(report)
            except ValueError as exc:
                self._emit_raw_event(
                    RawInputEvent(
                        source="hid",
                        is_pressed=False,
                        report=report,
                        device_path=device_path,
                        decode_error=str(exc),
                    )
                )
                self._notify_input_corruption("hid_report_invalid")
                continue
            pressed, released = hid_identity.diff_usages(
                self._active_hid_usages, current
            )
            previous_hid_buttons = self._active_hid_buttons
            previous_usage_buttons = dict(self._active_hid_usage_buttons)
            current_usage_buttons = {
                usage: (
                    previous_usage_buttons[usage]
                    if usage in previous_usage_buttons
                    else self._button_for_hid_usage(usage, report, device_path)
                )
                for usage in current
            }
            current_hid_buttons = frozenset(
                button
                for button in current_usage_buttons.values()
                if button
            )
            previous_logical_buttons = (
                self._active_keyboard_buttons | previous_hid_buttons
            )
            current_logical_buttons = (
                self._active_keyboard_buttons | current_hid_buttons
            )
            self._active_hid_usages = current
            self._active_hid_buttons = current_hid_buttons
            self._active_hid_usage_buttons = current_usage_buttons
            for usage in sorted(released):
                button = previous_usage_buttons.get(usage)
                self._emit_raw_event(self._hid_edge_event(
                    usage,
                    False,
                    button,
                    hid_identity.usage_to_button(usage),
                    report,
                    device_path,
                ))
                if (
                    button
                    and button in previous_logical_buttons
                    and button not in current_logical_buttons
                ):
                    owner = self._logical_button_sources.pop(button, "hid")
                    windows_button = self._logical_button_windows_buttons.pop(
                        button,
                        hid_identity.usage_to_button(usage),
                    )
                    self._emit_button_event(
                        button,
                        False,
                        owner,
                        windows_button,
                    )
            for usage in sorted(
                pressed,
                key=lambda candidate: (
                    current_usage_buttons.get(candidate)
                    not in key_mapping.COMBO_MODIFIER_BUTTON_IDS,
                    candidate,
                ),
            ):
                button = current_usage_buttons.get(usage)
                self._emit_raw_event(self._hid_edge_event(
                    usage,
                    True,
                    button,
                    hid_identity.usage_to_button(usage),
                    report,
                    device_path,
                ))
                if (
                    button
                    and button in current_logical_buttons
                    and button not in previous_logical_buttons
                ):
                    self._logical_button_sources[button] = "hid"
                    windows_button = hid_identity.usage_to_button(usage)
                    self._logical_button_windows_buttons[button] = windows_button
                    self._emit_button_event(
                        button,
                        True,
                        "hid",
                        windows_button,
                    )

    def _resolve_button(
        self, event: RawInputEvent, default_button: Optional[str]
    ) -> Optional[str]:
        with self._physical_bindings_lock:
            return self._physical_bindings.get(
                physical_signature(event),
                default_button,
            )

    def _button_for_hid_usage(
        self, usage: int, report: bytes, device_path: Optional[str]
    ) -> Optional[str]:
        default_button = hid_identity.usage_to_button(usage)
        probe = RawInputEvent(
            source="hid",
            is_pressed=True,
            button_id=default_button,
            windows_button_id=default_button,
            report=report,
            usages=(usage,),
            device_path=device_path,
        )
        return self._resolve_button(probe, default_button)

    @staticmethod
    def _hid_edge_event(
        usage: int,
        is_pressed: bool,
        button: Optional[str],
        windows_button: Optional[str],
        report: bytes,
        device_path: Optional[str],
    ) -> RawInputEvent:
        return RawInputEvent(
            source="hid",
            is_pressed=is_pressed,
            button_id=button,
            windows_button_id=windows_button,
            report=report,
            usages=(usage,),
            device_path=device_path,
        )

    def _emit_raw_event(self, event: RawInputEvent) -> None:
        if self._on_raw_event is None:
            return
        try:
            self._on_raw_event(event)
        except Exception:
            # Observability must never terminate the Raw Input message loop.
            pass
