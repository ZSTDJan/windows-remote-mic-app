"""设备身份与 HID 报告解码（纯逻辑，可在没有硬件时单元测试）。

两款遥控器在 macOS 上都会作为 BLE HID 键盘出现在 IOHID 里，可以被 hidapi
直接打开并读取原始输入报告。这里定义：

* 设备身份：蓝牙名、VID/PID；
* RC003 报告布局：7 字节 ``01 + 3×uint16 LE usage``（也兼容 9 字节前缀形式）；
* Chromecast 报告布局：8 字节，首字节为按键码（0 = 松开），其余为 0；
  另兼容 2 字节 Consumer Control usage 形式；
* usage/按键码 -> 统一按键名 的映射表。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Optional, Tuple

# ---------------------------------------------------------------- 设备身份

XIAOMI_RC003 = "xiaomi-rc003"
CHROMECAST_REMOTE = "chromecast-remote"

XIAOMI_VID = 0x2717
XIAOMI_PID = 0x32B8
GOOGLE_VID = 0x18D1
GOOGLE_PID = 0x9450
GOOGLE_PIDS = (0x9450, 0x9452, 0x9453)


@dataclass(frozen=True)
class DeviceProfile:
    id: str
    display_name: str
    hid_vendor_id: int
    hid_product_id: int
    bluetooth_names: Tuple[str, ...]
    report_kind: str  # "rc003" | "chromecast"
    buttons: Tuple[str, ...]
    voice_max_seconds: float
    extra_hid_product_ids: Tuple[int, ...] = ()

    def matches_name(self, name: Optional[str]) -> bool:
        if not name:
            return False
        folded = " ".join(name.split()).casefold()
        return any(folded == candidate.casefold() for candidate in self.bluetooth_names)


RC003_BUTTONS = (
    "mic", "back", "ok", "tv", "home", "right", "left", "down", "up",
    "menu", "power", "volume_mute", "volume_up", "volume_down",
)

CHROMECAST_BUTTONS = (
    "power", "menu", "up", "down", "left", "right", "ok", "volume_mute", "home",
    "back", "volume_up", "volume_down", "youtube", "netflix", "input_source",
    "mic",
)

PROFILES: Dict[str, DeviceProfile] = {
    XIAOMI_RC003: DeviceProfile(
        id=XIAOMI_RC003,
        display_name="小米遥控器 2 Pro",
        hid_vendor_id=XIAOMI_VID,
        hid_product_id=XIAOMI_PID,
        bluetooth_names=("MI RC", "Xiaomi Bluetooth Remote 2 Pro", "小米蓝牙语音遥控器"),
        report_kind="rc003",
        buttons=RC003_BUTTONS,
        voice_max_seconds=60.0,
    ),
    CHROMECAST_REMOTE: DeviceProfile(
        id=CHROMECAST_REMOTE,
        display_name="谷歌 Chromecast 遥控器",
        hid_vendor_id=GOOGLE_VID,
        hid_product_id=GOOGLE_PID,
        bluetooth_names=(
            "Chromecast Remote",
            "Gigaset G-tag",
            "Chromecast Voice Remote",
            "Google TV Remote",
            "Google TV Streamer Remote",
        ),
        report_kind="chromecast",
        buttons=CHROMECAST_BUTTONS,
        voice_max_seconds=15.0,
        extra_hid_product_ids=(0x9452, 0x9453),
    ),
}

# ---------------------------------------------------------- RC003 HID usage

HID_USAGE_PAGE_KEYBOARD = 0x07

RC003_USAGE_TO_BUTTON: Dict[int, str] = {
    0x003E: "mic",        # 部分固件把话筒键报成 F5
    0x00F1: "back",
    0x0028: "ok",
    0x0035: "tv",
    0x004A: "home",
    0x004F: "right",
    0x0050: "left",
    0x0051: "down",
    0x0052: "up",
    0x0065: "menu",
    0x0066: "power",
    0x007F: "volume_mute",
    0x0080: "volume_up",
    0x0081: "volume_down",
}

# ------------------------------------------------- Chromecast 报告按键码

CHROMECAST_CODE_TO_BUTTON: Dict[int, str] = {
    0x01: "power",
    0x02: "menu",
    0x03: "up",
    0x04: "down",
    0x05: "left",
    0x06: "right",
    0x07: "ok",
    0x08: "volume_mute",
    0x0A: "home",
    0x0B: "back",
    0x0C: "volume_up",
    0x0D: "volume_down",
    0x0E: "youtube",
    0x0F: "netflix",
    0x11: "input_source",
}

# 语音/搜索键 (0x09 / 0x0221) 由 ATVV 语音通道处理，0x10 / 0x0079 为未使用码位，按空集合忽略
CHROMECAST_IGNORED_CODES: FrozenSet[int] = frozenset({0x09, 0x10})
CHROMECAST_IGNORED_CONSUMER: FrozenSet[int] = frozenset({0x0221, 0x0079})

# 部分批次（“B 版”）用 2 字节 Consumer Control usage 报告
CHROMECAST_CONSUMER_TO_BUTTON: Dict[int, str] = {
    0x019E: "power",
    0x0189: "input_source",
    0x0042: "up",
    0x0043: "down",
    0x0044: "left",
    0x0045: "right",
    0x0041: "ok",
    0x0224: "back",
    0x0223: "home",
    0x00E9: "volume_up",
    0x00EA: "volume_down",
    0x00E2: "volume_mute",
    0x0077: "youtube",
    0x0078: "netflix",
}

# 标准 USB HID Keyboard usage（部分固件或 macOS 驱动层会直接上报标准键盘报告）
CHROMECAST_KEYBOARD_TO_BUTTON: Dict[int, str] = {
    0x52: "up",
    0x51: "down",
    0x50: "left",
    0x4F: "right",
    0x28: "ok",
    0x29: "back",
    0x4A: "home",
    0x7F: "volume_mute",
    0x80: "volume_up",
    0x81: "volume_down",
}


class ReportDecodeError(ValueError):
    """报告形状不认识；上层应当忽略该报告而不是猜按键。"""


def decode_rc003_usages(report: bytes) -> FrozenSet[int]:
    """把一帧 RC003 报告解码成当前按下的 usage 集合（绝对快照）。"""

    if len(report) == 9 and report[:3] == b"\x01\x00\x00":
        payload = report[3:]
    elif len(report) == 7 and report[0] == 0x01:
        payload = report[1:]
    elif len(report) == 6:
        payload = report
    else:
        raise ReportDecodeError(
            f"RC003 报告应为 6/7/9 字节，实际 {len(report)} 字节: {report.hex()}"
        )

    active = set()
    for slot in range(3):
        usage = int.from_bytes(payload[slot * 2: slot * 2 + 2], "little")
        if usage:
            active.add(usage)
    return frozenset(active)


def decode_rc003_buttons(report: bytes) -> FrozenSet[str]:
    return frozenset(
        RC003_USAGE_TO_BUTTON[usage]
        for usage in decode_rc003_usages(report)
        if usage in RC003_USAGE_TO_BUTTON
    )


def _decode_chromecast_two_bytes(payload: bytes) -> FrozenSet[str]:
    """解码 Chromecast 2 字节载荷：先按 Consumer Control usage，再按 2×8-bit 按键码数组。"""

    if payload == b"\x00\x00":
        return frozenset()
    usage = int.from_bytes(payload, "little")
    if usage in CHROMECAST_CONSUMER_TO_BUTTON:
        return frozenset({CHROMECAST_CONSUMER_TO_BUTTON[usage]})
    if usage in CHROMECAST_IGNORED_CONSUMER:
        return frozenset()
    if all(
        b == 0 or b in CHROMECAST_CODE_TO_BUTTON or b in CHROMECAST_IGNORED_CODES
        for b in payload
    ):
        return frozenset(
            CHROMECAST_CODE_TO_BUTTON[b] for b in payload if b in CHROMECAST_CODE_TO_BUTTON
        )
    raise ReportDecodeError(f"未知 Chromecast Consumer usage 0x{usage:04X}")


def decode_chromecast_buttons(report: bytes) -> FrozenSet[str]:
    """解码 Chromecast 报告为当前按下的按键集合（支持固件 26.7 的 1/2 字节数组与双键并发）。"""

    if len(report) == 1:
        code = report[0]
        if code == 0 or code in CHROMECAST_IGNORED_CODES:
            return frozenset()
        button = CHROMECAST_CODE_TO_BUTTON.get(code)
        if button is None:
            raise ReportDecodeError(f"未知 Chromecast 按键码 0x{code:02X}")
        return frozenset({button})

    if len(report) == 2:
        return _decode_chromecast_two_bytes(report)

    if len(report) == 3 and 0x01 <= report[0] <= 0x0F:
        return _decode_chromecast_two_bytes(report[1:3])

    button = decode_chromecast_button(report)
    return frozenset({button}) if button else frozenset()


def decode_chromecast_button(report: bytes) -> Optional[str]:
    """解码 Chromecast 报告；返回按下的按键名，松开返回 None。"""

    if len(report) == 1:
        code = report[0]
        if code == 0 or code in CHROMECAST_IGNORED_CODES:
            return None
        button = CHROMECAST_CODE_TO_BUTTON.get(code)
        if button is None:
            raise ReportDecodeError(f"未知 Chromecast 按键码 0x{code:02X}")
        return button

    # 标准 8 字节 USB HID Keyboard 报告：[modifier=0, reserved=0, keycode, 0, 0, 0, 0, 0]
    if len(report) == 8 and report[0] == 0 and report[1] == 0 and not any(report[3:]):
        key = report[2]
        if key == 0:
            return None
        button = CHROMECAST_KEYBOARD_TO_BUTTON.get(key)
        if button is None:
            raise ReportDecodeError(f"未知 Chromecast Keyboard usage 0x{key:02X}")
        return button

    # 两种观测到的排布：报告 ID 本身就是按键码，或固定报告 ID 0x01 后面才是码。
    if len(report) == 8 and not any(report[1:]):
        code = report[0]
        if code == 0:
            return None
        button = CHROMECAST_CODE_TO_BUTTON.get(code)
        if button is None:
            raise ReportDecodeError(f"未知 Chromecast 按键码 0x{code:02X}")
        return button

    if len(report) == 8 and report[0] == 0x01 and not any(report[2:]):
        code = report[1]
        if code == 0:
            return None
        button = CHROMECAST_CODE_TO_BUTTON.get(code)
        if button is None:
            raise ReportDecodeError(f"未知 Chromecast 按键码 0x{code:02X}")
        return button

    # 9 字节标准 USB HID Keyboard 报告（含 Report ID 前缀）：[id, mod=0, res=0, keycode, 0...]
    if len(report) == 9 and report[1] == 0 and report[2] == 0 and not any(report[4:]):
        key = report[3]
        if key == 0:
            return None
        button = CHROMECAST_KEYBOARD_TO_BUTTON.get(key)
        if button is None:
            raise ReportDecodeError(f"未知 Chromecast Keyboard usage 0x{key:02X}")
        return button

    # 9 字节 Chromecast 报告（含 Report ID 前缀）：[id, code, 0...]
    if len(report) == 9 and not any(report[2:]):
        code = report[1]
        if code == 0:
            return None
        button = CHROMECAST_CODE_TO_BUTTON.get(code)
        if button is None:
            raise ReportDecodeError(f"未知 Chromecast 按键码 0x{code:02X}")
        return button

    if len(report) == 2:
        usage = int.from_bytes(report, "little")
        if usage == 0:
            return None
        button = CHROMECAST_CONSUMER_TO_BUTTON.get(usage)
        if button is not None:
            return button
        if usage in CHROMECAST_IGNORED_CONSUMER:
            return None
        if report[1] == 0:
            code = report[0]
            if code in CHROMECAST_IGNORED_CODES:
                return None
            button = CHROMECAST_CODE_TO_BUTTON.get(code)
            if button is not None:
                return button
        raise ReportDecodeError(f"未知 Chromecast Consumer usage 0x{usage:04X}")

    # macOS 偶尔把 Consumer Control 报告连同 Report ID (0x01..0x0F) 一起送上来（3 字节）
    if len(report) == 3 and 0x01 <= report[0] <= 0x0F:
        usage = int.from_bytes(report[1:3], "little")
        if usage == 0:
            return None
        button = CHROMECAST_CONSUMER_TO_BUTTON.get(usage)
        if button is not None:
            return button
        if usage in CHROMECAST_IGNORED_CONSUMER:
            return None
        if report[2] == 0:
            code = report[1]
            if code in CHROMECAST_IGNORED_CODES:
                return None
            button = CHROMECAST_CODE_TO_BUTTON.get(code)
            if button is not None:
                return button
        raise ReportDecodeError(f"未知 Chromecast Consumer usage 0x{usage:04X}")

    raise ReportDecodeError(f"Chromecast 报告形状不支持: {report.hex()}")


def profile_for_report_kind(kind: str) -> DeviceProfile:
    for profile in PROFILES.values():
        if profile.report_kind == kind:
            return profile
    raise KeyError(f"未知报告类型: {kind}")


def find_profile_by_hid(vendor_id: int, product_id: int) -> Optional[DeviceProfile]:
    for profile in PROFILES.values():
        if profile.hid_vendor_id == vendor_id and (
            profile.hid_product_id == product_id or product_id in profile.extra_hid_product_ids
        ):
            return profile
    return None


def find_profile_by_name(name: Optional[str]) -> Optional[DeviceProfile]:
    for profile in PROFILES.values():
        if profile.matches_name(name):
            return profile
    return None
