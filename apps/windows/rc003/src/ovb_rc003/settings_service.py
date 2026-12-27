"""Coordinate receiver start, stop, retry, reconnect and tray status."""

from __future__ import annotations

import time
from typing import Optional
import sys

from . import (
    __version__,
    bridge_control_windows,
    bridge_launcher,
    bridge_runtime_status,
    device_catalog,
    remote_selection,
    settings_ui,
    single_instance,
)
if getattr(sys, "frozen", False):
    from . import xiaomi_input_reports as frida_compat
else:
    from . import frida_compat
from .settings_operations import _driver_action_active_event, _vb_cable_test_active_event


_BRIDGE_STATUS_STALE_AFTER_SECONDS = 20.0
_BRIDGE_STATUS_MISSING_AFTER_SECONDS = _BRIDGE_STATUS_STALE_AFTER_SECONDS
_BRIDGE_RECONNECT_BUSY_TIMEOUT_MS = 10_000
CHATTERFLY_CLOSE_HINT = "请结束 Chatterfly 录音并关闭录音浮窗"


def _limited_hold_remote_key(ui, status) -> str:
    # The status only carries a capability. Keep its UI binding local to the
    # selection under which this connected snapshot was received.
    if (getattr(status, "chromecast_limited_hold", False) is True
            and status.state is bridge_runtime_status.BridgeConnectionState.CONNECTED
            and ui.activeRemoteProfile == remote_selection.CHROMECAST_PROFILE):
        return ui.activeRemoteKey
    return ""


def initialize(ui) -> None:
    try:
        ui._bridge_running = single_instance.bridge_instance_running()
    except (
        single_instance.SingleInstanceUnavailableError,
        single_instance.MutexCleanupError,
    ):
        bridge_status_known = False
        ui._bridge_running = False
        ui._launch_status_text = settings_ui.LAUNCH_STATUS_UNKNOWN_TEXT
    else:
        bridge_status_known = True
        ui._launch_status_text = (
            settings_ui.LAUNCH_ALREADY_RUNNING_TEXT
            if ui._bridge_running
            else settings_ui.LAUNCH_NOT_STARTED_TEXT
        )
    ui._current_runtime_identity = (
        bridge_runtime_status.current_runtime_identity(__version__)
    )
    ui._bridge_restart_recommended = False
    ui._output_endpoint_restart_required = False
    ui._bridge_recovery_attempted = False
    ui._bridge_recovery_running = False
    ui._legacy_bridge_launch_handoff_attempted = False
    ui._bridge_reconnect_available = False
    ui._bridge_reconnect_busy = False
    runtime_status = (
        bridge_runtime_status.read_status(ui._config_root)
        if ui._bridge_running
        else None
    )
    ui._bridge_status_missing_since: Optional[float] = (
        time.monotonic()
        if ui._bridge_running and runtime_status is None
        else None
    )
    ui._raw_input_state = (
        runtime_status.raw_input_state
        if runtime_status is not None
        else "unknown"
    )
    ui._limited_hold_remote_key = _limited_hold_remote_key(ui, runtime_status)
    ui._hid_tap_state = (
        runtime_status.hid_tap_state
        if runtime_status is not None
        else "unknown"
    )
    ui._bridge_button_received = (
        runtime_status is not None and runtime_status.last_button_at is not None
    )
    ui._voice_key_physicalizer_state = (
        runtime_status.voice_key_physicalizer_state
        if runtime_status is not None
        else "unknown"
    )
    ui._remote_battery_level = (
        getattr(runtime_status, "battery_level", None)
        if runtime_status is not None
        else None
    )
    ui._voice_runtime_state = (
        runtime_status.voice_runtime_state
        if runtime_status is not None
        else bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED
    )
    ui._voice_runtime_provider = (
        runtime_status.voice_runtime_provider
        if runtime_status is not None
        else ""
    )
    ui._bridge_connected = bool(
        runtime_status is not None
        and runtime_status.state
        is bridge_runtime_status.BridgeConnectionState.CONNECTED
    )
    ui._bridge_connection_state = (
        runtime_status.state.value
        if runtime_status is not None
        else "unknown"
        if ui._bridge_running
        else "stopped"
    )
    ui._bridge_launch_phase = (
        "connected"
        if ui._bridge_connected
        else "waiting"
        if ui._bridge_running
        else "idle"
        if bridge_status_known
        else "unknown"
    )
    ui._bridge_launch_started_at: Optional[float] = None
    ui._bridge_launch_elapsed_seconds = 0
    ui._pending_bridge_launch: Optional[
        bridge_launcher.PendingBridgeLaunch
    ] = None
    if ui._bridge_connected:
        ui._launch_status_text = (
            f"服务运行中；{device_catalog.RC003_DISPLAY_NAME} 已连接"
        )
    elif ui._bridge_running:
        ui._launch_status_text = (
            f"服务运行中；等待{device_catalog.RC003_DISPLAY_NAME} 连接"
            if runtime_status is not None
            else (
                f"服务运行中；{device_catalog.RC003_DISPLAY_NAME} 状态未知，"
                "正在检查"
            )
        )
    if ui._bridge_running and runtime_status is not None:
        ui._launch_status_text = ui._describe_runtime_status(
            runtime_status
        )
        identity_match = bridge_runtime_status.runtime_identity_matches(
            runtime_status,
            ui._current_runtime_identity,
        )
        ui._bridge_restart_recommended = (
            identity_match is not True
            or ui._runtime_status_requires_restart(runtime_status)
        )
    ui._bridge_reconnect_available = (
        ui._can_reconnect_bridge_now(runtime_status)
    )
    ui._has_explicit_launch_result = False


