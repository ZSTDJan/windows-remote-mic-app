"""BTLEServer 统一日志恢复模块与 daemon 融合逻辑测试。"""

import plistlib

from remotemic_mac import btlog, daemon

TARGET_UUID = "12345678-1234-1234-1234-1234567890AB"
OTHER_UUID = "11111111-2222-3333-4444-555555555555"


def test_render_logging_profile_is_minimal_and_valid():
    xml_text = btlog.render_logging_profile()
    data = plistlib.loads(xml_text.encode("utf-8"))
    assert data["PayloadType"] == "Configuration"
    assert data["PayloadScope"] == "System"
    assert data["PayloadRemovalDisallowed"] is False
    assert data["PayloadIdentifier"] == btlog.PROFILE_IDENTIFIER
    assert len(data["PayloadContent"]) == 1

    logging_payload = data["PayloadContent"][0]
    assert logging_payload["PayloadType"] == "com.apple.system.logging"
    assert list(logging_payload["Subsystems"].keys()) == ["com.apple.bluetooth"]
    opts = logging_payload["Subsystems"]["com.apple.bluetooth"]["DEFAULT-OPTIONS"]
    assert opts["Enable-Private-Data"] is True
    assert opts["Level"] == {"Enable": "Debug", "Persist": "Off"}


def test_write_logging_profile_creates_file(tmp_path):
    out = tmp_path / "nested" / btlog.PROFILE_FILENAME
    written = btlog.write_logging_profile(out)
    assert written == out
    assert out.exists()
    data = plistlib.loads(out.read_bytes())
    assert data["PayloadIdentifier"] == btlog.PROFILE_IDENTIFIER


def test_parse_dispatch_line_only_keeps_btleserver_sessions():
    ind = (
        f'Dispatching GATT indication for device "{TARGET_UUID.lower()}" '
        'to session "com.apple.BTLEServer-central-357-13"'
    )
    notif = (
        f'Dispatching GATT notification for device "{TARGET_UUID}" '
        'to session "com.apple.BTLEServer-central-357-13"'
    )
    other = (
        f'Dispatching GATT indication for device "{TARGET_UUID}" '
        'to session "--central-13018-384"'
    )
    assert btlog.parse_dispatch_line(ind) == (TARGET_UUID, "com.apple.BTLEServer-central-357-13")
    assert btlog.parse_dispatch_line(notif) == (TARGET_UUID, "com.apple.BTLEServer-central-357-13")
    assert btlog.parse_dispatch_line(other) is None


def test_parse_input_report_line_formats():
    assert btlog.parse_input_report_line(
        "Updated input report for ID #1: {length = 1, bytes = 0x07}"
    ) == (1, b"\x07", False)
    assert btlog.parse_input_report_line(
        "Updated input report for ID #1: {length = 2, bytes = 0x0700}"
    ) == (1, b"\x07\x00", False)
    assert btlog.parse_input_report_line(
        "Updated input report for ID #1: <0c>"
    ) == (1, b"\x0c", False)
    assert btlog.parse_input_report_line(
        "Updated input report for ID #1: <07 04>"
    ) == (1, b"\x07\x04", False)
    assert btlog.parse_input_report_line(
        "Updated input report for ID #1: <private>"
    ) == (1, None, True)
    assert btlog.parse_input_report_line("unrelated log line") is None


def test_attributor_matches_target_and_rejects_foreign_device():
    attr = btlog.ReportAttributor()
    attr.record_dispatch(10.000, TARGET_UUID, TARGET_UUID)
    assert attr.record_report(10.010, 1, b"\x07", TARGET_UUID) == frozenset({"ok"})
    assert attr.record_report(10.020, 1, b"\x00", TARGET_UUID) == frozenset()
    assert attr.record_report(10.025, 1, b"\x09", TARGET_UUID) == frozenset()
    assert attr.record_report(10.030, 1, b"\x07\x04", TARGET_UUID) == frozenset({"ok", "down"})

    # 其他外设的分发更接近时，必须丢弃报告
    attr.record_dispatch(11.000, TARGET_UUID, TARGET_UUID)
    attr.record_dispatch(11.045, OTHER_UUID, TARGET_UUID)
    assert attr.record_report(11.050, 1, b"\x07", TARGET_UUID) is None


def test_attributor_handles_out_of_order_report_before_dispatch():
    attr = btlog.ReportAttributor()
    assert attr.record_report(20.000, 1, b"\x0c", TARGET_UUID) is None
    resolved = attr.record_dispatch(20.005, TARGET_UUID, TARGET_UUID)
    assert resolved == [frozenset({"volume_up"})]

    # 乱序报告对应的是其他设备时应被丢弃
    assert attr.record_report(21.000, 1, b"\x0c", TARGET_UUID) is None
    assert attr.record_dispatch(21.005, OTHER_UUID, TARGET_UUID) == []


def test_daemon_merges_btlog_and_hid_without_double_firing_and_clears_on_disconnect(tmp_path):
    cfg = tmp_path / "config.json"
    d = daemon.Daemon(config_path=cfg, dry_run=True, verbose=False)

    class _FakeReader:
        pass

    reader = _FakeReader()
    d._hid_buttons_by_reader[id(reader)] = frozenset({"ok"})
    d._on_btlog_buttons(frozenset({"ok"}))
    # 两条通道同时报 ok：并集只有一个 {ok}，只触发一次按下边沿
    first = d._queue.get_nowait()
    assert first == frozenset({"ok"})
    d._apply_buttons(first, 1.0)
    # HID 先松开但 btlog 仍按住：不应提前抬起
    d._hid_buttons_by_reader[id(reader)] = frozenset()
    d._enqueue_union_buttons()
    second = d._queue.get_nowait()
    assert second == frozenset({"ok"})
    d._apply_buttons(second, 1.05)
    assert d.action_count == 0  # ok 有长按绑定，松开才触发单击

    # BLE 断开：btlog 按键清空，触发抬起并执行单击动作
    d._on_device_voice("disconnected")
    third = d._queue.get_nowait()
    assert third == frozenset()
    d._apply_buttons(third, 1.10)
    assert d.action_count == 1
    assert d._btlog_buttons == frozenset()
