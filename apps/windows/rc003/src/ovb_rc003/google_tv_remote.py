"""Device-reported Google TV Remote (18d1:9451:0105) identity and selectors.

This broadcast name is not proof of Google manufacture or of a chip model.

Windows preparsed HID metadata, read on 2026-11-02, declares report 2 as
two selector bytes. They are array indexes, not Consumer usage values or
a bit mask. Physical Up was independently observed as 02 01 00.
Microphone input belongs to the ATVV control channel, never ordinary mappings.
"""
from __future__ import annotations

from . import hid_identity, remote_layout, remote_selection

BLUETOOTH_NAME = "Google TV Remote"
_HARDWARE = "{00001812-0000-1000-8000-00805f9b34fb}_dev_vid&0218d1_pid&9451_rev&0105_"
_SELECTORS = {
    1: "up", 2: "down", 3: "left", 4: "right", 5: "ok",
    6: "back", 7: "home", 8: "mic", 9: "volume_mute",
    10: "youtube", 11: "netflix", 12: "power", 13: "input_source",
}


def matches_path(path):
    return isinstance(path, str) and _HARDWARE in path.casefold()


def selected_paths(entity, *, enumerate_paths=None, resolve=None):
    """Only the selected container and the verified two HID collections."""
    from . import raw_input_windows
    enumerate_paths = enumerate_paths or raw_input_windows.enumerate_matching_device_paths
    resolve = resolve or remote_selection.raw_path_key
    found = {}
    for path in enumerate_paths(matches=matches_path):
        if not matches_path(path):
            continue
        try:
            if resolve(path) != entity:
                continue
        except (OSError, remote_selection.SelectionError):
            continue
        folded = path.casefold()
        collection = "consumer" if "&col02#" in folded else "keyboard" if "&col01#" in folded else None
        if collection is None or collection in found:
            raise ValueError("ambiguous_google_tv_input")
        found[collection] = path
    if "consumer" not in found:
        raise ValueError("google_tv_input_unavailable")
    return found


def ordinary_report(report):
    """Normalize this model's selector array to the existing eight-byte core."""
    if not isinstance(report, bytes) or len(report) != 3 or report[0] != 2:
        raise ValueError("unsupported_google_tv_report")
    selectors = set(report[1:]) - {0}
    if not selectors <= _SELECTORS.keys():
        raise ValueError("unknown_google_tv_selector")
    buttons = {_SELECTORS[value] for value in selectors} - {"mic"}
    if len(buttons) > 1:
        raise ValueError("ambiguous_google_tv_buttons")
    code = remote_layout.CHROMECAST_REPORT_CODES[next(iter(buttons))] if buttons else 0
    return bytes((code, 0, 0, 0, 0, 0, 0, 0))


def normalized_paths(paths):
    return frozenset(hid_identity.normalize_device_path(path) for path in paths.values())
