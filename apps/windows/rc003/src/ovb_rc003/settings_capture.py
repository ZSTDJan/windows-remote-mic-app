"""Manage key detection and shortcut capture from worker start to cleanup."""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Callable, List, Optional

from . import (
    bridge_runtime_status,
    element_navigation_control_windows,
    hotkey_capture_windows,
    key_detection_bridge,
    logging_setup,
    raw_input_windows,
    remote_layout,
    remote_selection,
)
from .settings_operations import _vb_cable_test_active_event


@dataclass(frozen=True)
class _InputStartResult:
    kind: str
    ok: bool
    message: str = ""
    hotkey_capture: object = None
    bridge_request: object = None
    listener: object = None
    tap: object = None


@dataclass(frozen=True)
class _InputStopResult:
    kind: str
    ok: bool
    message: str = ""
    hotkey_capture: object = None
    bridge_request: object = None
    listener: object = None
    tap: object = None


def initialize_worker(ui) -> None:
    ui._input_worker_result_lock = threading.Lock()
    ui._input_worker_result = None


def initialize(ui) -> None:
    from PySide6.QtWidgets import QApplication

    ui._key_detection_listener = None
    ui._key_detection_tap = None
    ui._key_detection_bridge_request = None
    ui._key_detection_started_at = 0.0
    ui._key_detection_tap_usages = set()
    ui._key_detection_active = False
    ui._key_detection_text = ""
    ui._rawKeyDetected.connect(ui._on_raw_key_detected)
    ui._hidTapDetectionStatus.connect(ui._on_hid_tap_detection_status)
    ui._hotkey_capture = None
    ui._pending_hotkey_capture_result = None
    ui._qt_hotkey_tokens: List[str] = []
    ui._qt_hotkey_pressed_keys: set[str] = set()
    ui._qt_hotkey_primary_key: Optional[int] = None
    ui._hotkeyCaptureResult.connect(ui._on_hotkey_capture_result)
    ui._hotkeyCaptureFailed.connect(ui._on_hotkey_capture_failed)
    application = QApplication.instance()
    if application is not None:
        application.installEventFilter(ui)
    ui._input_operation_kind = ""
    ui._input_operation_phase = "idle"
    ui._input_operation_token = 0
    ui._input_operation_cancel_event: Optional[threading.Event] = None
    ui._input_cleanup_requested = False
    ui._pending_key_detection_stop_message = ""
    ui._inputOperationReady.connect(ui._on_input_operation_ready)


def _set_key_detection_text(ui, text: str) -> None:
    if text != ui._key_detection_text:
        ui._key_detection_text = text
        ui.keyDetectionTextChanged.emit()


def get_hotkey_capture_active(ui) -> bool:
    return ui._hotkey_capture is not None or (
        ui._input_operation_kind == "hotkey"
        and ui._input_operation_phase != "idle"
    )


def get_input_capture_in_use(ui) -> bool:
    return bool(
        ui._input_operation_phase != "idle"
        or ui._hotkey_capture is not None
        or ui._key_detection_bridge_request is not None
        or ui._key_detection_listener is not None
        or ui._key_detection_tap is not None
    )


def reset_qt_hotkey_capture_state(ui) -> None:
    ui._qt_hotkey_tokens.clear()
    ui._qt_hotkey_pressed_keys.clear()
    ui._qt_hotkey_primary_key = None


def event_filter(ui, watched, event):  # noqa: N802 - Qt override
    from PySide6.QtCore import QEvent, Qt

    event_type = event.type()
    if event_type not in {
        QEvent.Type.KeyPress,
        QEvent.Type.KeyRelease,
    }:
        return False
    if (
        ui._input_operation_kind != "hotkey"
        or ui._input_operation_phase != "active"
        or ui._hotkey_capture is None
    ):
        if ui._get_input_capture_in_use():
            return False
        # A swallowed low-level edge never becomes a Qt event. This
        # fallback also covers message-based remote keyboard input.
        key_vks = {
            Qt.Key.Key_Up: 0x26, Qt.Key.Key_Down: 0x28,
            Qt.Key.Key_Left: 0x25, Qt.Key.Key_Right: 0x27,
            Qt.Key.Key_Return: 0x0D, Qt.Key.Key_Enter: 0x0D,
            Qt.Key.Key_Escape: 0x1B, Qt.Key.Key_Menu: 0x5D,
            Qt.Key.Key_PageUp: 0x21, Qt.Key.Key_PageDown: 0x22,
            Qt.Key.Key_VolumeUp: 0xAF, Qt.Key.Key_VolumeDown: 0xAE,
        }
        vk = key_vks.get(event.key())
        if vk is None:
            return False
        return element_navigation_control_windows.route_local_navigation_key(
            vk, event_type == QEvent.Type.KeyPress, event.isAutoRepeat(),
            event.modifiers() != Qt.KeyboardModifier.NoModifier,
        )
    key = int(event.key())
    if key == Qt.Key.Key_Escape.value:
        return False
    raw_modifiers = event.modifiers()
    modifiers = int(getattr(raw_modifiers, "value", raw_modifiers))
    return ui._capture_hotkey_qt_event(
        key,
        modifiers,
        event.text(),
        event_type == QEvent.Type.KeyPress,
        event.isAutoRepeat(),
        native_virtual_key=int(event.nativeVirtualKey()),
        native_scan_code=int(event.nativeScanCode()),
    )


