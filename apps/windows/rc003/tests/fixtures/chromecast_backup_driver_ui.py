"""Render the real settings window with simulated bindings; never install a driver."""
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_qt_settings_app import _THREE_PAGE_LAYOUT_PROBE_SCRIPT

setup, marker, _ = _THREE_PAGE_LAYOUT_PROBE_SCRIPT.partition('tab_bar = find_child(window, "tabBar")')
assert marker
setup = setup.replace('app = QGuiApplication.instance() or QGuiApplication([])',
    'app = QGuiApplication.instance() or QGuiApplication([])\n'
    'from PySide6.QtGui import QFontDatabase\n'
    'QFontDatabase.addApplicationFont(os.path.join(os.environ["SystemRoot"], "Fonts", "msyh.ttc"))')
setup = setup.replace("controller = SettingsController(model)",
    "controller = SettingsController(model)\ncontroller.refreshDeviceBluetoothState = lambda: None")
exec(setup)

from ovb_rc003 import xiaomi_button_driver
from ovb_rc003.xiaomi_input_recovery_windows import KeyboardBinding

key, other = "a" * 64, "b" * 64
stock = KeyboardBinding("selected-only", False, True, True)
enhanced = KeyboardBinding("selected-only", True, True, False)
binding = stock
package_installed = False
queries, changes = [], []

def lookup(selected, **kwargs):
    queries.append((selected, kwargs.get("chromecast", False)))
    return binding if selected in (key, other) else None

def change(selected, enabled, *, chromecast=False):
    global binding, package_installed
    assert selected == key and chromecast and enabled
    changes.append(True)
    binding, package_installed = enhanced, True
    return xiaomi_button_driver.DriverChange("changed", "已开启备用按键驱动。")

def uninstall(selected):
    global binding, package_installed
    assert selected == key and package_installed
    changes.append(False)
    binding, package_installed = stock, False
    return xiaomi_button_driver.DriverChange("changed", "已卸载备用按键驱动。")

xiaomi_button_driver.current_binding = lookup
xiaomi_button_driver.change = change
xiaomi_button_driver.installed_backup_packages = lambda: ("oem40.inf",) if package_installed else ()
xiaomi_button_driver.uninstall_chromecast_backup = uninstall
controller._refresh_bridge_status = lambda: False
driver_completion = []
controller.refreshRemoteDevices = lambda: driver_completion.append("refresh")
controller._config["remote_selection"] = {"schema": 1, "active": key,
    "devices": [{"key": key, "profile": "chromecast-remote"}]}
controller._load_bindings_into_model()
controller.selectedDeviceChanged.emit()
controller.remoteSelectionChanged.emit()
render(window, app)

tabs = find_child(window, "tabBar")
device_name = find_child(window, "currentDeviceNameLabel")
assert device_name.property("text") == controller.activeRemoteLabel
assert device_name.property("lineCount") == 1
title_bounds = bounds(window, "devicePrerequisiteSectionTitle")
name_bounds = bounds(window, "currentDeviceNameLabel")
assert name_bounds["x"] >= title_bounds["right"]
assert abs((name_bounds["y"] + name_bounds["bottom"])
           - (title_bounds["y"] + title_bounds["bottom"])) <= 2
for row_name, title in (
    ("currentDeviceRow", "1. 设备选择"),
    ("remoteServiceRow", "2. 遥控器连接"),
    ("buttonReceiverRow", "3. 按键接收"),
    ("virtualAudioStatusRow", "4. 虚拟音频"),
    ("microphoneTestRow", "5. 话筒测试（可选）"),
):
    row = find_child(window, row_name)
    caption = find_child(window, row_name + "_titleLabel")
    assert caption.property("text") == title and not caption.property("truncated")
    assert not row.property("titleGlyph") and row.property("titleIconComponent") is None
assert not find_child(window, "currentDeviceRow_descriptionLabel").property("visible")

button_note = find_child(window, "buttonReceiverRow_descriptionLabel")
connection_note = find_child(window, "remoteServiceRow_descriptionLabel")
for audio_status, input_state in (
    ("pass", "chromecast_ready"),
    ("fail", "chromecast_input_payload_unavailable"),
):
    diagnostics_controller._check_rows = [{"checkId": "vb_cable_endpoints", "status": audio_status}]
    diagnostics_controller.checkResultsChanged.emit()
    controller._raw_input_state = input_state
    controller._set_bridge_connected(True)
    controller.bridgeInputStateChanged.emit()
    render(window, app)
    assert button_note.property("text") == "检查收键是否完整。漏键可重启电脑或导出日志反馈。"
    assert connection_note.property("text") == "将遥控与无线麦软件连接。"
    assert not button_note.property("truncated") and not connection_note.property("truncated")
    assert bounds(window, "remoteServiceRow_actionColumn")["right"] <= bounds(window, "remoteServiceRow")["right"]
