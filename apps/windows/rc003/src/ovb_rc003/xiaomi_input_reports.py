"""Xiaomi HID usage mapping and input states shared with the desktop."""
from enum import Enum

from .device_profile import BUTTON_USAGE_IDS


BACK_USAGE = 0x00F1
VOLUME_UP_USAGE = 0x0080
VOLUME_DOWN_USAGE = 0x0081
MISSING_USAGE_TO_BUTTON = {
    BACK_USAGE: "back",
    VOLUME_UP_USAGE: "volume_up",
    VOLUME_DOWN_USAGE: "volume_down",
}

TAP_USAGE_TO_BUTTON = dict(MISSING_USAGE_TO_BUTTON)
for _usage, _button in BUTTON_USAGE_IDS.items():
    TAP_USAGE_TO_BUTTON.setdefault(_usage, _button)

# Direction usages translated by Windows, expressed as
# (virtual-key, scan code, extended). The embedded navigator uses this exact
# identity to suppress only the leaked RC003 legacy edge while keeping the
# replacement SendInput edge and ordinary keyboards independent.
TAP_DIRECTION_USAGE_TO_KEY = {
    0x004F: (0x27, 0x4D, True),  # right
    0x0050: (0x25, 0x4B, True),  # left
    0x0051: (0x28, 0x50, True),  # down
    0x0052: (0x26, 0x48, True),  # up
}

class HidTapState(str, Enum):
    DISABLED = "disabled_non_windows"
    UNAVAILABLE = "unavailable_gadget_not_verified"
    VERIFIED_NOT_STARTED = "verified_not_started"
    STARTING = "starting"
    WAITING_HOST = "waiting_for_rc003_host"
    INJECTING = "injecting"
    RECOVERING = "recovering"
    WAITING_CONNECTION = "waiting_for_gadget_connection"
    ATTACHED_WAITING_IO = "attached_waiting_for_hid_io"
    READY = "ready"
    UNHEALTHY = "unhealthy"
    RESTART_REQUIRED = "restart_required"
    SHARED_HOST = "selected_device_shared_host"
    AUTHORIZATION_CANCELLED = "authorization_cancelled"
    AUTHORIZATION_FAILED = "authorization_failed"
    FAILED = "failed"
    STOPPED = "stopped"