def set_key_detection_active_state(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._key_detection_active:
        return
    ui._key_detection_active = value
    ui.keyDetectionActiveChanged.emit()


def set_input_operation_state(ui, kind: str, phase: str) -> None:
    previous_hotkey_active = ui._get_hotkey_capture_active()
    previous_in_use = ui._get_input_capture_in_use()
    changed = (
        kind != ui._input_operation_kind
        or phase != ui._input_operation_phase
    )
    ui._input_operation_kind = kind
    ui._input_operation_phase = phase
    if changed or previous_in_use != ui._get_input_capture_in_use():
        ui.inputOperationChanged.emit()
    if previous_hotkey_active != ui._get_hotkey_capture_active():
        ui.hotkeyCaptureActiveChanged.emit()


def stop_input_resources(kind: str,
    *,
    hotkey_capture=None,
    bridge_request=None,
    listener=None,
    tap=None,
) -> _InputStopResult:
    errors: List[str] = []
    remaining_capture = hotkey_capture
    remaining_request = bridge_request
    remaining_listener = listener
    remaining_tap = tap

    if hotkey_capture is not None:
        try:
            hotkey_capture.stop()
        except Exception as exc:  # noqa: BLE001 - returned to Qt
            errors.append(f"停止键盘快捷键录入时出错：{exc}")
        else:
            remaining_capture = None
    if bridge_request is not None:
        try:
            key_detection_bridge.cancel_detection(bridge_request)
        except Exception as exc:  # noqa: BLE001 - returned to Qt
            errors.append(f"停止后台按键检测时出错：{exc}")
        else:
            remaining_request = None
    if listener is not None:
        try:
            listener.stop()
        except Exception as exc:  # noqa: BLE001 - returned to Qt
            errors.append(f"停止 Windows 按键通道时出错：{exc}")
        else:
            remaining_listener = None
    if tap is not None:
        try:
            tap.stop()
        except Exception as exc:  # noqa: BLE001 - returned to Qt
            errors.append(f"停止补充按键通道时出错：{exc}")
        else:
            remaining_tap = None
    return _InputStopResult(
        kind=kind,
        ok=not errors,
        message="；".join(errors),
        hotkey_capture=remaining_capture,
        bridge_request=remaining_request,
        listener=remaining_listener,
        tap=remaining_tap,
    )


def start_hotkey_capture_worker(
    ui,
    cancel_event: threading.Event,
    operation_token: int,
) -> _InputStartResult:
    logger = logging_setup.get_logger(ui._config_root)

    def report_capture(chord: str) -> None:
        logger.info(
            "settings hotkey capture: hook emitted token=%s chord=%s",
            operation_token,
            chord,
        )
        ui._hotkeyCaptureResult.emit((operation_token, chord))

    capture = hotkey_capture_windows.HotkeyCapture(
        report_capture,
        accept_injected=True,
        isolated=True,
        on_error=lambda message: ui._hotkeyCaptureFailed.emit((operation_token, message)),
    )
    try:
        capture.start()
    except Exception as exc:  # noqa: BLE001 - returned to Qt
        logger.error(
            "settings hotkey capture: hook start failed token=%s error=%s",
            operation_token,
            exc,
        )
        if getattr(capture, "is_running", False):
            return _InputStartResult(
                "hotkey",
                False,
                f"无法启动键盘快捷键录入：{exc}",
                hotkey_capture=capture,
            )
        return _InputStartResult(
            "hotkey",
            False,
            f"无法启动键盘快捷键录入：{exc}",
        )
    if cancel_event.is_set():
        stopped = ui._stop_input_resources(
            "hotkey", hotkey_capture=capture
        )
        return _InputStartResult(
            "hotkey",
            False,
            stopped.message,
            hotkey_capture=stopped.hotkey_capture,
        )
    logger.info(
        "settings hotkey capture: hook ready token=%s running=%s",
        operation_token,
        bool(getattr(capture, "is_running", False)),
    )
    return _InputStartResult(
        "hotkey", True, hotkey_capture=capture
    )


def start_key_detection_worker(
    ui,
    cancel_event: threading.Event,
    *,
    bridge_running: bool,
    physical_bindings: dict,
) -> _InputStartResult:
    from . import remote_selection
    if ui._chromecast_setup_client is not None:
        return _InputStartResult("key_detection", False, "谷歌启用进程尚未退出，请先重新使用当前设备完成清理。")
    selected_key = remote_selection.active_key(ui._config)
    if not selected_key:
        return _InputStartResult("key_detection", False, "请先在设备页选择要使用的遥控器。")
    if bridge_running:
        try:
            request = key_detection_bridge.request_detection(
                ui._config_root
            )
        except OSError as exc:
            return _InputStartResult(
                "key_detection",
                False,
                f"无法启动后台服务的按键测试：{exc}",
            )
        if cancel_event.is_set():
            stopped = ui._stop_input_resources(
                "key_detection", bridge_request=request
            )
            return _InputStartResult(
                "key_detection",
                False,
                stopped.message,
                bridge_request=stopped.bridge_request,
            )
        return _InputStartResult(
            "key_detection", True, bridge_request=request
        )

    if ui.activeRemoteProfile == remote_selection.CHROMECAST_PROFILE:
        from .chromecast_client import Client
        listener = Client(selected_key, mode="detect", on_edge=lambda edge:
            ui._rawKeyDetected.emit(edge.button, "") if edge.action == "down" else None,
            on_voice=lambda event: ui._rawKeyDetected.emit("mic", "")
            if event["event"] == "mic" else None)
        try:
            listener.start(cancel_event=cancel_event)
            return _InputStartResult("key_detection", True, listener=listener)
        except Exception as exc:
            stopped = ui._stop_input_resources("key_detection", listener=listener)
            return _InputStartResult("key_detection", False,
                                     str(exc) if stopped.listener is None else stopped.message,
                                     listener=stopped.listener)

    from . import quarbor_input_windows, xiaomi_input_recovery_windows
    listener = None
    tap = None
    try:
        if xiaomi_input_recovery_windows.enhanced_keys_bound(selected_key):
            tap = quarbor_input_windows.QuarborReceiver(
                selected_key, ui._on_key_detection_hid_report,
                ui._on_key_detection_tap_status,
            )
            tap.start()
        else:
            paths = raw_input_windows.enumerate_matching_device_paths()
            device_path = remote_selection.selected_raw_path(paths, selected_key)
            listener = raw_input_windows.RawInputButtonListener(
                lambda *_: None, ui._on_raw_input_event,
            )
            listener.set_physical_bindings(physical_bindings)
            listener.start(device_path)
    except Exception:
        stopped = ui._stop_input_resources(
            "key_detection", listener=listener, tap=tap
        )
        message = "增强按键通道启动失败" if tap is not None else "Windows 按键通道启动失败"
        return _InputStartResult(
            "key_detection", False, stopped.message or message,
            listener=stopped.listener, tap=stopped.tap,
        )
    if cancel_event.is_set():
        stopped = ui._stop_input_resources(
            "key_detection", listener=listener, tap=tap
        )
        return _InputStartResult(
            "key_detection",
            False,
            stopped.message,
            listener=stopped.listener,
            tap=stopped.tap,
        )
    return _InputStartResult("key_detection", True, listener=listener, tap=tap)


def begin_input_operation_start(
    ui,
    kind: str,
    worker: Callable[[threading.Event, int], _InputStartResult],
) -> bool:
    if ui._remote_selection_busy or ui._application_exit_requested or ui._window_hide_requested:
        return False
    if ui._get_input_capture_in_use():
        message = "另一项按键输入操作正在进行，请先结束。"
        if kind == "hotkey":
            ui.hotkeyCaptureError.emit(message)
        else:
            _set_key_detection_text(ui, message)
        return False
    ui._input_operation_token += 1
    token = ui._input_operation_token
    ui._take_input_worker_result()
    if kind == "hotkey":
        ui._pending_hotkey_capture_result = None
        ui._reset_qt_hotkey_capture_state()
    cancel_event = threading.Event()
    ui._input_operation_cancel_event = cancel_event
    ui._set_input_operation_state(kind, "starting")

    def run() -> None:
        try:
            result = worker(cancel_event, token)
        except Exception as exc:  # noqa: BLE001 - marshal to Qt
            result = _InputStartResult(
                kind,
                False,
                f"按键输入操作启动失败：{type(exc).__name__}",
            )
        ui._record_input_worker_result(token, "start", result)
        ui._emit_background_result(
            ui._inputOperationReady,
            (token, "start", result),
        )

    try:
        ui._start_background_task(run, f"{kind}-start")
    except Exception as exc:
        ui._input_operation_cancel_event = None
        ui._set_input_operation_state("", "idle")
        message = f"无法启动按键输入后台任务：{exc}"
        if kind == "hotkey":
            ui.hotkeyCaptureError.emit(message)
        else:
            _set_key_detection_text(ui, message)
        return False
    return True


def request_input_stop(
    ui,
    *,
    kind: str = "",
    key_detection_success_message: str = "",
) -> bool:
    if key_detection_success_message:
        ui._pending_key_detection_stop_message = (
            key_detection_success_message
        )
    if ui._input_operation_phase == "starting":
        if kind and kind != ui._input_operation_kind:
            return False
        cancel_event = ui._input_operation_cancel_event
        if cancel_event is not None:
            cancel_event.set()
        return True
    if ui._input_operation_phase == "stopping":
        return not kind or kind == ui._input_operation_kind

    active_kind = ui._input_operation_kind
    if not active_kind:
        if ui._hotkey_capture is not None:
            active_kind = "hotkey"
        elif (
            ui._key_detection_bridge_request is not None
            or ui._key_detection_listener is not None
            or ui._key_detection_tap is not None
        ):
            active_kind = "key_detection"
    if kind and active_kind and kind != active_kind:
        return False
    if not active_kind:
        if not kind or kind == "hotkey":
            ui._reset_qt_hotkey_capture_state()
        ui._set_key_detection_active_state(False)
        ui._set_input_operation_state("", "idle")
        ui._after_input_operation_change()
        return True

    ui._input_operation_token += 1
    token = ui._input_operation_token
    ui._take_input_worker_result()
    ui._set_input_operation_state(active_kind, "stopping")
    if active_kind == "hotkey":
        ui._reset_qt_hotkey_capture_state()
    capture = ui._hotkey_capture
    bridge_request = ui._key_detection_bridge_request
    listener = ui._key_detection_listener
    tap = ui._key_detection_tap
    ui._hotkey_capture = None
    ui._key_detection_bridge_request = None
    ui._key_detection_listener = None
    ui._key_detection_tap = None

    def run() -> None:
        result = ui._stop_input_resources(
            active_kind,
            hotkey_capture=capture,
            bridge_request=bridge_request,
            listener=listener,
            tap=tap,
        )
        ui._record_input_worker_result(token, "stop", result)
        ui._emit_background_result(
            ui._inputOperationReady,
            (token, "stop", result),
        )

    try:
        ui._start_background_task(run, f"{active_kind}-stop")
    except Exception as exc:
        ui._hotkey_capture = capture
        ui._key_detection_bridge_request = bridge_request
        ui._key_detection_listener = listener
        ui._key_detection_tap = tap
        ui._set_input_operation_state(active_kind, "active")
        message = f"无法启动按键输入停止任务：{exc}"
        if active_kind == "hotkey":
            ui.hotkeyCaptureError.emit(message)
        else:
            _set_key_detection_text(ui, message)
        _fail_pending_input_cleanup(ui, message)
        return False
    return True


def on_input_operation_ready(ui, payload: object) -> None:
    if ui._background_shutdown_event.is_set():
        return
    token, action, result = payload
    if token != ui._input_operation_token:
        return
    ui._clear_input_worker_result(token, action)
    hotkey_start_cancelled = bool(
        action == "start" and result.kind == "hotkey"
        and ui._input_operation_cancel_event is not None
        and ui._input_operation_cancel_event.is_set()
    )
    ui._input_operation_cancel_event = None
    if action == "start":
        ui._hotkey_capture = result.hotkey_capture
        ui._key_detection_bridge_request = result.bridge_request
        ui._key_detection_listener = result.listener
        ui._key_detection_tap = result.tap
        has_resource = bool(
            result.hotkey_capture is not None
            or result.bridge_request is not None
            or result.listener is not None
            or result.tap is not None
        )
        if result.ok or has_resource:
            ui._set_input_operation_state(result.kind, "active")
        else:
            ui._set_input_operation_state("", "idle")
        if result.kind == "hotkey":
            if result.message:
                ui.hotkeyCaptureError.emit(result.message)
            # The child's error/EOF and the start worker's ready
            # signal can arrive in either order. Cancellation still
            # owns the handoff after the worker's last flag check.
            if hotkey_start_cancelled:
                ui._pending_hotkey_capture_result = None
                if has_resource:
                    ui._request_input_stop(kind="hotkey")
                else:
                    ui._after_input_operation_change()
                return
            pending_hotkey = ui._pending_hotkey_capture_result
            ui._pending_hotkey_capture_result = None
            if (
                result.ok
                and pending_hotkey is not None
                and not ui._window_hide_requested
                and not ui._application_exit_requested
                and not ui._input_cleanup_requested
            ):
                ui._on_hotkey_capture_result(pending_hotkey)
        else:
            ui._set_key_detection_active_state(has_resource)
            if result.ok:
                ui._key_detection_tap_usages.clear()
                ui._key_detection_started_at = time.monotonic()
                if result.bridge_request is not None:
                    message = "请按下要检测的遥控器按键"
                elif result.tap is not None:
                    message = ("增强按键已连接，请按要检测的按键"
                               if result.tap.status == "ready" else "正在连接增强按键")
                elif ui.isRc003Device:
                    message = "请按 Windows 能识别的遥控器按键"
                else:
                    message = "只能检测 Windows 可识别按键；返回键、音量键可能测不到"
                _set_key_detection_text(ui, message + "；检测时不执行映射")
            elif result.message:
                _set_key_detection_text(ui, result.message)
        if (
            ui._window_hide_requested
            or ui._application_exit_requested
            or ui._input_cleanup_requested
        ) and ui._get_input_capture_in_use():
            ui._request_input_stop()
        else:
            ui._after_input_operation_change()
        return

    ui._hotkey_capture = result.hotkey_capture
    ui._key_detection_bridge_request = result.bridge_request
    ui._key_detection_listener = result.listener
    ui._key_detection_tap = result.tap
    has_resource = bool(
        result.hotkey_capture is not None
        or result.bridge_request is not None
        or result.listener is not None
        or result.tap is not None
    )
    if has_resource:
        ui._set_input_operation_state(result.kind, "active")
    else:
        ui._set_input_operation_state("", "idle")
    if result.kind == "key_detection":
        ui._set_key_detection_active_state(has_resource)
        if not has_resource and ui._pending_key_detection_stop_message:
            _set_key_detection_text(ui,
                ui._pending_key_detection_stop_message
            )
        ui._pending_key_detection_stop_message = ""
    elif result.kind == "hotkey":
        ui._pending_hotkey_capture_result = None
    if result.message:
        if result.kind == "hotkey":
            ui.hotkeyCaptureError.emit(result.message)
        else:
            _set_key_detection_text(ui, result.message)
        _fail_pending_input_cleanup(ui, result.message)
        return
    ui._after_input_operation_change()


def _fail_pending_input_cleanup(ui, message: str) -> None:
    if ui._input_cleanup_requested:
        ui._input_cleanup_requested = False
        ui.inputCleanupFailed.emit(message)
    if ui._window_hide_requested:
        ui._window_hide_requested = False
        ui.windowHideFailed.emit(message)
    if ui._application_exit_requested:
        ui._fail_application_exit(message)


def after_input_operation_change(ui) -> None:
    if ui._input_cleanup_requested and not ui._get_input_capture_in_use():
        ui._input_cleanup_requested = False
        ui.inputCleanupReady.emit()
    if ui._window_hide_requested and not ui._get_input_capture_in_use():
        ui._window_hide_requested = False
        ui.windowHideReady.emit()
    ui._schedule_application_exit_poll()


def cancel_pending_window_hide(ui) -> None:
    ui._window_hide_requested = False


def prepare_for_window_hide(ui) -> None:
    if ui._window_hide_requested:
        return
    if not ui._get_input_capture_in_use():
        ui.windowHideReady.emit()
        return
    ui._window_hide_requested = True
    if not ui._request_input_stop():
        ui._window_hide_requested = False
        ui.windowHideFailed.emit(
            "无法停止正在进行的按键录入或检测。"
        )


def stop_input_capture(ui) -> bool:
    """Stop any active input operation before navigation or prompts."""

    if ui._input_cleanup_requested:
        return True
    if not ui._get_input_capture_in_use():
        ui.inputCleanupReady.emit()
        return True
    ui._input_cleanup_requested = True
    if ui._request_input_stop():
        return True
    ui._input_cleanup_requested = False
    ui.inputCleanupFailed.emit(
        "无法停止正在进行的按键录入或检测。"
    )
    return False


def on_raw_input_event(ui, event: raw_input_windows.RawInputEvent) -> None:
    if not event.is_pressed:
        return
    if event.source == "keyboard":
        vkey = "--" if event.vkey is None else f"0x{event.vkey:02X}"
        make_code = "--" if event.make_code is None else f"0x{event.make_code:02X}"
        flags = "--" if event.flags is None else f"0x{event.flags:04X}"
        details = (
            f"Windows 按键事件：键值={vkey}，扫描码={make_code}，"
            f"标志={flags}"
        )
    else:
        details = f"Windows 按键报告：{event.report.hex(' ')}"
    if event.usages:
        details += "，按键值=" + ",".join(
            f"0x{usage:04X}" for usage in event.usages
        )
    if event.decode_error:
        details += "，报告未能完整识别"
    ui._rawKeyDetected.emit(event.button_id or "", details)


def on_raw_key_detected(ui, button_id: str, details: str) -> None:
    """Handle one physical press on the Qt GUI thread.

    Raw Input emits only a logical button id; this detector never
    executes the configured action. It stops after the first press,
    selects the corresponding row, and leaves the user in control of
    choosing/saving the Windows mapping.
    """

    if (
        not ui._key_detection_active
        or ui._input_operation_phase != "active"
    ):
        return
    if ui.activeRemoteProfile == remote_selection.CHROMECAST_PROFILE:
        try:
            logging_setup.get_logger(ui._config_root).info("Chromecast key detection: gui_accepted=1")
        except Exception:
            pass
    stop_requested = ui.stopKeyDetection()
    if button_id:
        ui.selectButton(button_id)
        display_name = remote_layout.display_names(ui.activeRemoteProfile).get(button_id, button_id)
        result = f"已检测：{display_name}；修改完成后会自动保存"
    else:
        result = "检测到未知按键"
    if not stop_requested:
        result += "；检测未停止，请点击“停止测试”"
    elif not button_id:
        detail_text = details.strip().rstrip("。")
        if detail_text:
            result += f"；{detail_text}"
    _set_key_detection_text(ui, result)


def on_key_detection_hid_report(ui, report_id: int, payload: bytes) -> None:
    if (
        report_id != 1
        or len(payload) != 6
        or not ui._key_detection_active
        or ui._input_operation_phase != "active"
    ):
        return
    active = {
        int.from_bytes(payload[index : index + 2], "little")
        for index in range(0, len(payload), 2)
    } & set(ui._KEY_DETECTION_USAGE_TO_BUTTON)
    pressed = active - ui._key_detection_tap_usages
    ui._key_detection_tap_usages = set(active)
    if not pressed:
        return
    usage = sorted(pressed)[0]
    button_id = ui._KEY_DETECTION_USAGE_TO_BUTTON[usage]
    ui._rawKeyDetected.emit(
        button_id,
        f"补充按键报告：按键值=0x{usage:04X}",
    )


def on_key_detection_tap_status(ui, status: str, detail: str) -> None:
    ui._hidTapDetectionStatus.emit(status, detail)


def on_hid_tap_detection_status(ui, status: str, detail: str) -> None:
    if (
        not ui._key_detection_active
        or ui._input_operation_phase != "active"
    ):
        return
    if status == "ready":
        _set_key_detection_text(ui, "增强按键已连接，请按要检测的按键")
    elif status == "recovering":
        _set_key_detection_text(ui, "正在重新连接这只遥控器的增强按键")


def on_hotkey_capture_failed(ui, payload: object) -> None:
    token, message = payload
    if token != ui._input_operation_token or ui._input_operation_kind != "hotkey":
        return
    ui._pending_hotkey_capture_result = None
    ui._request_input_stop(kind="hotkey")
    ui.hotkeyCaptureError.emit(str(message))


def on_hotkey_capture_result(ui, payload: object) -> None:
    """Forward a hook-thread result to QML on the GUI thread."""

    logger = logging_setup.get_logger(ui._config_root)
    try:
        operation_token, chord = payload
        operation_token = int(operation_token)
        chord = str(chord)
    except (TypeError, ValueError):
        logger.warning("settings hotkey capture: malformed hook result ignored")
        return
    if (
        operation_token != ui._input_operation_token
        or ui._input_operation_kind != "hotkey"
        or ui._input_cleanup_requested
        or ui._window_hide_requested
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        logger.warning(
            "settings hotkey capture: result ignored token=%s current_token=%s "
            "kind=%s phase=%s chord=%s",
            operation_token,
            ui._input_operation_token,
            ui._input_operation_kind,
            ui._input_operation_phase,
            chord,
        )
        return
    if ui._input_operation_phase == "starting":
        if ui._pending_hotkey_capture_result is None:
            ui._pending_hotkey_capture_result = (operation_token, chord)
            logger.info(
                "settings hotkey capture: result queued during start "
                "token=%s chord=%s",
                operation_token,
                chord,
            )
        return
    if (
        ui._input_operation_phase != "active"
        or ui._hotkey_capture is None
    ):
        logger.warning(
            "settings hotkey capture: active result had no live owner "
            "token=%s phase=%s chord=%s",
            operation_token,
            ui._input_operation_phase,
            chord,
        )
        return
    logger.info(
        "settings hotkey capture: forwarding to QML token=%s chord=%s",
        operation_token,
        chord,
    )
    ui._reset_qt_hotkey_capture_state()
    ui.hotkeyCaptured.emit(chord)


def _key_detection_unavailable_message(ui, status: bridge_runtime_status.BridgeRuntimeStatus) -> str:
    raw = status.raw_input_state
    if (status.hid_tap_state in {"authorization_cancelled", "authorization_failed"}
            or raw == "chromecast_permission_cancelled"):
        return "按键授权未完成，请到「设备」页点「重新授权」。"
    if ui.activeRemoteProfile == remote_selection.CHROMECAST_PROFILE:
        if raw == "chromecast_waiting_wake":
            return "请按一下方向键唤醒遥控器，再测试按键。"
        if raw in {"starting", "chromecast_recovering"}:
            return "正在连接遥控器，请连上后再测试按键。"
        if (raw == "chromecast_input_payload_unavailable"
                and status.state is bridge_runtime_status.BridgeConnectionState.CONNECTED):
            if ui.xiaomiEnhancedKeys:
                return "已启用备用按键驱动，按键数据仍不完整。请到「支持」页导出日志。"
            return "按键数据不完整，可到「支持」页试用「备用按键驱动」。"
    return "暂时收不到按键，请到「设备」页检查遥控器连接。"


def start_key_detection(ui) -> None:
    """Listen for one real RC003 press without executing its action."""

    logger = logging_setup.get_logger(ui._config_root)

    def blocked(reason: str, text: str) -> None:
        logger.info("key detection start blocked: %s", reason)
        _set_key_detection_text(ui, text)
        ui._set_error_message(text, ui._BUTTONS_PAGE_INDEX)

    if ui._key_detection_active:
        logger.info("key detection start ignored: already_active")
        return
    if ui._get_input_capture_in_use():
        blocked("input_capture_busy", "请先结束正在进行的按键操作，再测试遥控器按键。")
        return
    if ui._get_bridge_launch_busy():
        blocked("service_starting",
            "遥控器服务正在启动，请稍后再测试遥控器按键。"
        )
        return
    if _vb_cable_test_active_event.is_set():
        blocked("audio_test_active",
            "请先结束声音通道测试，再测试遥控器按键。"
        )
        return
    if not remote_selection.runtime_ready(ui._selected_device_id()):
        blocked("device_not_ready",
            "请先在设备页选择已适配的遥控器。"
        )
        return
    bridge_running = ui._refresh_bridge_status()
    if bridge_running is None:
        blocked("service_status_unavailable",
            "无法确认后台服务状态；请关闭设置窗口和服务后重试"
        )
        return
    if bridge_running:
        runtime_status = bridge_runtime_status.read_status(ui._config_root)
        if runtime_status is None:
            blocked("input_status_unavailable",
                "暂时查不到按键状态，请到「设备」页检查连接后再试。"
            )
            return
        if not bridge_runtime_status.input_channels_ready(runtime_status):
            blocked("input_channel_unavailable", _key_detection_unavailable_message(ui, runtime_status))
            return
    logger.info("key detection start accepted: service_running=%s", bool(bridge_running))
    ui._set_error_message("", ui._BUTTONS_PAGE_INDEX)
    ui._set_status_message("", ui._BUTTONS_PAGE_INDEX)
    _set_key_detection_text(ui, "正在启动按键测试…")
    physical_bindings = dict(
        ui._bindings.get("physical_bindings", {})
    )
    ui._begin_input_operation_start(
        "key_detection",
        lambda cancel_event, _operation_token: ui._start_key_detection_worker(
            cancel_event,
            bridge_running=bool(bridge_running),
            physical_bindings=physical_bindings,
        ),
    )


def poll_key_detection_bridge(ui) -> None:
    request = ui._key_detection_bridge_request
    if not ui._key_detection_active:
        return
    if not ui.isRc003Device and ui._key_detection_listener is not None:
        from .chromecast_client import Client, message
        receiver = ui._key_detection_listener
        if isinstance(receiver, Client) and (receiver.finished.is_set() or receiver.failed.is_set()):
            ui._request_input_stop(kind="key_detection",
                                     key_detection_success_message=message(receiver.reason))
            return
    if (
        time.monotonic() - ui._key_detection_started_at
        >= ui._KEY_DETECTION_TIMEOUT_SECONDS
    ):
        timeout_text = "未检测到按键，请确认遥控器已连接，再点“测试遥控器按键”重试。"
        ui._key_detection_started_at = 0.0
        ui._key_detection_tap_usages.clear()
        ui._request_input_stop(
            kind="key_detection",
            key_detection_success_message=timeout_text,
        )
        return
    if request is None:
        return
    button_id = key_detection_bridge.poll_detection(request)
    if button_id is not None:
        ui._on_raw_key_detected(button_id, " 来源=后台服务。")
    elif not ui.isRc003Device:
        status = bridge_runtime_status.read_status(ui._config_root)
        if status is not None and not bridge_runtime_status.input_channels_ready(status):
            ui._request_input_stop(
                kind="key_detection",
                key_detection_success_message=_key_detection_unavailable_message(ui, status),
            )


def _start_hotkey_capture(ui, *, enforce_voice_provider: bool) -> bool:
    # A new recorder can consume the current session's closing shortcut.
    if ui._bridge_running:
        ui._refresh_bridge_status()
    if ui.voiceRuntimeBusy:
        ui.hotkeyCaptureError.emit("请等本次录音结束后再录入快捷键。")
        return False
    logger = logging_setup.get_logger(ui._config_root)
    logger.info(
        "settings hotkey capture: start requested kind=%s phase=%s "
        "has_capture=%s key_detection=%s voice_busy=%s",
        ui._input_operation_kind,
        ui._input_operation_phase,
        ui._hotkey_capture is not None,
        ui._key_detection_active,
        ui._voice_hotkey_busy,
    )
    accepted = ui._begin_input_operation_start(
        "hotkey", ui._start_hotkey_capture_worker
    )
    logger.info(
        "settings hotkey capture: start request accepted=%s token=%s",
        accepted,
        ui._input_operation_token,
    )
    return accepted


def request_start_hotkey_capture(ui) -> bool:
    """Start the voice-page shortcut recorder."""

    return _start_hotkey_capture(ui, enforce_voice_provider=True)


def start_mapping_hotkey_capture(ui) -> bool:
    """Start the ordinary button-mapping shortcut recorder."""

    return _start_hotkey_capture(ui, enforce_voice_provider=False)


def stop_hotkey_capture(ui) -> bool:
    """Stop the recorder, including Cancel/window close."""

    logger = logging_setup.get_logger(ui._config_root)
    logger.info(
        "settings hotkey capture: stop requested kind=%s phase=%s "
        "has_capture=%s",
        ui._input_operation_kind,
        ui._input_operation_phase,
        ui._hotkey_capture is not None,
    )
    accepted = ui._request_input_stop(kind="hotkey")
    logger.info(
        "settings hotkey capture: stop request accepted=%s token=%s",
        accepted,
        ui._input_operation_token,
    )
    return accepted


def request_capture_hotkey_qt_event(
    ui,
    key: int,
    modifiers: int,
    text: str,
    pressed: bool,
    auto_repeat: bool,
) -> bool:
    """Capture focused Qt key events when no low-level edge arrives."""

    return ui._capture_hotkey_qt_event(
        key, modifiers, text, pressed, auto_repeat
    )


def capture_hotkey_qt_event(
    ui, qt_hotkey_token,
    qt_modifier_key_tokens,
    qt_modifier_flag_tokens,
    key: int,
    modifiers: int,
    text: str,
    pressed: bool,
    auto_repeat: bool,
    *,
    native_virtual_key: int = 0,
    native_scan_code: int = 0,
) -> bool:
    if (
        ui._input_operation_kind != "hotkey"
        or ui._input_operation_phase != "active"
        or ui._hotkey_capture is None
    ):
        return False
    key = int(key)
    modifiers = int(modifiers)
    token = qt_hotkey_token(
        key, text, modifiers,
        native_virtual_key=native_virtual_key,
        native_scan_code=native_scan_code,
    )
    if not token:
        return False
    if auto_repeat:
        return True

    modifier_family = qt_modifier_key_tokens.get(key)
    if modifier_family is not None:
        logging_setup.get_logger(ui._config_root).info(
            "settings hotkey capture: Qt modifier edge pressed=%s "
            "native_vk=0x%X native_scan=0x%X resolved=%s",
            pressed, native_virtual_key, native_scan_code, token,
        )
    if pressed:
        for flag, modifier_token in qt_modifier_flag_tokens:
            family_tokens = {modifier_token, f"l{modifier_token}", f"r{modifier_token}"}
            if (
                modifiers & flag
                and token not in family_tokens
                and not family_tokens.intersection(ui._qt_hotkey_tokens)
            ):
                ui._qt_hotkey_tokens.append(modifier_token)
        if token not in ui._qt_hotkey_pressed_keys:
            ui._qt_hotkey_pressed_keys.add(token)
            # Replace a flag-only inference once its actual edge arrives.
            if (
                modifier_family is not None
                and modifier_family != token
                and modifier_family in ui._qt_hotkey_tokens
                and modifier_family not in ui._qt_hotkey_pressed_keys
            ):
                index = ui._qt_hotkey_tokens.index(modifier_family)
                ui._qt_hotkey_tokens[index] = token
            if token not in ui._qt_hotkey_tokens:
                ui._qt_hotkey_tokens.append(token)
        if modifier_family is None:
            ui._qt_hotkey_primary_key = key
        return True

    was_pressed = token in ui._qt_hotkey_pressed_keys
    ui._qt_hotkey_pressed_keys.discard(token)
    should_finish = (
        ui._qt_hotkey_primary_key == key
        or (
            ui._qt_hotkey_primary_key is None
            and was_pressed
            and not ui._qt_hotkey_pressed_keys
        )
    )
    if not should_finish or not ui._qt_hotkey_tokens:
        return True

    chord = "+".join(ui._qt_hotkey_tokens)
    logging_setup.get_logger(ui._config_root).info(
        "settings hotkey capture: Qt fallback emitted token=%s chord=%s",
        ui._input_operation_token,
        chord,
    )
    ui._on_hotkey_capture_result((ui._input_operation_token, chord))
    return True


def report_hotkey_capture_ui_stop(ui, reason: str) -> None:
    safe_reason = str(reason).strip()
    if safe_reason not in {
        "capture_field_tapped",
        "escape_pressed",
        "focus_lost",
        "page_hidden",
    }:
        safe_reason = "unknown"
    logging_setup.get_logger(ui._config_root).info(
        "settings hotkey capture: QML requested stop reason=%s",
        safe_reason,
    )


def stop_key_detection(ui) -> bool:
    ui._key_detection_started_at = 0.0
    ui._key_detection_tap_usages.clear()
    return ui._request_input_stop(kind="key_detection")