assert find_child(window, "buttonReceiverRow_stateLabel").property("text") == "按键数据不完整"
controller._remote_scan_valid = True
controller._remote_devices = [{"key": key, "profile": m.remote_selection.CHROMECAST_PROFILE}]
controller.remoteSelectionChanged.emit()
device_state = find_child(window, "currentDeviceRow_stateLabel")
for raw, bridge_connected, device_text, button_text, voice_text in (
    ("chromecast_waiting_wake", False, "已配对未连接", "", "等待唤醒"),
    ("chromecast_input_interface_unavailable", False, "已配对未连接", "", "连接失败"),
    ("chromecast_ready", True, "蓝牙已连接", "", "遥控器已连接"),
):
    controller._bridge_running = True
    controller._bridge_connected = bridge_connected
    controller._raw_input_state = raw
    controller._bridge_connection_state = "connected" if bridge_connected else "waiting_for_device"
    controller._on_device_bluetooth_ready((key, "connected" if bridge_connected else "paired_offline"))
    controller.bridgeRunningChanged.emit()
    controller.bridgeConnectedChanged.emit()
    controller.bridgeInputStateChanged.emit()
    render(window, app)
    assert device_state.property("text") == device_text and not device_state.property("truncated")
    expected_color = device_name.property("tokens").property("successColor" if bridge_connected else "textSecondary")
    assert device_state.property("color") == expected_color
    assert find_child(window, "buttonReceiverRow_stateLabel").property("text") == button_text
    assert find_child(window, "remoteServiceRow_stateLabel").property("text") == voice_text
    for row_name in ("currentDeviceRow", "buttonReceiverRow", "remoteServiceRow"):
        label = find_child(window, row_name + "_stateLabel")
        column = find_child(window, row_name + "_stateColumn")
        assert column.property("width") == 96, (raw, row_name)
        assert not label.property("truncated"), (raw, row_name)
        assert label.property("contentWidth") <= label.property("width") + 0.01, (raw, row_name)
    if raw == "chromecast_input_interface_unavailable":
        action = find_child(window, "bridgeActionButton")
        assert action.property("visible") and action.property("enabled") and action.property("text") == "重新连接"
assert find_child(window, "chromecastBackupDriverRow") is None

tabs.setProperty("currentIndex", 3)
render(window, app)
row = find_child(window, "chromecastBackupDriverRow")
install_button = find_child(window, "chromecastBackupDriverInstall")
uninstall_button = find_child(window, "chromecastBackupDriverUninstall")
note = find_child(window, "chromecastBackupDriverRow_descriptionLabel")
assert all(item is not None for item in (row, install_button, uninstall_button, note))
assert row.property("visible") and install_button.property("enabled") and not uninstall_button.property("enabled")
assert row.property("titleText") == "备用按键驱动"
assert install_button.property("text") == "安装驱动" and uninstall_button.property("text") == "卸载驱动"
assert row.property("inlineDescription")
assert note.property("text") == "漏键或无反应时试用。"
assert not note.property("truncated")
assert bounds(window, "chromecastBackupDriverInstall")["x"] >= bounds(window, "chromecastBackupDriverRow_descriptionLabel")["right"] - .5
assert bounds(window, "chromecastBackupDriverUninstall")["right"] <= bounds(window, "chromecastBackupDriverRow")["right"]
assert bounds(window, "chromecastBackupDriverRow")["y"] >= bounds(window, "diagnosticTraceRow")["bottom"] - .5
assert bounds(window, "chromecastBackupDriverRow")["bottom"] <= bounds(window, "feedbackQqRow")["y"] + .5
assert bounds(window, "chromecastBackupDriverRow")["right"] <= window.width()

query_count = len(queries)
for raw in ("chromecast_ready", "chromecast_input_payload_unavailable", "stopped"):
    controller._raw_input_state = raw
    controller.bridgeInputStateChanged.emit()
    render(window, app)
    assert row.property("visible") and install_button.property("enabled")
