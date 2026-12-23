"""Coordinate background tasks, desktop preferences, tray visibility and orderly exit."""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Callable, Optional

from . import (
    application_update,
    bridge_control_windows,
    config,
    dev_session,
    product_identity,
    resources,
    shell_targets,
    single_instance,
    startup_windows,
    windows_diagnostics,
)
from .settings_operations import _driver_action_active_event, _vb_cable_test_active_event


# A cancelled input start can spend up to five seconds waiting for its native
# hook/window to become ready, then another five seconds stopping the Raw
# Input listener and HID tap. Endpoint preflight has its own process-level
# cancellation bound. Derive the shared join ceiling from the longer path and
# leave a small margin for Python cleanup before Qt objects are released.
_INPUT_WORKER_MAX_START_SECONDS = 5.0
_INPUT_WORKER_MAX_STOP_SECONDS = 5.0
_SETTINGS_BACKGROUND_JOIN_SAFETY_MARGIN_SECONDS = 2.0
_SETTINGS_BACKGROUND_JOIN_TIMEOUT_SECONDS = (
    max(
        _INPUT_WORKER_MAX_START_SECONDS + _INPUT_WORKER_MAX_STOP_SECONDS,
        windows_diagnostics.OUTPUT_ENDPOINT_PREFLIGHT_MAX_CANCELLATION_SECONDS,
    )
    + _SETTINGS_BACKGROUND_JOIN_SAFETY_MARGIN_SECONDS
)
_APPLICATION_EXIT_WAIT_SAFETY_MARGIN_SECONDS = 2.0
_APPLICATION_EXIT_WAIT_TIMEOUT_SECONDS = (
    _SETTINGS_BACKGROUND_JOIN_TIMEOUT_SECONDS
    + bridge_control_windows.DEFAULT_EXIT_TIMEOUT_SECONDS
    + _APPLICATION_EXIT_WAIT_SAFETY_MARGIN_SECONDS
)
_APPLICATION_EXIT_SAVE_WAIT_TIMEOUT_SECONDS = (
    windows_diagnostics.OUTPUT_ENDPOINT_PREFLIGHT_PROCESS_TIMEOUT_SECONDS
    + windows_diagnostics.OUTPUT_ENDPOINT_PREFLIGHT_MAX_CANCELLATION_SECONDS
    + _SETTINGS_BACKGROUND_JOIN_SAFETY_MARGIN_SECONDS
)
_APPLICATION_EXIT_POLL_INTERVAL_MS = 100


@dataclass(frozen=True)
class _PageFeedback:
    status: str = ""
    error: str = ""


def initialize_desktop(ui) -> None:
    ui._close_behavior = str(
        ui._config.get(
            "close_behavior", config.CLOSE_BEHAVIOR_HIDE_TO_TRAY
        )
    )
    if not ui.configurationReadOnly and not ui._single:
        startup_windows.rebind_owned_frozen_startup()
    startup_state = (startup_windows.read_startup_state(expected_command=ui._entry_command())
                     if ui._single else startup_windows.read_startup_state())
    ui._launch_at_login = startup_state.enabled
    ui._application_exit_requested = False
    ui._application_exit_confirmed = False
    ui._maintenance_exit_pending = False
    ui._maintenance_exit_request: Optional[
        single_instance.ApplicationExitRequest
    ] = None
    ui._settings_window_hwnd = 0
    ui._application_exit_intent = threading.Event()
    ui._application_exit_deadline = 0.0
    ui._application_exit_poll_scheduled = False
    ui._application_exit_stop_running = False
    ui._application_exit_waiting_for_save = False
    ui._save_then_exit_requested = False
    ui._save_then_exit_deadline = 0.0
    ui._save_then_exit_poll_scheduled = False
    ui._applicationExitStopReady.connect(
        ui._on_application_exit_stop_ready
    )
    ui._bridgeRestartStopReady.connect(
        ui._on_bridge_restart_stop_ready
    )
    ui._window_hide_requested = False


