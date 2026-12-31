"""按键解码测试：小米 RC003 的 3×uint16 快照与 Chromecast 的 8 字节/2 字节报告。"""

import pytest

from remotemic_mac import devices


def _rc003(*usages: int) -> bytes:
    payload = b"".join(int(usage).to_bytes(2, "little") for usage in usages)
    return b"\x00" * (6 - len(payload)) + payload


@pytest.mark.parametrize(
    "usage,button",
    [
        (0x003E, "mic"),
        (0x00F1, "back"),
        (0x0028, "ok"),
        (0x0035, "tv"),
        (0x004A, "home"),
        (0x004F, "right"),
        (0x0050, "left"),
        (0x0051, "down"),
        (0x0052, "up"),
        (0x0065, "menu"),
        (0x0066, "power"),
        (0x007F, "volume_mute"),
        (0x0080, "volume_up"),
        (0x0081, "volume_down"),
    ],
)
def test_rc003_single_usage_maps_to_button(usage, button):
    report = b"\x01" + _rc003(usage)
    assert devices.decode_rc003_buttons(report) == frozenset({button})


def test_rc003_release_is_empty_set():
    assert devices.decode_rc003_buttons(b"\x01" + _rc003()) == frozenset()


def test_rc003_supports_compact_seven_byte_report():
    report = b"\x01" + (0x0028).to_bytes(2, "little") + b"\x00\x00\x00\x00"
    assert len(report) == 7
    assert devices.decode_rc003_buttons(report) == frozenset({"ok"})


def test_rc003_reports_all_held_keys():
    payload = b"".join(u.to_bytes(2, "little") for u in (0x0052, 0x0028, 0x00F1))
    report = b"\x01\x00\x00" + payload
    assert len(report) == 9
    assert devices.decode_rc003_buttons(report) == frozenset({"up", "ok", "back"})


def test_rc003_rejects_unknown_prefix_or_length():
    with pytest.raises(devices.ReportDecodeError):
        devices.decode_rc003_buttons(b"\x00\x00\x00" + b"\x00" * 6)
    with pytest.raises(devices.ReportDecodeError):
        devices.decode_rc003_buttons(b"\x01\x02\x03")


def test_rc003_ignores_unknown_usages():
    report = b"\x01" + _rc003(0x7777)
    assert devices.decode_rc003_buttons(report) == frozenset()


@pytest.mark.parametrize(
    "code,button",
    [
        (0x07, "ok"),
        (0x0B, "back"),
        (0x0A, "home"),
        (0x08, "volume_mute"),
        (0x0C, "volume_up"),
        (0x0D, "volume_down"),
        (0x03, "up"),
        (0x04, "down"),
        (0x05, "left"),
        (0x06, "right"),
        (0x01, "power"),
        (0x0E, "youtube"),
    ],
)
def test_chromecast_eight_byte_reports(code, button):
    report = bytes((code, 0, 0, 0, 0, 0, 0, 0))
    assert devices.decode_chromecast_button(report) == button


def test_chromecast_accepts_report_id_prefix_layout():
    report = bytes((0x01, 0x0B, 0, 0, 0, 0, 0, 0))
    assert devices.decode_chromecast_button(report) == "back"


def test_chromecast_release_returns_none():
    assert devices.decode_chromecast_button(bytes(8)) is None


def test_chromecast_rejects_unknown_code():
    with pytest.raises(devices.ReportDecodeError):
        devices.decode_chromecast_button(bytes((0x55, 0, 0, 0, 0, 0, 0, 0)))


def test_chromecast_rejects_frame_with_extra_payload():
    with pytest.raises(devices.ReportDecodeError):
        devices.decode_chromecast_button(bytes((0x07, 0, 1, 0, 0, 0, 0, 0)))


def test_chromecast_consumer_two_byte_layout():
    assert devices.decode_chromecast_button(bytes((0x41, 0x00))) == "ok"
    assert devices.decode_chromecast_button(bytes((0x24, 0x02))) == "back"


def test_chromecast_fw267_short_and_array_reports():
    # 1 字节单键（固件 26.7）
    assert devices.decode_chromecast_buttons(b"\x07") == frozenset({"ok"})
    assert devices.decode_chromecast_buttons(b"\x02") == frozenset({"menu"})
    assert devices.decode_chromecast_buttons(b"\x0c") == frozenset({"volume_up"})
    assert devices.decode_chromecast_buttons(b"\x00") == frozenset()
    assert devices.decode_chromecast_button(b"\x07") == "ok"
    assert devices.decode_chromecast_button(b"\x00") is None

    # 2 字节数组（含双键并发）与 3 字节带 Report ID
    assert devices.decode_chromecast_buttons(b"\x07\x00") == frozenset({"ok"})
    assert devices.decode_chromecast_buttons(b"\x07\x04") == frozenset({"ok", "down"})
    assert devices.decode_chromecast_buttons(b"\x01\x07\x00") == frozenset({"ok"})
    assert devices.decode_chromecast_buttons(b"\x01\x07\x04") == frozenset({"ok", "down"})
    assert devices.decode_chromecast_button(b"\x07\x00") == "ok"
    assert devices.decode_chromecast_button(b"\x01\x07\x00") == "ok"

    # 语音/搜索键 (0x09 / 0x0221) 与未使用码位 (0x10 / 0x0079) 安全忽略
    assert devices.decode_chromecast_buttons(b"\x09") == frozenset()
    assert devices.decode_chromecast_buttons(b"\x10") == frozenset()
    assert devices.decode_chromecast_buttons(bytes((0x21, 0x02))) == frozenset()
    assert devices.decode_chromecast_buttons(bytes((0x79, 0x00))) == frozenset()
    assert devices.decode_chromecast_button(b"\x09") is None
    assert devices.decode_chromecast_button(bytes((0x21, 0x02))) is None


def test_profiles_match_by_hid_ids():
    assert devices.find_profile_by_hid(0x2717, 0x32B8).id == devices.XIAOMI_RC003
    assert devices.find_profile_by_hid(0x18D1, 0x9450).id == devices.CHROMECAST_REMOTE
    assert devices.find_profile_by_hid(0x1234, 0x5678) is None


def test_profiles_match_by_bluetooth_name_case_insensitive():
    assert devices.find_profile_by_name("MI RC").id == devices.XIAOMI_RC003
    assert devices.find_profile_by_name("  xiaomi bluetooth remote 2 pro ").id == devices.XIAOMI_RC003
    assert devices.find_profile_by_name("Chromecast Remote").id == devices.CHROMECAST_REMOTE
    assert devices.find_profile_by_name("") is None
    assert devices.find_profile_by_name(None) is None