def set_launch_status(ui, text: str) -> None:
    if text == ui._launch_status_text:
        return
    ui._launch_status_text = text
    ui.launchStatusTextChanged.emit()


def set_bridge_running(ui, value: bool) -> None:
    value = bool(value)
    if not value and ui._output_endpoint_restart_required:
        ui._output_endpoint_restart_required = False
        ui.outputEndpointRestartRequiredChanged.emit()
    if value == ui._bridge_running:
        return
    ui._bridge_running = value
    ui.bridgeRunningChanged.emit()
    ui.trayStateChanged.emit()


def set_bridge_connected(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._bridge_connected:
        return
    retry_available = ui.deviceButtonRetryAvailable
    ui._bridge_connected = value
    if not value:
        ui._reset_device_mic_test()
    if retry_available != ui.deviceButtonRetryAvailable:
        ui.deviceButtonStateChanged.emit()
    ui.bridgeConnectedChanged.emit()
    ui.trayStateChanged.emit()


def set_bridge_connection_state(ui, value: str) -> None:
    value = str(value)
    if value == ui._bridge_connection_state:
        return
    ui._bridge_connection_state = value
    ui.bridgeConnectionStateChanged.emit()


def set_bridge_input_states(
    ui,
    status: Optional[bridge_runtime_status.BridgeRuntimeStatus],
) -> None:
    raw_input_state = status.raw_input_state if status is not None else "unknown"
    limited_hold_remote_key = _limited_hold_remote_key(ui, status)
    if raw_input_state == "chromecast_ready" and ui._chromecast_setup_error:
        ui._chromecast_setup_error = ""
        ui.remoteSelectionChanged.emit()
    hid_tap_state = status.hid_tap_state if status is not None else "unknown"
    button_received = status is not None and status.last_button_at is not None
    voice_key_physicalizer_state = (
        getattr(status, "voice_key_physicalizer_state", "unknown")
        if status is not None
        else "unknown"
    )
    device_button_state = (ui.deviceButtonReceiptState, ui.deviceButtonRetryAvailable)
    if ui._device_status_key != ui.activeRemoteKey:
        ui._device_status_key = ui.activeRemoteKey
        ui._device_button_retry = False
        ui._device_retry_old_pid = None
        ui._reset_device_mic_test()
    previous_receipt = ui._device_button_received
    ui._device_status_pid = getattr(status, "pid", None)
    ui._device_button_received = bool(
        status is not None and getattr(status, "complete_button_received", False)
        and status.state is bridge_runtime_status.BridgeConnectionState.CONNECTED
        and ui._device_status_pid != ui._device_retry_old_pid
    )
    if ui._device_button_received:
        ui._device_button_retry = False
        ui._device_retry_old_pid = None
    input_state_changed = previous_receipt != ui._device_button_received or not (
        raw_input_state == ui._raw_input_state
        and limited_hold_remote_key == ui._limited_hold_remote_key
        and hid_tap_state == ui._hid_tap_state
        and button_received == ui._bridge_button_received
        and voice_key_physicalizer_state
        == ui._voice_key_physicalizer_state
    )
    if input_state_changed:
        ui._raw_input_state = raw_input_state
        ui._limited_hold_remote_key = limited_hold_remote_key
        ui._hid_tap_state = hid_tap_state
        ui._bridge_button_received = button_received
        ui._voice_key_physicalizer_state = voice_key_physicalizer_state
        ui.bridgeInputStateChanged.emit()
        ui.trayStateChanged.emit()
    if device_button_state != (ui.deviceButtonReceiptState, ui.deviceButtonRetryAvailable):
        ui.deviceButtonStateChanged.emit()

    battery_level = (
        getattr(status, "battery_level", None)
        if status is not None
        else None
    )
    if battery_level != ui._remote_battery_level:
        ui._remote_battery_level = battery_level
        ui.remoteBatteryChanged.emit()

    voice_runtime_state = (
        getattr(
            status,
            "voice_runtime_state",
            bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED,
        )
        if status is not None
        else bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED
    )
    voice_runtime_provider = (
        getattr(status, "voice_runtime_provider", "")
        if status is not None
        else ""
    )
    if (
        voice_runtime_state != ui._voice_runtime_state
        or voice_runtime_provider != ui._voice_runtime_provider
    ):
        ui._voice_runtime_state = voice_runtime_state
        ui._voice_runtime_provider = voice_runtime_provider
        if (
            ui._wetype_hotkey_refresh_cancel is not None
            and voice_runtime_state in {
                bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
                bridge_runtime_status.VOICE_RUNTIME_MIC_CONFIRMED,
                bridge_runtime_status.VOICE_RUNTIME_RECEIVING_AUDIO,
                bridge_runtime_status.VOICE_RUNTIME_FINISHING,
            }
        ):
            ui._wetype_hotkey_refresh_cancel.set()
        ui.voiceRuntimeStatusChanged.emit()


def runtime_status_requires_restart(
    status: bridge_runtime_status.BridgeRuntimeStatus,
) -> bool:
    if status.hid_tap_state in {"authorization_cancelled", "authorization_failed"}:
        return False
    return (
        bridge_runtime_status.input_channels_failed(status)
        or status.voice_key_physicalizer_state in {"failed", "stopped"}
    )


def set_bridge_restart_recommended(ui, value: bool) -> None:
    value = bool(value or ui._output_endpoint_restart_required)
    if value == ui._bridge_restart_recommended:
        return
    ui._bridge_restart_recommended = value
    ui.bridgeRestartRecommendedChanged.emit()


def set_bridge_reconnect_available(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._bridge_reconnect_available:
        return
    ui._bridge_reconnect_available = value
    ui.bridgeReconnectAvailableChanged.emit()


def set_bridge_reconnect_busy(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._bridge_reconnect_busy:
        return
    ui._bridge_reconnect_busy = value
    ui.bridgeReconnectBusyChanged.emit()


def can_reconnect_bridge_now(
    ui,
    status: Optional[bridge_runtime_status.BridgeRuntimeStatus],
) -> bool:
    if (
        not ui._bridge_running
        or ui._bridge_connected
        or ui._bridge_restart_recommended
        or status is None
    ):
        return False
    if status.state not in {
        bridge_runtime_status.BridgeConnectionState.WAITING_FOR_DEVICE,
        bridge_runtime_status.BridgeConnectionState.RETRY_WAIT,
    }:
        return False
    if (
        bridge_runtime_status.runtime_identity_matches(
            status,
            ui._current_runtime_identity,
        )
        is not True
    ):
        return False
    if (
        time.time() - status.updated_at
        > _BRIDGE_STATUS_STALE_AFTER_SECONDS
    ):
        return False
    return bridge_launcher.in_process_bridge_running()


def describe_runtime_status(
    ui,
    status: bridge_runtime_status.BridgeRuntimeStatus,
) -> str:
    unconfirmed_text = "已收到声音，未确认微信开麦；若未输入文字，请松开后重试"
    if remote_selection.active_profile(ui._config) == remote_selection.CHROMECAST_PROFILE:
        from .chromecast_client import message
        if status.raw_input_state == "chromecast_ready":
            state = "已收到按键" if status.last_button_at is not None else "按键接收已就绪"
        elif status.raw_input_state == "chromecast_waiting_wake":
            state = "等待遥控器连接"
        elif status.raw_input_state == "starting":
            state = "正在核实按键来源"
        else:
            state = message(status.raw_input_state.removeprefix("chromecast_"))
        voice_state = {
            bridge_runtime_status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING: CHATTERFLY_CLOSE_HINT,
            bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED: "语音启动失败，请查看运行日志",
            bridge_runtime_status.VOICE_RUNTIME_SHORTCUT_MISSING: "请在语音页录入快捷键",
            bridge_runtime_status.VOICE_RUNTIME_HOST_UNCONFIRMED: unconfirmed_text,
            bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED: "上一轮语音尚未结束；仍无法继续时可尝试重启服务",
            bridge_runtime_status.VOICE_RUNTIME_DOUBAO_STOP_FOCUS: "豆包可能仍在录音，切回原输入框或手动结束豆包语音",
            bridge_runtime_status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED: "语音输出未打开，请检查声音通道",
            bridge_runtime_status.VOICE_RUNTIME_OUTPUT_WRITE_FAILED: "声音未能完整送出，请检查声音通道",
        }.get(status.voice_runtime_state, "语音请先用微信输入法验证")
        if ui.localVoiceSelected:
            voice_state = ui._local_components.status(status.voice_runtime_provider, status.voice_runtime_state, ui._config)
        return f"服务运行中；{ui.currentRemoteModelName}；{state}；{voice_state}"
    connected = (
        status.state
        is bridge_runtime_status.BridgeConnectionState.CONNECTED
    )
    if connected:
        connection_text = f"{device_catalog.RC003_DISPLAY_NAME} 已连接"
    elif status.state is bridge_runtime_status.BridgeConnectionState.CONNECTING:
        connection_text = f"正在连接{device_catalog.RC003_DISPLAY_NAME}"
    elif status.state is bridge_runtime_status.BridgeConnectionState.RETRY_WAIT:
        connection_text = (
            f"{device_catalog.RC003_DISPLAY_NAME} 连接失败，等待重试"
        )
    else:
        connection_text = f"等待{device_catalog.RC003_DISPLAY_NAME}连接"
    identity_match = bridge_runtime_status.runtime_identity_matches(
        status,
        ui._current_runtime_identity,
    )
    if identity_match is True:
        identity_text = f"当前版本 {status.app_version}"
    elif identity_match is False:
        identity_text = f"其它版本 {status.app_version or '未知'}"
    else:
        identity_text = "旧版服务，来源未确认"

    ready_hid_states = {
        frida_compat.HidTapState.READY.value,
        frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
    }
    raw_ready = status.raw_input_state == "ready"
    tap_ready = status.hid_tap_state in ready_hid_states
    tap_failed = status.hid_tap_state in (
        bridge_runtime_status.FAILED_HID_TAP_STATES
        | {
            frida_compat.HidTapState.UNAVAILABLE.value,
            frida_compat.HidTapState.DISABLED.value,
        }
    )
    physicalizer_recovering = (
        status.voice_key_physicalizer_state
        in {"starting", "recovering"}
    )
    physicalizer_failed = (
        status.voice_key_physicalizer_state
        in {"failed", "stopped"}
    )
    physicalizer_ready = status.voice_key_physicalizer_state == "ready"
    if status.hid_tap_state in {"authorization_cancelled", "authorization_failed"}:
        input_text = "按键授权未完成；请在设备页点击“重新授权”"
    elif status.hid_tap_state == "system_keys":
        input_text = "系统基础按键可用" if raw_ready else "正在等待系统按键设备"
    elif status.raw_input_state == "quarbor":
        input_text = "增强按键可用" if tap_ready else "正在连接增强按键"
    elif raw_ready and tap_ready:
        if physicalizer_recovering:
            input_text = (
                "自定义按键映射可用；语音快捷键通道正在恢复"
            )
        elif physicalizer_failed:
            input_text = (
                "自定义按键映射可用；语音快捷键通道异常"
            )
        elif physicalizer_ready:
            input_text = "两个按键通道正常"
        else:
            input_text = (
                "自定义按键映射可用；语音快捷键通道正在检查"
            )
    elif raw_ready and tap_failed:
        input_text = "Windows 原始按键可用；自定义按键映射已停用"
    elif raw_ready:
        input_text = "Windows 原始按键可用；自定义按键映射正在检查"
    elif tap_ready:
        input_text = "自定义按键映射可用；普通按键监听异常"
    elif bridge_runtime_status.input_channels_failed(status):
        input_text = "两个按键通道异常"
    else:
        input_text = "按键通道正在检查"
    if not (raw_ready and tap_ready):
        if physicalizer_recovering:
            input_text += "；语音快捷键通道正在恢复"
        elif physicalizer_failed:
            input_text += "；语音快捷键通道异常"
    if status.last_button_at is not None:
        age = max(0.0, time.time() - status.last_button_at)
        if age <= 10.0:
            input_text += f"，刚收到按键（{status.last_button_source or '来源未知'}）"
    voice_text = "语音进行中" if status.voice_active else "语音空闲"
    if ui.localVoiceSelected:
        voice_text = ui._local_components.status(status.voice_runtime_provider, status.voice_runtime_state, ui._config)
    elif status.voice_runtime_state == bridge_runtime_status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING:
        voice_text = CHATTERFLY_CLOSE_HINT
    elif status.voice_runtime_state == bridge_runtime_status.VOICE_RUNTIME_OUTPUT_WRITE_FAILED:
        voice_text = "声音未能完整送出，请检查声音通道"
    elif status.voice_runtime_state == bridge_runtime_status.VOICE_RUNTIME_HOST_UNCONFIRMED:
        voice_text = unconfirmed_text
    elif status.voice_runtime_state == bridge_runtime_status.VOICE_RUNTIME_SHORTCUT_MISSING:
        voice_text = "请在语音页录入快捷键"
    stale_text = (
        "；状态更新滞后"
        if time.time() - status.updated_at
        > _BRIDGE_STATUS_STALE_AFTER_SECONDS
        else ""
    )
    return (
        f"服务运行中；{connection_text}；{identity_text}；"
        f"{input_text}；{voice_text}{stale_text}"
    )


def update_bridge_restart_recommendation(
    ui,
    status: Optional[bridge_runtime_status.BridgeRuntimeStatus],
    *,
    schedule_recovery: bool,
    status_missing_timed_out: bool = False,
) -> None:
    from PySide6.QtCore import QTimer

    recommended = bool(status_missing_timed_out)
    automatic = False
    if status is not None:
        identity_match = bridge_runtime_status.runtime_identity_matches(
            status,
            ui._current_runtime_identity,
        )
        if status.hid_tap_state in {"authorization_cancelled", "authorization_failed"}:
            recommended = False
        elif identity_match is not True:
            recommended = True
            automatic = identity_match is False and not status.voice_active
        elif bridge_runtime_status.input_channels_failed(status):
            recommended = True
            automatic = not status.voice_active
        elif status.voice_key_physicalizer_state in {"failed", "stopped"}:
            recommended = True
        elif (
            time.time() - status.updated_at
            > _BRIDGE_STATUS_STALE_AFTER_SECONDS
        ):
            recommended = True
    ui._set_bridge_restart_recommended(recommended)
    if remote_selection.active_profile(ui._config) == remote_selection.CHROMECAST_PROFILE:
        automatic = False
    if (
        automatic
        and schedule_recovery
        and not ui._bridge_recovery_attempted
        and not ui._bridge_recovery_running
        and not ui._get_bridge_launch_busy()
        and not ui._maintenance_exit_pending
        and not ui._application_exit_requested
        and not ui._application_exit_confirmed
    ):
        ui._bridge_recovery_attempted = True
        QTimer.singleShot(0, ui._start_automatic_bridge_recovery)


def button_receiver_usable(ui) -> bool:
    return bridge_runtime_status.button_receiver_usable(
        ui.activeRemoteProfile,
        raw_input_state=ui._raw_input_state,
        hid_tap_state=ui._hid_tap_state,
        voice_key_physicalizer_state=(
            ui._voice_key_physicalizer_state
        ),
    )


def set_bridge_launch_phase(ui, value: str) -> None:
    if value == ui._bridge_launch_phase:
        return
    ui._bridge_launch_phase = value
    ui.bridgeLaunchPhaseChanged.emit()


def _refresh_bridge_launch_elapsed(ui) -> None:
    elapsed = (
        0
        if ui._bridge_launch_started_at is None
        else max(0, int(time.monotonic() - ui._bridge_launch_started_at))
    )
    if elapsed == ui._bridge_launch_elapsed_seconds:
        return
    ui._bridge_launch_elapsed_seconds = elapsed
    ui.bridgeLaunchElapsedSecondsChanged.emit()


def sync_bridge_connection_status(ui, running: bool) -> None:
    if ui._get_bridge_launch_busy():
        return
    runtime_status = (
        bridge_runtime_status.read_status(ui._config_root)
        if running
        else None
    )
    status_missing_timed_out = False
    if running and runtime_status is None:
        now = time.monotonic()
        if ui._bridge_status_missing_since is None:
            ui._bridge_status_missing_since = now
            # Confirm a missing snapshot on the next regular poll
            # before dropping an established connection.
            if (
                ui._bridge_connected
                and ui._device_status_pid is not None
                and ui._device_status_key == ui.activeRemoteKey
                and not ui._remote_selection_busy
            ):
                return
        status_missing_timed_out = (
            now - ui._bridge_status_missing_since
            >= _BRIDGE_STATUS_MISSING_AFTER_SECONDS
        )
    else:
        if (
            runtime_status is not None
            and ui._bridge_status_missing_since is not None
            and ui._device_status_pid not in (None, runtime_status.pid)
        ):
            ui._set_bridge_connected(False)
        ui._bridge_status_missing_since = None
    ui._set_bridge_input_states(runtime_status)
    ui._set_bridge_connection_state(
        runtime_status.state.value
        if runtime_status is not None
        else "unknown"
        if running
        else "stopped"
    )
    connected = bool(
        runtime_status is not None
        and runtime_status.state
        is bridge_runtime_status.BridgeConnectionState.CONNECTED
    )
    ui._set_bridge_connected(connected)
    if running:
        ui._update_bridge_restart_recommendation(
            runtime_status,
            schedule_recovery=True,
            status_missing_timed_out=status_missing_timed_out,
        )
        reconnect_available = ui._can_reconnect_bridge_now(runtime_status)
        ui._set_bridge_reconnect_available(reconnect_available)
        if connected or not reconnect_available:
            ui._set_bridge_reconnect_busy(False)
        if runtime_status is not None:
            if ui._bridge_reconnect_busy and not connected:
                ui._set_bridge_launch_phase("reconnecting")
                ui._set_launch_status(
                    f"服务运行中；正在立即连接{device_catalog.RC003_DISPLAY_NAME}…"
                )
                return
            ui._set_bridge_launch_phase(
                "connected" if connected else "waiting"
            )
            ui._set_launch_status(
                ui._describe_runtime_status(runtime_status)
            )
            return
        if connected:
            ui._set_bridge_launch_phase("connected")
            ui._set_launch_status(
                f"服务运行中；{device_catalog.RC003_DISPLAY_NAME} 已连接"
            )
        else:
            ui._set_bridge_launch_phase("waiting")
            if ui._has_explicit_launch_result:
                ui._set_launch_status(
                    f"服务运行中；等待{device_catalog.RC003_DISPLAY_NAME} 连接，"
                    "首次可能约 1 分钟"
                )
            elif runtime_status is None:
                if status_missing_timed_out:
                    ui._set_bridge_launch_phase("failed")
                    ui._set_launch_status(
                        "服务状态异常；请重新启动遥控器服务"
                    )
                else:
                    ui._set_launch_status(
                        f"服务运行中；{device_catalog.RC003_DISPLAY_NAME} 状态未知，"
                        "正在检查"
                    )
            else:
                ui._set_launch_status(
                    f"服务运行中；等待{device_catalog.RC003_DISPLAY_NAME} 连接"
                )
        return

    ui._set_bridge_restart_recommended(False)
    ui._set_bridge_reconnect_available(False)
    ui._set_bridge_reconnect_busy(False)
    ui._bridge_status_missing_since = None

    previous_phase = ui._bridge_launch_phase
    if (
        ui._has_explicit_launch_result
        and previous_phase in {"waiting", "connected"}
    ):
        ui._set_bridge_launch_phase("failed")
        ui._set_launch_status("服务已退出；请查看 app.log")
    elif ui._has_explicit_launch_result and previous_phase in {
        "failed",
        "unknown",
    }:
        return
    elif not ui._has_explicit_launch_result:
        ui._set_bridge_launch_phase("idle")
        ui._set_launch_status(settings_ui.LAUNCH_NOT_STARTED_TEXT)


def refresh_bridge_status(ui) -> bool | None:
    _refresh_bridge_launch_elapsed(ui)
    if _vb_cable_test_active_event.is_set():
        return ui._bridge_running
    try:
        running = single_instance.bridge_instance_running()
    except (
        single_instance.SingleInstanceUnavailableError,
        single_instance.MutexCleanupError,
    ):
        ui._set_bridge_running(False)
        ui._set_bridge_connected(False)
        ui._set_bridge_input_states(None)
        ui._set_bridge_reconnect_available(False)
        ui._set_bridge_reconnect_busy(False)
        if (
            ui._has_explicit_launch_result
            and ui._bridge_launch_phase == "failed"
        ):
            return None
        if not ui._get_bridge_launch_busy():
            ui._set_bridge_launch_phase("unknown")
            ui._set_launch_status(settings_ui.LAUNCH_STATUS_UNKNOWN_TEXT)
        return None

    ui._set_bridge_running(running)
    ui._sync_bridge_connection_status(running)
    return running


def start_bridge_on_application_start(ui) -> None:
    if ui.configurationReadOnly:
        return
    if ui._maintenance_exit_pending:
        return
    if (
        ui._bridge_running
        and not bridge_launcher.in_process_bridge_running()
    ):
        # Upgrade path: preserve a running legacy service, but move it
        # into this process so the product does not keep two resident
        # executables after the settings shell has opened.
        ui._begin_bridge_restart(automatic=True)
        return
    if (
        ui._start_bridge_requested or ui._launch_bridge_on_app_start
    ) and not ui._bridge_running:
        ui._start_bridge_requested = False
        ui.startBridge()


def refresh_bridge_state(ui) -> None:
    if (
        ui._maintenance_exit_pending
        or ui._maintenance_exit_request is not None
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        try:
            single_instance.consume_bridge_start_request(
                ui._config_root,
                session_scoped=True,
            )
        except (
            OSError,
            single_instance.SingleInstanceUnavailableError,
        ):
            pass
        ui._start_bridge_requested = False
        return

    window_request_token = (
        single_instance.consume_settings_window_exit_request(
            ui._settings_window_hwnd
        )
    )
    if window_request_token is not None:
        exit_request = single_instance.ApplicationExitRequest(
            None,
            window_token=window_request_token,
        )
    else:
        try:
            exit_request = (
                single_instance.consume_and_acknowledge_application_exit_request(
                    ui._config_root
                )
            )
        except (
            OSError,
            single_instance.SingleInstanceUnavailableError,
        ):
            exit_request = None
    if exit_request is not None:
        ui._maintenance_exit_pending = True
        ui._maintenance_exit_request = exit_request
        ui._start_bridge_requested = False
        ui._window_hide_requested = False
        try:
            single_instance.consume_bridge_start_request(
                ui._config_root,
                session_scoped=True,
            )
        except (
            OSError,
            single_instance.SingleInstanceUnavailableError,
        ):
            pass
        ui.maintenanceExitRequested.emit()
        return

    running = ui._refresh_bridge_status()
    try:
        requested = single_instance.consume_bridge_start_request(
            ui._config_root,
            session_scoped=True,
        )
    except (
        OSError,
        single_instance.SingleInstanceUnavailableError,
    ):
        requested = False
    if requested:
        ui._start_bridge_requested = True
    if ui._start_bridge_requested:
        if running:
            ui._start_bridge_requested = False
        elif running is False and not ui._get_bridge_launch_busy():
            ui._start_bridge_requested = False
            ui.startBridge()


def save_and_launch(ui) -> None:
    from PySide6.QtCore import QTimer

    """Start the staged save/launch flow without blocking Qt."""

    if ui._get_bridge_launch_busy():
        return
    if ui._get_input_capture_in_use():
        ui._set_error_message(
            "按键录入或检测正在进行；结束后再启动遥控器服务。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    ui._has_explicit_launch_result = True
    ui._bridge_launch_started_at = time.monotonic()
    if ui._bridge_launch_elapsed_seconds != 0:
        ui._bridge_launch_elapsed_seconds = 0
        ui.bridgeLaunchElapsedSecondsChanged.emit()
    ui._set_bridge_launch_phase("saving")
    ui._set_bridge_connected(False)
    ui._set_launch_status("正在保存设置…")
    QTimer.singleShot(0, ui._continue_save_and_launch)


def continue_save_and_launch(ui) -> None:
    if ui._bridge_launch_phase != "saving":
        return
    ui._save(completion=ui._on_save_for_launch_complete)


def on_save_for_launch_complete(ui, saved: bool) -> None:
    if ui._bridge_launch_phase != "saving":
        return
    if not saved:
        ui._set_bridge_launch_phase("failed")
        ui._set_launch_status("保存未完成，未启动遥控器服务。")
        return
    ui._start_bridge_process()


def start_automatic_bridge_recovery(ui) -> None:
    if not ui._bridge_running or ui._bridge_recovery_running:
        return
    status = bridge_runtime_status.read_status(ui._config_root)
    if status is None or status.voice_active:
        return
    identity_match = bridge_runtime_status.runtime_identity_matches(
        status,
        ui._current_runtime_identity,
    )
    if identity_match is True and not ui._runtime_status_requires_restart(
        status
    ):
        ui._set_bridge_restart_recommended(False)
        return
    ui._begin_bridge_restart(automatic=True)


def reconnect_bridge_now(ui) -> None:
    from PySide6.QtCore import QTimer

    if ui.configurationReadOnly:
        return
    if (
        ui._xiaomi_driver_busy
        or ui._bridge_reconnect_busy
        or ui._maintenance_exit_pending
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        return
    running = ui._refresh_bridge_status()
    if ui._bridge_connected:
        ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
        return
    if running is False:
        ui._set_error_message(
            "遥控器服务已停止；请点击“启动服务”。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    if running is None:
        ui._set_error_message(
            "当前无法确认服务状态；请稍后重新检查。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    if not ui._bridge_reconnect_available:
        ui._set_error_message(
            "当前正在连接或暂时无法直接重连；请稍后再试。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    if bridge_launcher.reconnect_in_process_bridge_now() is not True:
        ui._set_bridge_reconnect_available(False)
        ui._set_error_message(
            "立即重连请求暂未送达；请稍后再试。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    ui._set_bridge_reconnect_busy(True)
    ui._set_bridge_launch_phase("reconnecting")
    ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    ui._set_launch_status(
        f"服务运行中；正在立即连接{device_catalog.RC003_DISPLAY_NAME}…"
    )
    QTimer.singleShot(
        _BRIDGE_RECONNECT_BUSY_TIMEOUT_MS,
        ui._finish_immediate_reconnect_feedback,
    )


def finish_immediate_reconnect_feedback(ui) -> None:
    if not ui._bridge_reconnect_busy:
        return
    ui._set_bridge_reconnect_busy(False)
    ui._refresh_bridge_status()


def begin_bridge_restart(
    ui,
    *,
    automatic: bool,
    allow_active_voice: bool = False,
) -> None:
    if ui.configurationReadOnly:
        return
    if (
        ui._remote_selection_busy
        or ui._remote_save_uncertain
        or ui._bridge_recovery_running
        or ui._maintenance_exit_pending
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        return
    if not ui._bridge_running:
        ui.startBridge()
        return
    status = bridge_runtime_status.read_status(ui._config_root)
    if status is not None and status.voice_active and not allow_active_voice:
        ui._set_error_message(
            "当前正在语音输入；结束本次语音后再重新启动服务。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    ui._bridge_recovery_running = True
    ui._has_explicit_launch_result = True
    ui._bridge_launch_started_at = time.monotonic()
    ui._set_bridge_launch_phase("restarting")
    ui._set_bridge_restart_recommended(False)
    ui._set_bridge_reconnect_available(False)
    ui._set_bridge_reconnect_busy(False)
    ui._set_bridge_connected(False)
    ui._set_bridge_input_states(None)
    ui._bridge_status_missing_since = None
    ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    ui._set_launch_status(
        "检测到旧版或按键通道异常；正在正常停止服务并启动当前版本…"
        if automatic
        else "正在正常停止服务并启动当前版本…"
    )

    def stop_for_restart() -> None:
        try:
            result = bridge_control_windows.request_bridge_exit(
                reason="automatic_restart" if automatic else "user_restart")
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI
            payload = (False, f"重新启动失败：{type(exc).__name__}")
        else:
            payload = (
                bool(result.stopped),
                result.error or "遥控器服务未能正常停止。",
            )
        ui._emit_background_result(ui._bridgeRestartStopReady, payload)

    try:
        ui._start_background_task(
            stop_for_restart,
            "remote-mic-bridge-restart",
        )
    except RuntimeError as exc:
        ui._bridge_recovery_running = False
        ui._set_bridge_launch_phase("failed")
        ui._set_bridge_restart_recommended(True)
        ui._set_launch_status(str(exc))


def on_bridge_restart_stop_ready(ui, payload: object) -> None:
    from PySide6.QtCore import QTimer

    ui._bridge_recovery_running = False
    stopped, message = payload
    if not stopped:
        ui._set_bridge_launch_phase("failed")
        ui._set_bridge_restart_recommended(True)
        ui._set_launch_status(str(message))
        return
    ui._set_bridge_running(False)
    ui._set_bridge_connected(False)
    ui._set_bridge_input_states(None)
    ui._set_bridge_reconnect_available(False)
    ui._set_bridge_reconnect_busy(False)
    ui._bridge_status_missing_since = None
    ui._set_bridge_launch_phase("starting")
    ui._set_launch_status("旧服务已退出；正在启动当前版本…")
    QTimer.singleShot(0, ui._start_bridge_process)


def clear_stale_bridge_status_before_launch(ui) -> bool:
    """Remove only a stopped bridge's last published status."""

    try:
        stale_status = bridge_runtime_status.read_status(ui._config_root)
        if stale_status is None:
            _accept_new_button_session(ui)
            return True
        if (
            bridge_launcher.in_process_bridge_running()
            or single_instance.bridge_instance_running()
        ):
            return True
        cleared = bridge_runtime_status.clear_status(
            ui._config_root,
            pid=stale_status.pid,
        )
    except (
        OSError,
        single_instance.SingleInstanceUnavailableError,
        single_instance.MutexCleanupError,
    ):
        return False
    if cleared:
        _accept_new_button_session(ui)
        return True
    replacement = bridge_runtime_status.read_status(ui._config_root)
    if replacement is None:
        _accept_new_button_session(ui)
        return True
    return replacement.pid != stale_status.pid


def _accept_new_button_session(ui):
    # The embedded bridge shares the desktop PID across restarts.
    # A receipt is fresh only after the old status has gone away.
    if ui._device_retry_old_pid is not None:
        ui._device_retry_old_pid = None
        ui.deviceButtonStateChanged.emit()


def start_bridge_process(ui) -> None:
    if ui.configurationReadOnly:
        return
    if ui.activeRemoteKey and not ui.activeRemoteReady:
        ui._set_bridge_launch_phase("failed")
        ui._set_launch_status("当前型号尚未提供接收，请在设备页重新选择。")
        return
    if ui._bridge_launch_phase not in {"saving", "starting"}:
        return
    if ui._remote_save_uncertain:
        ui._set_bridge_launch_phase("failed")
        ui._set_launch_status("设备选择尚未成功保存，请重新选择设备。")
        return
    if (
        ui._maintenance_exit_pending
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        ui._pending_bridge_launch = None
        ui._set_bridge_launch_phase("idle")
        ui._schedule_application_exit_poll()
        return
    saved_before_launch = ui._bridge_launch_phase == "saving"
    ui._set_bridge_launch_phase("starting")
    if saved_before_launch:
        ui._set_launch_status("设置已保存；正在启动遥控器服务…")
    else:
        ui._set_launch_status("正在按上次保存的设置启动遥控器服务…")
    if not ui._clear_stale_bridge_status_before_launch():
        ui._pending_bridge_launch = None
        ui._set_bridge_running(False)
        ui._set_bridge_connected(False)
        ui._set_bridge_input_states(None)
        ui._set_bridge_restart_recommended(True)
        ui._set_bridge_launch_phase("failed")
        ui._set_launch_status(
            "无法清理上次服务状态；请完全退出无线麦后重试。"
        )
        ui._schedule_application_exit_poll()
        return
    try:
        attempt = bridge_launcher.start_bridge_launch()
    except bridge_launcher.BridgeLaunchConfigurationError as exc:
        ui._finish_bridge_launch(
            bridge_launcher.LaunchResult(
                outcome=bridge_launcher.LaunchOutcome.LAUNCH_FAILED,
                command=(),
                error=type(exc).__name__,
            )
        )
        return
    if isinstance(attempt, bridge_launcher.LaunchResult):
        ui._finish_bridge_launch(attempt)
        return
    ui._pending_bridge_launch = attempt


def start_bridge(ui) -> None:
    from PySide6.QtCore import QTimer

    """Start the bridge without saving unrelated unsaved page edits."""

    if ui.configurationReadOnly:
        return
    if ui._remote_selection_busy:
        return
    if ui._chromecast_setup_client is not None:
        ui._set_error_message("谷歌启用进程尚未退出，请先重新使用当前设备完成清理。", ui._DEVICE_PAGE_INDEX)
        return
    if ui._remote_save_uncertain:
        ui._set_error_message("设备选择尚未成功保存，请重新选择设备。", ui._DEVICE_PAGE_INDEX)
        return
    if not ui.activeRemoteKey:
        ui._set_error_message("请先点击“选择设备”，确认要使用的遥控器。", ui._DEVICE_PAGE_INDEX)
        return
    if not ui.activeRemoteReady:
        ui._set_error_message("当前型号尚未提供接收，请在设备页重新选择。", ui._DEVICE_PAGE_INDEX)
        return

    if (
        ui._maintenance_exit_pending
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        return
    if ui._get_bridge_launch_busy():
        return
    if ui._settings_save_busy:
        ui._set_error_message(
            "按键映射正在保存；完成后再启动遥控器服务。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    if ui._endpoint_preflight_busy or _driver_action_active_event.is_set():
        ui._set_error_message(
            "输出端点正在处理；完成后再启动遥控器服务。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    if ui._get_input_capture_in_use():
        ui._set_error_message(
            "按键录入或检测正在进行；结束后再启动遥控器服务。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    if ui._voice_hotkey_busy:
        ui._set_error_message(
            "语音快捷键正在处理；完成后再启动遥控器服务。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    if _vb_cable_test_active_event.is_set():
        ui._set_error_message(
            "声音通道测试正在运行；测试结束后再启动遥控器服务。",
            ui._DEVICE_PAGE_INDEX,
        )
        return
    ui._has_explicit_launch_result = True
    ui._bridge_launch_started_at = time.monotonic()
    if ui._bridge_launch_elapsed_seconds != 0:
        ui._bridge_launch_elapsed_seconds = 0
        ui.bridgeLaunchElapsedSecondsChanged.emit()
    ui._set_bridge_connected(False)
    ui._set_bridge_input_states(None)
    ui._set_bridge_restart_recommended(False)
    ui._set_bridge_reconnect_available(False)
    ui._set_bridge_reconnect_busy(False)
    ui._bridge_status_missing_since = None
    ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    ui._set_bridge_launch_phase("starting")
    ui._set_launch_status(
        "正在按上次保存的设置启动遥控器服务…"
    )
    QTimer.singleShot(0, ui._start_bridge_process)


def finish_bridge_launch(
    ui,
    result: bridge_launcher.LaunchResult,
) -> None:
    ui._pending_bridge_launch = None
    _refresh_bridge_launch_elapsed(ui)
    if (
        result.outcome is bridge_launcher.LaunchOutcome.ALREADY_RUNNING
        and not bridge_launcher.in_process_bridge_running()
    ):
        ui._set_bridge_running(True)
        ui._set_bridge_connected(False)
        ui._set_bridge_input_states(None)
        ui._set_bridge_reconnect_available(False)
        ui._set_bridge_reconnect_busy(False)
        ui._bridge_status_missing_since = None
        if ui._legacy_bridge_launch_handoff_attempted:
            ui._set_bridge_launch_phase("failed")
            ui._set_bridge_restart_recommended(True)
            ui._set_launch_status(
                "旧版遥控器服务再次启动；请完全退出旧版后重新启动。"
            )
        else:
            ui._legacy_bridge_launch_handoff_attempted = True
            ui._begin_bridge_restart(
                automatic=True,
                allow_active_voice=True,
            )
        ui._schedule_application_exit_poll()
        return
    if result.outcome in {
        bridge_launcher.LaunchOutcome.STARTED,
        bridge_launcher.LaunchOutcome.ALREADY_RUNNING,
    }:
        ui._legacy_bridge_launch_handoff_attempted = False
        ui._set_bridge_running(True)
        ui._set_bridge_launch_phase("waiting")
        if (
            result.outcome is bridge_launcher.LaunchOutcome.ALREADY_RUNNING
            and not ui._maintenance_exit_pending
            and not ui._application_exit_requested
            and not ui.localVoiceSelected
            and ui._voice_program_settings.get("launch_on_bridge_start")
            is True
        ):
            ui._launch_voice_program(
                feedback_page_index=ui._DEVICE_PAGE_INDEX
            )
        ui._sync_bridge_connection_status(True)
        ui._schedule_application_exit_poll()
        return
    ui._set_bridge_running(False)
    ui._set_bridge_connected(False)
    ui._set_bridge_input_states(None)
    ui._set_bridge_restart_recommended(False)
    ui._set_bridge_reconnect_available(False)
    ui._set_bridge_reconnect_busy(False)
    ui._bridge_status_missing_since = None
    ui._set_bridge_launch_phase(
        "unknown"
        if result.outcome is bridge_launcher.LaunchOutcome.STATUS_UNKNOWN
        else "failed"
    )
    ui._set_launch_status(settings_ui.describe_launch_result(result))
    ui._schedule_application_exit_poll()


def poll_bridge_launch(ui) -> None:
    _refresh_bridge_launch_elapsed(ui)
    pending = ui._pending_bridge_launch
    if pending is None:
        return
    result = bridge_launcher.poll_bridge_launch(pending)
    if result is not None:
        ui._finish_bridge_launch(result)