def initialize_feedback(ui) -> None:
    ui._page_feedback = [_PageFeedback() for _ in range(ui._SUPPORT_PAGE_INDEX + 1)]
    ui._tutorial_marker = ui._config_root / "tutorial-seen"
    try:
        ui._tutorial_unread = not ui._tutorial_marker.is_file()
    except OSError:
        ui._tutorial_unread = True


def place_tutorial(owner, tutorial) -> None:
    """Prefer the free side of the current monitor, keeping the settings window fixed."""
    screen = owner.screen()
    if screen is None:
        return
    area = screen.availableGeometry()
    frame = owner.frameGeometry()
    gap = 12
    left = frame.x() - area.x() - 2 * gap
    right = area.right() - frame.right() - 2 * gap
    width = max(tutorial.minimumWidth(), min(tutorial.width(), max(left, right)))
    height = max(tutorial.minimumHeight(), min(tutorial.height(), area.height() - 64))
    if right >= tutorial.width() or right >= left:
        x = frame.right() + 1 + gap
    else:
        x = frame.x() - gap - width
    x = max(area.x() + gap, min(x, area.right() + 1 - width - gap))
    y = max(area.y() + 40, min(owner.y(), area.bottom() + 1 - height - gap))
    tutorial.setScreen(screen)
    tutorial.setGeometry(x, y, width, height)


def mark_tutorial_read(ui) -> None:
    """Keep this per-user acknowledgement across upgrades and settings resets."""
    if not ui._tutorial_unread:
        return
    ui._tutorial_unread = False
    ui.tutorialUnreadChanged.emit()
    if ui.configurationReadOnly:
        return
    try:
        ui._tutorial_marker.parent.mkdir(parents=True, exist_ok=True)
        ui._tutorial_marker.touch(exist_ok=False)
    except OSError:
        # A read-only profile must still be able to open the guide this session.
        pass


def start_background_task(
    ui, target: Callable[[], None], name: str
) -> None:
    runner = ui._background_task_runner
    if runner is not None:
        if ui._background_shutdown_event.is_set():
            raise RuntimeError("设置窗口正在关闭")
        runner(target, name)
        return

    def run_tracked() -> None:
        try:
            if not ui._background_shutdown_event.is_set():
                target()
        finally:
            with ui._background_threads_lock:
                ui._background_threads.discard(threading.current_thread())

    thread = threading.Thread(
        target=run_tracked,
        name=name,
        daemon=True,
    )
    with ui._background_threads_lock:
        if ui._background_shutdown_event.is_set():
            raise RuntimeError("设置窗口正在关闭")
        ui._background_threads.add(thread)
        try:
            thread.start()
        except BaseException:
            ui._background_threads.discard(thread)
            raise


def emit_background_result(ui, signal, payload: object) -> bool:
    with ui._background_threads_lock:
        if ui._background_shutdown_event.is_set():
            return False
        try:
            signal.emit(payload)
        except RuntimeError:
            return False
        return True


def record_input_worker_result(
    ui, token: int, action: str, result: object
) -> None:
    with ui._input_worker_result_lock:
        ui._input_worker_result = (token, action, result)


def take_input_worker_result(ui):
    with ui._input_worker_result_lock:
        result = ui._input_worker_result
        ui._input_worker_result = None
        return result


def clear_input_worker_result(ui, token: int, action: str) -> None:
    with ui._input_worker_result_lock:
        current = ui._input_worker_result
        if current is not None and current[:2] == (token, action):
            ui._input_worker_result = None


