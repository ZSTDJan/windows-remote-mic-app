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
    "power", "up", "down", "left", "right", "ok", "volume_mute", "home",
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
        bluetooth_names=("Chromecast Remote", "Gigaset G-tag", "Chromecast Voice Remote"),
        report_kind="chromecast",
        buttons=CHROMECAST_BUTTONS,
        voice_max_seconds=15.0,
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


def decode_chromecast_button(report: bytes) -> Optional[str]:
    """解码 Chromecast 报告；返回按下的按键名，松开返回 None。"""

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

    if len(report) == 2:
        usage = int.from_bytes(report, "little")
        if usage == 0:
            return None
        button = CHROMECAST_CONSUMER_TO_BUTTON.get(usage)
        if button is None:
            raise ReportDecodeError(f"未知 Chromecast Consumer usage 0x{usage:04X}")
        return button

    raise ReportDecodeError(f"Chromecast 报告形状不支持: {report.hex()}")


def profile_for_report_kind(kind: str) -> DeviceProfile:
    for profile in PROFILES.values():
        if profile.report_kind == kind:
            return profile
    raise KeyError(f"未知报告类型: {kind}")


def find_profile_by_hid(vendor_id: int, product_id: int) -> Optional[DeviceProfile]:
    for profile in PROFILES.values():
        if profile.hid_vendor_id == vendor_id and profile.hid_product_id == product_id:
            return profile
    return None


def find_profile_by_name(name: Optional[str]) -> Optional[DeviceProfile]:
    for profile in PROFILES.values():
        if profile.matches_name(name):
            return profile
    return None
