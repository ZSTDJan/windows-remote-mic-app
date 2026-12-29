"""Own provider shortcut readback, write, timeout and rollback transactions."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Callable, Optional

from . import (
    bridge_runtime_status,
    config,
    hotkey,
    key_mapping,
    logging_setup,
    product_identity,
    remote_selection,
    voice_hotkey_sync_windows,
    voice_program_manager,
)
from .settings_operations import _AnyEvent


_VOICE_HOTKEY_TASK_TIMEOUT_MS = 2500


@dataclass
class _VoiceHotkeyTransaction:
    """Own one side-effecting provider transaction across all of its steps."""

    owner_key: str
    provider_id: str
    trigger: str
    settings_revision: int
    cancel_event: threading.Event
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _worker_token: int = 0
    _worker_active: bool = False
    _terminal_payload: object = None
    _reconciled: bool = False

    def begin_worker(self, token: int) -> None:
        with self._lock:
            self._worker_token = token
            self._worker_active = True
            self._terminal_payload = None

    def record_terminal(self, token: int, payload: object) -> None:
        with self._lock:
            if token != self._worker_token:
                return
            self._worker_active = False
            self._terminal_payload = payload

    def consume_terminal(self, token: int) -> bool:
        with self._lock:
            if token != self._worker_token or self._terminal_payload is None:
                return False
            self._terminal_payload = None
            return True

    def mark_reconciled(self) -> None:
        with self._lock:
            self._reconciled = True
            self._terminal_payload = None

    def is_unsettled(self) -> bool:
        with self._lock:
            return self._worker_active or (
                self._terminal_payload is not None and not self._reconciled
            )

    def matches(self, config_value: dict, provider_id: str, trigger: str,
                settings_revision: int) -> bool:
        return (
            provider_id == self.provider_id
            and trigger == self.trigger
            and settings_revision == self.settings_revision
            and remote_selection.active_key(config_value) == self.owner_key
        )


def initialize(ui) -> None:
    from PySide6.QtCore import QTimer

    ui._voice_hotkey_busy = False
    ui._voice_hotkey_load_pending = None
    ui._voice_hotkey_load_timer = QTimer(ui)
    ui._voice_hotkey_load_timer.setSingleShot(True)
    ui._voice_hotkey_load_timer.timeout.connect(
        ui._retry_pending_voice_hotkey_load
    )
    ui._voice_hotkey_save_state = "saved"
    ui._voice_hotkey_task_token = 0
    ui._voice_hotkey_task_completion = None
    ui._voice_hotkey_task_cancel_event = None
    ui._voice_hotkey_task_timed_out = False
    ui._voice_hotkey_task_retain_on_timeout = False
    ui._voice_hotkey_transaction = None
    ui._voice_hotkey_task_timeout_timer = QTimer(ui)
    ui._voice_hotkey_task_timeout_timer.setSingleShot(True)
    ui._voice_hotkey_task_timeout_timer.timeout.connect(
        ui._on_voice_hotkey_task_timeout
    )
    ui._voiceHotkeyTaskReady.connect(
        ui._on_voice_hotkey_task_ready
    )


def set_voice_hotkey_busy(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._voice_hotkey_busy:
        return
    ui._voice_hotkey_busy = value
    ui.voiceHotkeyBusyChanged.emit()


def set_voice_hotkey_save_state(ui, value: str) -> None:
    value = str(value)
    if value == ui._voice_hotkey_save_state:
        return
    ui._voice_hotkey_save_state = value
    ui.voiceHotkeySaveStateChanged.emit()


def submit_voice_hotkey_step(
    ui,
    callback: Callable[[], object],
    completion: Callable[[bool, object], None],
    *,
    timeout_ms: int = _VOICE_HOTKEY_TASK_TIMEOUT_MS,
    cancel_event: Optional[threading.Event] = None,
    retain_on_timeout: bool = False,
    transaction: Optional[_VoiceHotkeyTransaction] = None,
) -> None:
    """Run one serialized provider step and return through a Qt signal."""

    ui._voice_hotkey_task_token += 1
    token = ui._voice_hotkey_task_token
    ui._voice_hotkey_task_completion = completion
    ui._voice_hotkey_task_cancel_event = cancel_event
    ui._voice_hotkey_task_timed_out = False
    ui._voice_hotkey_task_retain_on_timeout = retain_on_timeout
    if transaction is not None:
        transaction.begin_worker(token)
    ui._voice_hotkey_task_timeout_timer.start(
        timeout_ms
    )

    def run() -> None:
        try:
            payload = (True, callback())
        except BaseException as exc:  # noqa: BLE001 - marshal to GUI thread
            payload = (False, exc)
        if transaction is not None:
            transaction.record_terminal(token, payload)
        ui._emit_background_result(
            ui._voiceHotkeyTaskReady,
            (token, payload),
        )

    try:
        ui._start_background_task(run, "voice-hotkey-provider")
    except BaseException as exc:  # noqa: BLE001 - report start failure
        ui._voice_hotkey_task_timeout_timer.stop()
        ui._voice_hotkey_task_completion = None
        ui._voice_hotkey_task_cancel_event = None
        ui._voice_hotkey_task_retain_on_timeout = False
        if transaction is not None:
            transaction.record_terminal(token, (False, exc))
        completion(False, exc)


def on_voice_hotkey_task_ready(ui, result: object) -> None:
    if ui._background_shutdown_event.is_set():
        return
    token, payload = result
    if token != ui._voice_hotkey_task_token:
        return
    transaction = ui._voice_hotkey_transaction
    if transaction is not None:
        if not transaction.consume_terminal(token):
            return
        if not transaction.matches(
            ui._config,
            str(ui._voice_program_settings.get("provider", "")),
            ui._voice_hotkey_trigger(),
            ui._settings_revision,
        ):
            ui._set_voice_hotkey_save_state("retry")
            ui._set_status_message("", ui._VOICE_PAGE_INDEX)
            ui._set_error_message(
                "语音快捷键所属配置已变化，未应用后台结果；请重新读取后再试。",
                ui._VOICE_PAGE_INDEX,
            )
            ui._finish_voice_hotkey_operation()
            return
    ui._voice_hotkey_task_timeout_timer.stop()
    completion = ui._voice_hotkey_task_completion
    ui._voice_hotkey_task_completion = None
    ui._voice_hotkey_task_cancel_event = None
    ui._voice_hotkey_task_timed_out = False
    ui._voice_hotkey_task_retain_on_timeout = False
    if completion is None:
        return
    ok, value = payload
    completion(bool(ok), value)


def on_voice_hotkey_task_timeout(ui) -> None:
    completion = ui._voice_hotkey_task_completion
    if completion is None:
        return
    if ui._wetype_hotkey_refresh_cancel is not None:
        ui._wetype_hotkey_refresh_cancel.set()
    cancel_event = ui._voice_hotkey_task_cancel_event
    if cancel_event is not None:
        cancel_event.set()
    if not ui._voice_hotkey_task_retain_on_timeout:
        ui._voice_hotkey_task_token += 1
        ui._voice_hotkey_task_completion = None
        ui._voice_hotkey_task_cancel_event = None
        ui._voice_hotkey_task_timed_out = False
        ui._voice_hotkey_task_retain_on_timeout = False
        completion(False, TimeoutError("语音快捷键操作超时"))
        return
    ui._voice_hotkey_task_timed_out = True
    ui._set_status_message(
        "语音快捷键操作耗时较长，正在等待安全结束…",
        ui._VOICE_PAGE_INDEX,
    )


def finish_voice_hotkey_operation(ui) -> None:
    if ui._wetype_hotkey_refresh_cancel is not None:
        ui._wetype_hotkey_refresh_cancel.set()
        ui._wetype_hotkey_refresh_cancel = None
    ui._voice_hotkey_task_timeout_timer.stop()
    ui._voice_hotkey_task_completion = None
    ui._voice_hotkey_task_cancel_event = None
    ui._voice_hotkey_task_timed_out = False
    ui._voice_hotkey_task_retain_on_timeout = False
    transaction = ui._voice_hotkey_transaction
    if transaction is not None:
        transaction.mark_reconciled()
        ui._voice_hotkey_transaction = None
    ui._set_voice_hotkey_busy(False)
    ui._schedule_application_exit_poll()


def _update_and_persist_voice_hotkey(ui, value: str) -> bool:
    mode = key_mapping.VoiceTriggerMode.HOLD
    previous = ui._voice_hotkeys[mode]
    if ui._voice_hotkey_busy or ui._voice_settings_write_start_blocked():
        ui._set_voice_hotkey_save_state("retry")
        return False
    try:
        value = hotkey.HotkeySpec.from_user_text(value).serialize()
    except hotkey.HotkeyParseError as exc:
        ui._set_voice_hotkey_save_state("retry")
        ui._set_error_message(str(exc), ui._VOICE_PAGE_INDEX)
        ui.hotkeyCaptureError.emit(str(exc))
        return False
    provider_id = str(ui._voice_program_settings.get("provider", ""))
    ui._set_voice_hotkey_busy(True)
    ui._set_voice_hotkey_save_state("processing")
    ui._set_status_message("正在同步语音快捷键…", ui._VOICE_PAGE_INDEX)
    ui._set_error_message("", ui._VOICE_PAGE_INDEX)
    trigger = ui._voice_hotkey_trigger(provider_id)
    cancel_event = (
        threading.Event()
        if provider_id == voice_program_manager.VOICE_PROGRAM_SOGOU
        and trigger != "toggle"
        else None
    )
    transaction = None
    if cancel_event is not None:
        transaction = _VoiceHotkeyTransaction(
            owner_key=remote_selection.active_key(ui._config),
            provider_id=provider_id,
            trigger=trigger,
            settings_revision=ui._settings_revision,
            cancel_event=cancel_event,
        )
        ui._voice_hotkey_transaction = transaction
    sync_kwargs = (
        {"cancel_event": cancel_event}
        if cancel_event is not None
        else ({"trigger": "toggle"} if trigger == "toggle" else {})
    )
    ui._submit_voice_hotkey_step(
        lambda: voice_hotkey_sync_windows.sync_provider_hotkey(
            provider_id,
            value,
            **sync_kwargs,
        ),
        lambda ok, payload: _on_voice_hotkey_sync_ready(ui,
            provider_id,
            value,
            previous,
            ok,
            payload,
        ),
        cancel_event=cancel_event,
        retain_on_timeout=transaction is not None,
        transaction=transaction,
    )
    return True


def _on_voice_hotkey_sync_ready(
    ui,
    provider_id: str,
    value: str,
    previous: str,
    ok: bool,
    payload: object,
) -> None:
    mode = key_mapping.VoiceTriggerMode.HOLD
    if not ok:
        ui._set_voice_hotkey_save_state("retry")
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            f"同步语音快捷键失败：{payload}",
            ui._VOICE_PAGE_INDEX,
        )
        ui._finish_voice_hotkey_operation()
        return

    result = payload
    if not result.ok:
        ui._set_voice_hotkey_save_state("retry")
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        if result.hotkey and result.hotkey != previous:
            ui._set_voice_hotkey_text(mode, result.hotkey)
            if ui._persist_voice_settings(
                hotkey_source=config.VOICE_HOTKEY_SOURCE_MANUAL
            ):
                ui._set_status_message("", ui._VOICE_PAGE_INDEX)
                ui._set_error_message(
                    result.message
                    + f" {product_identity.DISPLAY_NAME}已按语音程序当前值更新。",
                    ui._VOICE_PAGE_INDEX,
                )
            else:
                adoption_error = ui._page_feedback[ui._VOICE_PAGE_INDEX].error
                ui._set_voice_hotkey_text(mode, previous)
                ui._set_status_message("", ui._VOICE_PAGE_INDEX)
                ui._set_error_message(
                    result.message
                    + f"；{adoption_error}"
                    + f" 语音程序当前值未能保存到{product_identity.DISPLAY_NAME}，"
                    "两边仍不一致。",
                    ui._VOICE_PAGE_INDEX,
                )
        else:
            ui._set_error_message(result.message, ui._VOICE_PAGE_INDEX)
        ui._finish_voice_hotkey_operation()
        return

    ui._set_voice_hotkey_text(mode, result.hotkey or value)
    if ui._persist_voice_settings(
        hotkey_source=config.VOICE_HOTKEY_SOURCE_MANUAL
    ):
        ui._set_voice_hotkey_save_state("saved")
        ui._set_status_message(
            result.message
            + ui._mapping_save_status_suffix(),
            ui._VOICE_PAGE_INDEX,
        )
        ui._finish_voice_hotkey_operation()
        return

    local_error = ui._page_feedback[ui._VOICE_PAGE_INDEX].error
    ui._set_voice_hotkey_save_state("retry")
    ui._set_voice_hotkey_text(mode, previous)
    if result.code == "local_only" or ui._voice_hotkey_trigger(provider_id) == "toggle" or provider_id in {
        voice_program_manager.VOICE_PROGRAM_NONE,
        voice_program_manager.VOICE_PROGRAM_CUSTOM,
        voice_program_manager.VOICE_PROGRAM_WETYPE,
    }:
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(local_error, ui._VOICE_PAGE_INDEX)
        ui._finish_voice_hotkey_operation()
        return

    cancel_event = threading.Event()
    transaction = ui._voice_hotkey_transaction
    write_receipt = getattr(result, "write_receipt", None)
    if transaction is None or write_receipt is None:
        rollback = voice_hotkey_sync_windows.VoiceHotkeySyncResult(
            provider_id,
            False,
            "rollback_receipt_missing",
            message=(
                "未取得本次写入的内容凭据，为避免覆盖第三方的新修改，"
                "未直接恢复原值。"
            ),
        )
        _on_voice_hotkey_rollback_ready(ui,
            provider_id,
            previous,
            local_error,
            True,
            rollback,
        )
        return
    ui._submit_voice_hotkey_step(
        lambda: voice_hotkey_sync_windows.restore_provider_write(
            provider_id,
            write_receipt,
            cancel_event=cancel_event,
        ),
        lambda rollback_ok, rollback_payload: (
            _on_voice_hotkey_rollback_ready(ui,
                provider_id,
                previous,
                local_error,
                rollback_ok,
                rollback_payload,
            )
        ),
        cancel_event=cancel_event,
        retain_on_timeout=True,
        transaction=transaction,
    )


def _on_voice_hotkey_rollback_ready(
    ui,
    provider_id: str,
    previous: str,
    local_error: str,
    ok: bool,
    payload: object,
) -> None:
    if ok:
        rollback = payload
    else:
        rollback = voice_hotkey_sync_windows.VoiceHotkeySyncResult(
            provider_id,
            False,
            "rollback_failed",
            message=f"恢复第三方快捷键失败：{payload}",
        )
    if rollback.ok:
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            local_error + "；语音程序快捷键已恢复原值。",
            ui._VOICE_PAGE_INDEX,
        )
        ui._finish_voice_hotkey_operation()
        return
    if rollback.hotkey:
        _finish_failed_voice_hotkey_rollback(ui,
            previous,
            local_error,
            rollback,
            rollback.hotkey,
        )
        return
    ui._submit_voice_hotkey_step(
        lambda: voice_hotkey_sync_windows.read_provider_hotkey(provider_id),
        lambda read_ok, read_payload: _on_voice_hotkey_readback_ready(ui,
            previous,
            local_error,
            rollback,
            read_ok,
            read_payload,
        ),
        retain_on_timeout=True,
        transaction=ui._voice_hotkey_transaction,
    )


def _on_voice_hotkey_readback_ready(
    ui,
    previous: str,
    local_error: str,
    rollback: object,
    ok: bool,
    payload: object,
) -> None:
    observed = payload.hotkey if ok and payload.ok else ""
    _finish_failed_voice_hotkey_rollback(ui,
        previous,
        local_error,
        rollback,
        observed,
    )


def _finish_failed_voice_hotkey_rollback(
    ui,
    previous: str,
    local_error: str,
    rollback: object,
    observed: str,
) -> None:
    mode = key_mapping.VoiceTriggerMode.HOLD
    if observed:
        ui._set_voice_hotkey_text(mode, observed)
        if ui._persist_voice_settings():
            ui._set_status_message("", ui._VOICE_PAGE_INDEX)
            ui._set_error_message(
                local_error
                + f"；语音程序未能恢复原值，{product_identity.DISPLAY_NAME}"
                "已按其当前值更新。",
                ui._VOICE_PAGE_INDEX,
            )
            ui._finish_voice_hotkey_operation()
            return
        reconciliation_error = ui._page_feedback[ui._VOICE_PAGE_INDEX].error
        ui._set_voice_hotkey_text(mode, previous)
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            local_error
            + f"；第三方程序快捷键未能恢复：{rollback.message}"
            + f"；{reconciliation_error}"
            + f" 语音程序当前值未能保存到{product_identity.DISPLAY_NAME}，"
            "两边仍不一致。",
            ui._VOICE_PAGE_INDEX,
        )
        ui._finish_voice_hotkey_operation()
        return
    ui._set_status_message("", ui._VOICE_PAGE_INDEX)
    ui._set_error_message(
        local_error
        + f"；第三方程序快捷键也未能恢复：{rollback.message}"
        + "；无法确认语音程序当前值，两边可能不一致。",
        ui._VOICE_PAGE_INDEX,
    )
    ui._finish_voice_hotkey_operation()


def voice_hotkey_trigger(ui, provider_id=None):
    provider = provider_id or ui._voice_program_settings.get("provider")
    return config.voice_hotkey_trigger_for_settings(ui._config, provider)


def display_voice_hotkey(ui, provider_id=None):
    provider = provider_id or ui._voice_program_settings.get("provider")
    return config.voice_hotkey_for_provider(ui._config, provider,
                                            trigger=ui._voice_hotkey_trigger(provider))


def get_hotkey_text(ui) -> str:
    mode = ui._TRIGGER_MODE_ORDER[ui._trigger_mode_index]
    return ui._voice_hotkeys[mode]


def set_hotkey_text(ui, value: str) -> None:
    mode = ui._TRIGGER_MODE_ORDER[ui._trigger_mode_index]
    if ui._set_voice_hotkey_text(mode, value):
        ui._mark_settings_dirty(ui._VOICE_PAGE_INDEX)


def set_voice_hotkey_text(
    ui, mode: key_mapping.VoiceTriggerMode, value: str
) -> bool:
    if value == ui._voice_hotkeys[mode]:
        return False
    ui._voice_hotkeys[mode] = value
    ui.holdVoiceHotkeyTextChanged.emit()
    ui.hotkeyTextChanged.emit()
    return True


def get_hold_voice_hotkey_text(ui) -> str:
    return ui._voice_hotkeys[key_mapping.VoiceTriggerMode.HOLD]


def set_hold_voice_hotkey_text(ui, value: str) -> None:
    logging_setup.get_logger(ui._config_root).info(
        "settings hotkey capture: QML submitted provider=%s chord=%s",
        ui._voice_program_settings.get("provider", ""),
        value,
    )
    _update_and_persist_voice_hotkey(ui, value)


def _voice_hotkey_refresh_blocked(ui, *, refresh_runtime: bool) -> bool:
    blocked_states = {
        bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
        bridge_runtime_status.VOICE_RUNTIME_FINISHING,
    }
    if ui._selected_voice_program_is(voice_program_manager.VOICE_PROGRAM_WETYPE):
        blocked_states.update({
            bridge_runtime_status.VOICE_RUNTIME_MIC_CONFIRMED,
            bridge_runtime_status.VOICE_RUNTIME_RECEIVING_AUDIO,
        })
    if (
        ui._settings_save_busy
        or ui._remote_selection_busy
        or ui._voice_settings_write_start_blocked()
        or ui._get_input_capture_in_use()
        or ui._voice_runtime_state
        in blocked_states
    ):
        return True
    if refresh_runtime:
        bridge_running = ui._refresh_bridge_status()
        if bridge_running is None or (
            bridge_running and ui._bridge_connection_state == "unknown"
        ):
            return True
    return bool(
        ui._settings_save_busy
        or ui._remote_selection_busy
        or ui._voice_settings_write_start_blocked()
        or ui._get_input_capture_in_use()
        or ui._voice_runtime_state
        in blocked_states
    )


def _voice_hotkey_load_target(ui) -> tuple:
    return (
        ui.activeRemoteKey,
        str(ui._voice_program_settings.get("provider", "")),
        ui._voice_hotkey_trigger(),
    )


def clear_pending_voice_hotkey_load(ui) -> None:
    ui._voice_hotkey_load_pending = None
    ui._voice_hotkey_load_timer.stop()


def retry_pending_voice_hotkey_load(ui) -> None:
    if ui._voice_hotkey_load_pending != _voice_hotkey_load_target(ui):
        ui._clear_pending_voice_hotkey_load()
        return
    ui.loadVoiceHotkeyFromProvider()


def refresh_voice_hotkey_from_provider(ui, *, explicit: bool) -> None:
    if ui.configurationReadOnly or ui.localVoiceSelected:
        ui._clear_pending_voice_hotkey_load()
        return
    if (ui._background_shutdown_event.is_set()
            or ui._application_exit_requested
            or ui._application_exit_confirmed
            or ui._application_exit_intent.is_set()):
        ui._clear_pending_voice_hotkey_load()
        return
    provider_id = str(ui._voice_program_settings.get("provider", ""))
    if provider_id in {
        voice_program_manager.VOICE_PROGRAM_NONE,
        voice_program_manager.VOICE_PROGRAM_CUSTOM,
    }:
        ui._clear_pending_voice_hotkey_load()
        return
    if not explicit and provider_id == voice_program_manager.VOICE_PROGRAM_WETYPE:
        ui._clear_pending_voice_hotkey_load()
        return
    if (
        not explicit
        and config.voice_hotkey_source_for_provider(
            ui._config,
            provider_id,
            trigger=ui._voice_hotkey_trigger(provider_id),
        )
        == config.VOICE_HOTKEY_SOURCE_MANUAL
    ):
        ui._clear_pending_voice_hotkey_load()
        return
    if ui._voice_hotkey_busy or _voice_hotkey_refresh_blocked(ui, refresh_runtime=True):
        if not explicit:
            ui._voice_hotkey_load_pending = _voice_hotkey_load_target(ui)
            ui._voice_hotkey_load_timer.start(150)
        return
    ui._clear_pending_voice_hotkey_load()
    refresh_target = _voice_hotkey_load_target(ui)
    ui._set_voice_hotkey_busy(True)
    if provider_id == voice_program_manager.VOICE_PROGRAM_WETYPE:
        ui._wetype_hotkey_refresh_cancel = threading.Event()
        cancel_event = _AnyEvent(
            ui._wetype_hotkey_refresh_cancel,
            ui._background_shutdown_event,
            ui._application_exit_intent,
        )
        ui._set_error_message("", ui._VOICE_PAGE_INDEX)
        ui._set_status_message(
            "正在打开微信设置并读取" + ("启动语音输入" if ui._voice_hotkey_trigger() == "toggle"
                                        else "按住说话") + "快捷键…", ui._VOICE_PAGE_INDEX
        )
        trigger = ui._voice_hotkey_trigger()
        ui._submit_voice_hotkey_step(
            lambda: voice_hotkey_sync_windows.read_provider_hotkey(
                provider_id, allow_settings_window=True, cancel_event=cancel_event,
                trigger=trigger,
            ),
            lambda ok, payload: ui._on_voice_hotkey_refresh_ready(
                explicit, ok, payload, refresh_target=refresh_target
            ),
            timeout_ms=6500,
        )
        return
    ui._set_status_message("正在读取语音程序快捷键…", ui._VOICE_PAGE_INDEX)
    ui._submit_voice_hotkey_step(
        lambda: voice_hotkey_sync_windows.read_provider_hotkey(
            provider_id,
            **({"trigger": "toggle"} if ui._voice_hotkey_trigger(provider_id) == "toggle" else {}),
        ),
        lambda ok, payload: ui._on_voice_hotkey_refresh_ready(
            explicit,
            ok,
            payload,
            refresh_target=refresh_target,
        ),
    )


def on_voice_hotkey_refresh_ready(
    ui,
    explicit: bool,
    ok: bool,
    payload: object,
    *,
    refresh_target: tuple | None = None,
) -> None:
    if refresh_target is not None and refresh_target != _voice_hotkey_load_target(ui):
        ui._set_status_message("语音设置已改变；本次刷新结果未保存。", ui._VOICE_PAGE_INDEX)
        ui._finish_voice_hotkey_operation()
        return
    if (
        ui._wetype_hotkey_refresh_cancel is not None
        and ui._wetype_hotkey_refresh_cancel.is_set()
    ):
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            "微信快捷键刷新已取消或超时；已保留当前快捷键。", ui._VOICE_PAGE_INDEX
        )
        ui._finish_voice_hotkey_operation()
        return
    if _voice_hotkey_refresh_blocked(ui, refresh_runtime=True):
        ui._set_status_message(
            "当前正在录入、保存、说话或收尾，本次未刷新语音按键。",
            ui._VOICE_PAGE_INDEX,
        )
        ui._finish_voice_hotkey_operation()
        if not explicit:
            ui.loadVoiceHotkeyFromProvider()
        return
    ui._clear_pending_voice_hotkey_load()
    if ok and payload.provider_id != ui._voice_program_settings.get("provider"):
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            "语音程序已改变；本次刷新结果未保存。", ui._VOICE_PAGE_INDEX
        )
        ui._finish_voice_hotkey_operation()
        return
    if (ui._selected_voice_program_is(voice_program_manager.VOICE_PROGRAM_CHATTERFLY)
            and (not ok or not payload.ok)):
        # The keyboard reference is optional. Keep the previous value and its source.
        ui._set_voice_hotkey_save_state("saved")
        ui._set_status_message(
            "未读到 Chatterfly 的键盘快捷键，不影响遥控器录音。" if explicit else "",
            ui._VOICE_PAGE_INDEX,
        )
        ui._finish_voice_hotkey_operation()
        return
    if not ok:
        current_validation = voice_hotkey_sync_windows.validate_provider_hotkey(
            ui._voice_program_settings.get("provider"),
            ui._get_hold_voice_hotkey_text(),
        )
        ui._set_voice_hotkey_save_state(
            "saved" if current_validation.ok else "retry"
        )
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            f"读取语音程序快捷键失败：{payload}；已保留当前快捷键。",
            ui._VOICE_PAGE_INDEX,
        )
        ui._finish_voice_hotkey_operation()
        return
    result = payload
    if not result.ok:
        current_validation = voice_hotkey_sync_windows.validate_provider_hotkey(
            ui._voice_program_settings.get("provider"),
            ui._get_hold_voice_hotkey_text(),
        )
        ui._set_voice_hotkey_save_state(
            "saved" if current_validation.ok else "retry"
        )
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            result.message + " 已保留当前快捷键。",
            ui._VOICE_PAGE_INDEX,
        )
        ui._finish_voice_hotkey_operation()
        return
    current = ui._get_hold_voice_hotkey_text()
    current_source = config.voice_hotkey_source_for_provider(
        ui._config,
        result.provider_id,
        trigger=ui._voice_hotkey_trigger(result.provider_id),
    )
    if not explicit and current_source == config.VOICE_HOTKEY_SOURCE_MANUAL:
        ui._finish_voice_hotkey_operation()
        return
    validation = voice_hotkey_sync_windows.validate_provider_hotkey(
        result.provider_id, result.hotkey, for_execution=True)
    if not validation.ok:
        ui._set_voice_hotkey_save_state("retry")
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(validation.message, ui._VOICE_PAGE_INDEX)
        ui._finish_voice_hotkey_operation()
        return
    if (
        result.hotkey == current
        and current_source == config.VOICE_HOTKEY_SOURCE_AUTO
    ):
        ui._set_voice_hotkey_save_state("saved")
        ui._set_error_message("", ui._VOICE_PAGE_INDEX)
        ui._set_status_message(result.message, ui._VOICE_PAGE_INDEX)
        ui._finish_voice_hotkey_operation()
        return
    ui._set_voice_hotkey_text(
        key_mapping.VoiceTriggerMode.HOLD,
        result.hotkey,
    )
    if not ui._persist_voice_settings(
        hotkey_source=config.VOICE_HOTKEY_SOURCE_AUTO
    ):
        ui._set_voice_hotkey_text(
            key_mapping.VoiceTriggerMode.HOLD,
            current,
        )
        ui._set_voice_hotkey_save_state("retry")
        ui._finish_voice_hotkey_operation()
        return
    ui._set_voice_hotkey_save_state("saved")
    ui._set_status_message(
        result.message
        + ui._mapping_save_status_suffix(),
        ui._VOICE_PAGE_INDEX,
    )
    ui._finish_voice_hotkey_operation()