def shutdown_background_tasks(ui, settings_background_join_timeout_seconds) -> bool:
    """Stop accepting background results and bounded-wait for workers."""

    with ui._background_threads_lock:
        ui._background_shutdown_event.set()
        ui._local_components.pause_download()
        threads = list(ui._background_threads)
    ui._endpoint_options_refresh_pending = False
    ui._voice_program_status_refresh_pending = False
    ui._voice_program_options_refresh_pending = False
    ui._clear_pending_voice_hotkey_load()
    ui._voice_hotkey_task_token += 1
    ui._voice_hotkey_task_completion = None
    voice_hotkey_cancel = ui._voice_hotkey_task_cancel_event
    if voice_hotkey_cancel is not None:
        voice_hotkey_cancel.set()
    transaction = ui._voice_hotkey_transaction
    if transaction is not None:
        transaction.cancel_event.set()
    ui._endpoint_preflight_token += 1
    ui._endpoint_preflight_completion = None
    cancel_event = ui._application_update_download_cancel_event
    if cancel_event is not None:
        cancel_event.set()

    deadline = time.monotonic() + settings_background_join_timeout_seconds
    current_thread = threading.current_thread()
    for thread in threads:
        if thread is current_thread:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)
    provider_settled = transaction is None or not transaction.is_unsettled()
    if provider_settled:
        ui._voice_hotkey_task_cancel_event = None
        ui._voice_hotkey_task_timed_out = False
        ui._voice_hotkey_task_retain_on_timeout = False
        if transaction is not None:
            transaction.mark_reconciled()
            ui._voice_hotkey_transaction = None
        ui._voice_hotkey_busy = False
        ui._voice_hotkey_save_state = "saved"
    setup_client = ui._chromecast_setup_client
    setup_settled = setup_client is None
    if setup_client is not None and not any(thread.is_alive() for thread in threads):
        try:
            setup_client.stop()
            ui._chromecast_setup_client = None
            setup_settled = True
        except RuntimeError:
            pass
    return provider_settled and setup_settled


def shutdown_for_process_exit(ui) -> bool:
    """Synchronously release input hooks before Qt objects disappear."""

    ui._application_exit_intent.set()
    _driver_action_active_event.clear()
    cancel_event = ui._input_operation_cancel_event
    if cancel_event is not None:
        cancel_event.set()
    background_settled = False
    try:
        background_settled = ui.shutdownBackgroundTasks()
    finally:
        worker_result = ui._take_input_worker_result()
        if worker_result is not None:
            _token, _action, result = worker_result
            ui._hotkey_capture = result.hotkey_capture
            ui._key_detection_bridge_request = result.bridge_request
            ui._key_detection_listener = result.listener
            ui._key_detection_tap = result.tap
        result = ui._stop_input_resources(
            ui._input_operation_kind,
            hotkey_capture=ui._hotkey_capture,
            bridge_request=ui._key_detection_bridge_request,
            listener=ui._key_detection_listener,
            tap=ui._key_detection_tap,
        )
        ui._hotkey_capture = result.hotkey_capture
        ui._key_detection_bridge_request = result.bridge_request
        ui._key_detection_listener = result.listener
        ui._key_detection_tap = result.tap
        ui._input_operation_cancel_event = None
        ui._set_key_detection_active_state(False)
        ui._set_input_operation_state("", "idle")
    return background_settled


def persist_desktop_behavior(
    ui, key: str, value: object, *, page_index: int
) -> bool:
    if ui.configurationReadOnly:
        return False
    next_config = dict(ui._config)
    next_config[key] = value
    try:
        saved = config.save_config_and_load(
            config.config_path(ui._config_root), next_config
        )
    except Exception as exc:  # noqa: BLE001 - surfaced in the UI
        ui._set_status_message("", page_index)
        ui._set_error_message(
            f"常规设置保存失败：{type(exc).__name__}",
            page_index,
        )
        return False
    ui._config = saved
    ui._bump_settings_revision()
    ui._set_error_message("", page_index)
    if page_index == ui._DESKTOP_BEHAVIOR_PAGE_INDEX:
        ui._set_status_message("启动与窗口设置已保存。", page_index)
    return True