assert len(queries) == query_count, "ordinary key state must not poll the driver"
assert not changes

binding = enhanced
package_installed = True
controller._bridge_connected = True
controller.bridgeConnectedChanged.emit()
render(window, app)
assert not install_button.property("enabled") and uninstall_button.property("enabled")
binding = KeyboardBinding("offline", True, False, False)
controller._bridge_connected = False
controller.bridgeConnectedChanged.emit()
render(window, app)
assert row.property("visible") and not install_button.property("enabled") and uninstall_button.property("enabled")
binding = None
controller.remoteSelectionChanged.emit()
render(window, app)
assert row.property("visible") and not install_button.property("enabled") and uninstall_button.property("enabled")
assert not changes

binding = stock
package_installed = False
controller.remoteSelectionChanged.emit()
render(window, app)
for state in ("active", "mic_confirmed", "receiving_audio", "finishing"):
    controller._voice_runtime_state = state
    controller.voiceRuntimeStatusChanged.emit()
    render(window, app)
    assert not install_button.property("enabled") and not uninstall_button.property("enabled"), state
controller._voice_runtime_state = "idle"
controller.voiceRuntimeStatusChanged.emit()
controller._input_operation_phase = "detecting"
controller.inputOperationChanged.emit()
render(window, app)
assert not install_button.property("enabled") and not uninstall_button.property("enabled")
controller._input_operation_phase = "idle"
controller.inputOperationChanged.emit()
render(window, app)
assert install_button.property("enabled")

def wait_for_driver():
    deadline = time.monotonic() + 3
    while controller.xiaomiButtonDriverBusy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    render(window, app)
    assert not controller.xiaomiButtonDriverBusy

assert QMetaObject.invokeMethod(install_button, "clicked")
wait_for_driver()
assert not install_button.property("enabled") and uninstall_button.property("enabled")
assert controller._feedback_page_index == 3
assert controller.currentPageStatusMessage == "已开启备用按键驱动。"
assert not driver_completion
release_stop = threading.Event()

def stop_bridge(*, reason):
    assert reason == "device_change"
    return SimpleNamespace(stopped=release_stop.wait(3))

with (patch.object(m.bridge_control_windows, "request_bridge_exit", side_effect=stop_bridge),
      patch.object(controller, "_refresh_bridge_status", return_value=True),
      patch.object(controller, "startBridge", side_effect=lambda: driver_completion.append(controller.activeRemoteKey))):
    try:
        assert QMetaObject.invokeMethod(uninstall_button, "clicked")
        render(window, app)
        assert controller.xiaomiButtonDriverBusy and not uninstall_button.property("enabled")
        assert "正在卸载备用按键驱动" in controller.currentPageStatusMessage
        assert not driver_completion
    finally:
        release_stop.set()
    wait_for_driver()
    assert driver_completion == [key, "refresh"]
assert controller.currentPageStatusMessage == "已卸载备用按键驱动。"
assert install_button.property("enabled") and not uninstall_button.property("enabled") and changes == [True, False]

output = os.environ.get("BACKUP_DRIVER_PREVIEW")
if output:
    image = render(window, app)
    assert image is not None and image.save(output)

tabs.setProperty("currentIndex", 1)
render(window, app)
assert not find_child(window, "xiaomiEnhancedKeysSection").property("visible")
controller._config["remote_selection"] = {"schema": 1, "active": other,
    "devices": [{"key": other, "profile": m.remote_selection.RC003_PROFILE}]}
controller._load_bindings_into_model()
controller.selectedDeviceChanged.emit()
controller.remoteSelectionChanged.emit()
render(window, app)
assert find_child(window, "xiaomiEnhancedKeysSection").property("visible"), "Xiaomi enhancement section must remain visible"
assert find_child(window, "xiaomiEnhancedKeysSwitch").property("enabled")
tabs.setProperty("currentIndex", 3)
render(window, app)
assert not row.property("visible")
assert not warnings, [warning.toString() for warning in warnings]
print(json.dumps({"placement": "below-diagnostic-log", "fixed_visible_for_google": True,
                  "normal_state_clicks": changes, "query_did_not_install": True,
                  "voice_and_capture_guard": True, "xiaomi_preserved": True,
                  "size": [window.width(), window.height()], "style": os.environ.get("PROBE_STYLE")}))