def tray_icon_state(ui) -> str:
    if ui._bridge_connected and ui._button_receiver_usable():
        return "connected"
    if ui._bridge_running:
        return "waiting"
    return "off"


def tray_icon_source(ui) -> str:
    from PySide6.QtCore import QUrl

    path = resources.find_app_icon(ui._tray_icon_state())
    return QUrl.fromLocalFile(str(path)).toString() if path else ""


def tray_tooltip(ui) -> str:
    label = ui.activeRemoteLabel or "未选择设备"
    if not ui.activeRemoteKey:
        state = "请选择设备"
    elif not ui.activeRemoteReady:
        state = "接收尚未接入"
    elif not ui._bridge_running:
        state = "服务未启动"
    elif not ui._bridge_connected:
        state = "未连接"
    elif ui._button_receiver_usable():
        state = "已收到按键" if ui._bridge_button_received else "按键接收已就绪"
    else:
        state = "已连接，按键接收异常"
    return f"{product_identity.DISPLAY_NAME}：{label} · {state}"


def set_page_feedback(
    ui, page_index: int, *, status: Optional[str] = None, error: Optional[str] = None
) -> None:
    previous = ui._page_feedback[page_index]
    updated = _PageFeedback(
        previous.status if status is None else status,
        previous.error if error is None else error,
    )
    latest = ui._feedback_page_index
    latest_changed = page_index != latest and bool(status or error)
    if updated == previous and not latest_changed:
        return
    ui._page_feedback[page_index] = updated
    if latest_changed:
        ui._feedback_page_index = page_index
        ui.feedbackPageIndexChanged.emit()
    # The operation-result properties also serve callers outside the footer.
    if latest_changed or (page_index == latest and updated.status != previous.status):
        ui.statusMessageChanged.emit()
    if latest_changed or (page_index == latest and updated.error != previous.error):
        ui.errorMessageChanged.emit()
    if page_index == ui._active_page_index and updated != previous:
        ui.currentPageFeedbackChanged.emit()


def set_status_message(ui, text: str, page_index: Optional[int] = None) -> None:
    page = ui._active_page_index if page_index is None else page_index
    ui._set_page_feedback(page, status=text)


def set_error_message(ui, text: str, page_index: Optional[int] = None) -> None:
    page = ui._active_page_index if page_index is None else page_index
    ui._set_page_feedback(page, error=text)


def set_active_page_index(ui, value: int) -> None:
    value = max(
        ui._DEVICE_PAGE_INDEX,
        min(ui._SUPPORT_PAGE_INDEX, int(value)),
    )
    if value == ui._active_page_index:
        return
    if ui._wetype_hotkey_refresh_cancel is not None:
        ui._wetype_hotkey_refresh_cancel.set()
    ui._active_page_index = value
    ui.activePageIndexChanged.emit()
    ui.currentPageFeedbackChanged.emit()


def set_launch_at_login(ui, enabled: bool) -> None:
    if ui.configurationReadOnly:
        return
    enabled = bool(enabled)
    if enabled == ui._launch_at_login:
        return
    result = (startup_windows.set_startup_enabled(enabled, startup_command=ui._entry_command())
              if ui._single else startup_windows.set_startup_enabled(enabled))
    if result.error:
        ui.desktopBehaviorChanged.emit()
        ui._set_status_message("", ui._DESKTOP_BEHAVIOR_PAGE_INDEX)
        ui._set_error_message(
            f"无法修改随 Windows 启动：{result.error}",
            ui._DESKTOP_BEHAVIOR_PAGE_INDEX,
        )
        return
    ui._launch_at_login = result.enabled
    ui.desktopBehaviorChanged.emit()
    ui._set_error_message("", ui._DESKTOP_BEHAVIOR_PAGE_INDEX)
    ui._set_status_message(
        "已启用随 Windows 启动。"
        if result.enabled
        else "已关闭随 Windows 启动。",
        ui._DESKTOP_BEHAVIOR_PAGE_INDEX,
    )


def set_launch_bridge_on_app_start(ui, enabled: bool) -> None:
    if dev_session.is_isolated():
        ui._set_status_message("隔离测试请手动启动服务，不自动接管遥控器。", ui._DEVICE_PAGE_INDEX)
        ui.desktopBehaviorChanged.emit()
        return
    enabled = bool(enabled)
    if enabled == ui._launch_bridge_on_app_start:
        return
    if not ui._persist_desktop_behavior(
        "launch_bridge_on_app_start", enabled
    ):
        ui.desktopBehaviorChanged.emit()
        return
    ui._launch_bridge_on_app_start = enabled
    ui.desktopBehaviorChanged.emit()


def set_close_behavior_index(ui, index: int) -> None:
    value = (
        config.CLOSE_BEHAVIOR_QUIT
        if int(index) == 1
        else config.CLOSE_BEHAVIOR_HIDE_TO_TRAY
    )
    if value == ui._close_behavior:
        return
    if not ui._persist_desktop_behavior("close_behavior", value):
        ui.desktopBehaviorChanged.emit()
        return
    ui._close_behavior = value
    ui.desktopBehaviorChanged.emit()


def can_auto_save_mapping_before_exit(ui) -> bool:
    return bool(
        ui._mapping_dirty
        and not ui._mapping_auto_save_retry_available
        and not ui._has_unsaved_non_mapping_settings()
    )


def save_settings_and_exit(ui) -> None:
    if (
        ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._save_then_exit_requested
    ):
        return
    ui._save_then_exit_requested = True
    ui._save_then_exit_deadline = (
        time.monotonic() + _APPLICATION_EXIT_SAVE_WAIT_TIMEOUT_SECONDS
    )
    if ui._mapping_auto_save_scheduled:
        ui._mapping_auto_save_timer.stop()
        ui._mapping_auto_save_scheduled = False
    ui._continue_save_then_exit()


def _schedule_save_then_exit_poll(ui) -> None:
    from PySide6.QtCore import QTimer

    if (
        not ui._save_then_exit_requested
        or ui._save_then_exit_poll_scheduled
    ):
        return
    ui._save_then_exit_poll_scheduled = True
    QTimer.singleShot(
        _APPLICATION_EXIT_POLL_INTERVAL_MS,
        ui._continue_save_then_exit,
    )


def finish_save_then_exit(ui, saved: bool) -> None:
    if not ui._save_then_exit_requested:
        return
    ui._save_then_exit_requested = False
    ui._save_then_exit_poll_scheduled = False
    ui._save_then_exit_deadline = 0.0
    if not saved:
        if ui._mapping_dirty:
            ui._set_mapping_auto_save_retry_available(True)
        _reject_pending_maintenance_exit(ui)
    ui.saveSettingsAndExitFinished.emit(bool(saved))
    if saved:
        ui.requestApplicationExit()


def continue_save_then_exit(ui) -> None:
    ui._save_then_exit_poll_scheduled = False
    if not ui._save_then_exit_requested:
        return
    if (
        ui._mapping_auto_save_running
        or ui._mapping_auto_save_temporarily_blocked()
    ):
        if time.monotonic() >= ui._save_then_exit_deadline:
            ui._set_status_message("", ui._BUTTONS_PAGE_INDEX)
            ui._set_error_message(
                "保存并退出超时：后台设置仍在处理，请稍后重试。",
                ui._BUTTONS_PAGE_INDEX,
            )
            ui._finish_save_then_exit(False)
            return
        _schedule_save_then_exit_poll(ui)
        return

    save = (
        ui._save
        if ui._has_unsaved_non_mapping_settings()
        or not ui._mapping_dirty
        else ui._save_mapping
    )
    accepted = save(completion=ui._finish_save_then_exit)
    if (
        not accepted
        and ui._save_then_exit_requested
        and not ui._settings_save_busy
    ):
        ui._finish_save_then_exit(False)


def request_application_exit(ui) -> None:
    if (
        ui._application_exit_requested
        or ui._application_exit_confirmed
    ):
        return
    ui._maintenance_exit_pending = False
    ui._application_exit_requested = True
    ui._application_exit_deadline = 0.0
    ui._window_hide_requested = False
    if ui._settings_save_busy:
        ui._application_exit_waiting_for_save = True
        ui._application_exit_deadline = (
            time.monotonic()
            + _APPLICATION_EXIT_SAVE_WAIT_TIMEOUT_SECONDS
        )
        ui._schedule_application_exit_poll()
        return
    ui._begin_application_exit()


def begin_application_exit(ui) -> None:
    ui._application_exit_waiting_for_save = False
    ui._application_exit_deadline = (
        time.monotonic() + _APPLICATION_EXIT_WAIT_TIMEOUT_SECONDS
    )
    ui._application_exit_intent.set()
    if ui._get_input_capture_in_use():
        ui._request_input_stop()
    if ui._application_exit_poll_scheduled:
        return
    ui._continue_application_exit()


def schedule_application_exit_poll(ui) -> None:
    from PySide6.QtCore import QTimer

    if (
        not ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_poll_scheduled
        or ui._application_exit_stop_running
    ):
        return
    ui._application_exit_poll_scheduled = True
    QTimer.singleShot(
        _APPLICATION_EXIT_POLL_INTERVAL_MS,
        ui._continue_application_exit,
    )


def continue_application_exit(ui) -> None:
    ui._application_exit_poll_scheduled = False
    if (
        not ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_stop_running
    ):
        return
    if ui._application_exit_waiting_for_save:
        if time.monotonic() >= ui._application_exit_deadline:
            ui._fail_application_exit(
                "完全退出超时：设置仍在保存，请稍后重试。"
            )
            return
        ui._schedule_application_exit_poll()
        return
    if time.monotonic() >= ui._application_exit_deadline:
        ui._fail_application_exit(
            "完全退出超时：后台操作尚未结束，请稍后重试。"
        )
        return

    if ui._get_input_capture_in_use():
        ui._request_input_stop()
        ui._schedule_application_exit_poll()
        return
    if ui._remote_selection_busy:
        ui._schedule_application_exit_poll()
        return
    if ui._chromecast_setup_client is not None:
        ui._fail_application_exit("谷歌启用进程尚未退出，请重新使用当前设备完成清理后再退出。")
        return
    if (
        ui._voice_hotkey_busy
        or ui._settings_save_busy
        or ui._endpoint_preflight_busy
        or ui._hid_helper_repair_busy
        or ui._bridge_recovery_running
        or _vb_cable_test_active_event.is_set()
        or _driver_action_active_event.is_set()
    ):
        ui._schedule_application_exit_poll()
        return

    if ui._pending_bridge_launch is not None:
        ui.pollBridgeLaunch()
        if ui._pending_bridge_launch is not None:
            ui._schedule_application_exit_poll()
            return
    if (
        ui._bridge_launch_phase in {"saving", "starting"}
        and ui._pending_bridge_launch is None
    ):
        ui._set_bridge_launch_phase("idle")

    bridge_running = ui._refresh_bridge_status()
    if bridge_running is False:
        ui._on_application_exit_stop_ready((True, ""))
        return

    ui._application_exit_stop_running = True

    def stop_and_exit() -> None:
        try:
            result = bridge_control_windows.request_bridge_exit(reason="application_exit")
        except Exception as exc:  # noqa: BLE001 - must remain retryable
            payload = (False, f"完全退出失败：{type(exc).__name__}")
        else:
            payload = (
                bool(result.stopped),
                result.error or "遥控器服务未能正常停止。",
            )
        ui._emit_background_result(
            ui._applicationExitStopReady,
            payload,
        )

    try:
        ui._start_background_task(
            stop_and_exit, "remote-mic-application-exit"
        )
    except RuntimeError as exc:
        ui._application_exit_stop_running = False
        ui._fail_application_exit(str(exc))


def on_application_exit_stop_ready(ui, payload: object) -> None:
    ui._application_exit_stop_running = False
    if not ui._application_exit_requested:
        return
    stopped, message = payload
    if stopped:
        if ui._uninstall_after_stop:
            try:
                ui._single.authorize_removal()
            except OSError:
                ui._fail_application_exit("卸载确认已过期，请重试。")
                return
            ui._uninstall_after_stop = False
        if ui._restart_after_stop:
            try:
                ui._single.restart()
            except OSError:
                ui._fail_application_exit("无法启动更新程序，已保留当前版本。")
                return
            ui._restart_after_stop = False
        ui._application_exit_requested = False
        ui._application_exit_waiting_for_save = False
        ui._application_exit_confirmed = True
        ui._maintenance_exit_request = None
        ui._application_exit_intent.set()
        ui.applicationExitReady.emit()
        return
    ui._fail_application_exit(str(message))


def fail_application_exit(ui, message: str) -> None:
    if ui._uninstall_after_stop:
        ui._uninstall_after_stop = False
        ui._cancel_removal()
    if ui._restart_after_stop:
        ui._restart_after_stop = False
        try:
            ui._single.cancel_approval()
        except OSError:
            pass  # The host never treats a failed 'now' as 'next'.
    _reject_pending_maintenance_exit(ui)
    ui._application_exit_requested = False
    ui._application_exit_stop_running = False
    ui._application_exit_poll_scheduled = False
    ui._application_exit_waiting_for_save = False
    ui._application_exit_deadline = 0.0
    ui._application_exit_intent.clear()
    ui.applicationExitFailed.emit(message)


def _reject_pending_maintenance_exit(ui) -> None:
    request = ui._maintenance_exit_request
    ui._maintenance_exit_request = None
    ui._maintenance_exit_pending = False
    if request is None:
        return
    if request.window_token is not None:
        single_instance.publish_settings_window_exit_rejection(
            ui._settings_window_hwnd,
            request.window_token,
        )
    if request.request_id is None:
        return
    try:
        single_instance.write_application_exit_rejection(
            ui._config_root,
            request.request_id,
            session_id=request.session_id,
            session_scoped=request.session_scoped,
        )
    except OSError:
        # The waiting copy retains a bounded fallback timeout when a
        # response file cannot be written.
        pass


def cancel_pending_maintenance_exit(ui) -> None:
    if ui._application_exit_requested or ui._application_exit_confirmed:
        return
    _reject_pending_maintenance_exit(ui)


def poll_window_restore_request(ui) -> None:
    if (
        ui._maintenance_exit_pending
        or ui._maintenance_exit_request is not None
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        return
    if single_instance.consume_settings_window_restore_request(
        ui._settings_window_hwnd
    ):
        ui.windowRestoreRequested.emit()


def open_usage_guide(ui) -> bool:
    target = f"https://github.com/{application_update.REPOSITORY_SLUG}"
    result = shell_targets.open_external_target(target)
    ui._report_external_target(result, ui._DEVICE_PAGE_INDEX)
    return result.outcome is shell_targets.ExternalTargetOutcome.OPENED


def report_external_target(ui, result, page_index: int) -> None:
    if result.outcome is shell_targets.ExternalTargetOutcome.OPENED:
        ui._set_error_message("", page_index)
        ui._set_status_message(f"已打开：{result.target}", page_index)
    else:
        ui._set_status_message("", page_index)
        ui._set_error_message(
            f"无法打开 {result.target}（{result.error}）",
            page_index,
        )


def open_apps_settings(ui) -> None:
    ui._report_external_target(
        shell_targets.open_external_target(shell_targets.APPS_SETTINGS_URI),
        ui._DEVICE_PAGE_INDEX,
    )
