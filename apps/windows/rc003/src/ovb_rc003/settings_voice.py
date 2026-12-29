"""Select the transcription route and configure recording and voice providers."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import List

from . import (
    app_voice_controls,
    bridge_launcher,
    bridge_runtime_status,
    config,
    key_mapping,
    local_voice_settings,
    model_voice,
    model_storage,
    model_services,
    logging_setup,
    product_identity,
    shell_targets,
    single_instance,
    voice_hotkey_sync_windows,
    voice_program_manager,
    voice_program_versions,
    wetype_control_windows,
    workbuddy_voice,
)
from .settings_operations import _driver_action_active_event, _vb_cable_test_active_event


def initialize_local_voice(ui) -> None:
    ui._local_components = local_voice_settings.LocalVoiceSettings(
        ui._config_root, ui._background_shutdown_event, options=model_voice.preferences(ui._config))
    ui._modelMoveFinished.connect(ui._on_model_move_finished)
    ui.localDownloadUpdate.connect(ui._on_local_download_update)
    ui.modelTestFinished.connect(ui._on_model_test_finished)
    ui._localRemovalFinished.connect(ui._on_local_removal_finished)


def initialize_provider(ui) -> None:
    ui._trigger_mode_index = 0
    saved_voice_hotkeys = ui._config.get("voice_hotkeys", {})
    ui._voice_hotkeys = {
        mode: str(
            saved_voice_hotkeys.get(
                mode.value,
                key_mapping.voice_hotkey_for_trigger_mode(mode),
            )
        )
        for mode in ui._TRIGGER_MODE_ORDER
    }
    if config.voice_hotkey_trigger_for_settings(ui._config) == "toggle":
        ui._voice_hotkeys[key_mapping.VoiceTriggerMode.HOLD] = config.voice_hotkey_for_provider(
            ui._config, ui._config.get("voice_program", {}).get("provider"), trigger="toggle")
    ui._voice_program_settings = (
        voice_program_manager.normalize_voice_program_settings(
            ui._config.get("voice_program")
        )
    )
    ui._voice_program_settings_dirty = False
    ui._voice_program_status_text = ""
    ui._voice_program_status_code = "unknown"
    ui._voice_program_version = {}
    ui._voice_program_elevation_status = "unknown"
    ui._voice_program_options = voice_program_manager.provider_options()
    ui._voice_program_status_refresh_running = False
    ui._voice_program_status_refresh_pending = False
    ui._voiceProgramStatusRefreshReady.connect(
        ui._on_voice_program_status_refresh_ready
    )
    ui._voiceCatalogChanged.connect(ui._on_voice_catalog_changed)
    ui._voice_program_options_refresh_running = False
    ui._voice_program_options_refresh_pending = False
    ui._voiceProgramOptionsRefreshReady.connect(
        ui._on_voice_program_options_refresh_ready
    )


def _components(ui, polish):
    return ui._local_components.polish if polish else ui._local_components


def open_local_voice_folder(ui, polish=False) -> None:
    if not ui.localVoiceSelected or ui.localVoiceRemoving:
        return
    try:
        _components(ui, polish).open_folder()
    except OSError:
        ui._set_error_message("无法打开组件的存放位置。", ui._VOICE_PAGE_INDEX)


def can_remove_local_voice(ui, polish=False) -> bool:
    return _can_manage_files(ui, polish, "删除")


def _can_manage_files(ui, polish, action):
    if polish:
        opts = model_voice.preferences(ui._config)
        if not opts["enabled"] or opts["polish"] != model_voice.LOCAL_POLISH:
            return False
    if _components(ui, polish).variant in model_voice.CLOUD:
        return False
    if (not ui.localVoiceSelected or ui._local_components.busy or ui.voiceRuntimeBusy
            or ui._voice_settings_write_start_blocked()
            or ui._background_shutdown_event.is_set()):
        ui._set_error_message(f"正在处理其他任务，请稍后再{action}。", ui._VOICE_PAGE_INDEX)
        return False
    if (not bridge_launcher.in_process_bridge_running()
            and single_instance.bridge_instance_running()):
        ui._set_error_message(f"请先停止独立运行的遥控器服务，再{action}组件。", ui._VOICE_PAGE_INDEX)
        return False
    return True


def change_model_folder(ui, polish, url):
    from PySide6.QtCore import QUrl

    if ui._model_testing or not _can_manage_files(ui, polish, "移动"):
        return
    target = _components(ui, polish)
    destination = Path(QUrl(url).toLocalFile()) if url else ui._config_root
    if destination == Path(target.location or ui._config_root):
        return
    target.cancel_removal()
    target.moving = True
    ui._set_page_feedback(ui._VOICE_PAGE_INDEX, status="正在更改模型存放位置…", error="")
    ui.localVoiceChanged.emit()
    shutdown = ui._background_shutdown_event
    move = model_storage.Move(target.files, target.storage_root(), destination)

    def prepare():
        error = ""
        try:
            move.prepare(shutdown)
        except FileExistsError:
            error = "新位置已有同类模型或下载文件，请另选文件夹。"
        except Exception:
            error = "未能更改位置，请检查本机文件夹权限和剩余空间。"
        if shutdown.is_set():
            move.close()
        else:
            ui._modelMoveFinished.emit((polish, move, error))

    try:
        ui._start_background_task(prepare, "model-storage")
    except RuntimeError:
        on_model_move_finished(ui, (polish, move, "未能开始移动，请稍后重试。"))


def on_model_move_finished(ui, result):
    from . import local_transcription

    polish, move, error = result
    target = _components(ui, polish)
    target.moving = False
    try:
        if ui._background_shutdown_event.is_set():
            return
        if error:
            ui._set_error_message(error, ui._VOICE_PAGE_INDEX)
            return
        if not _can_manage_files(ui, polish, "移动"):
            return
        if target.storage_root() != move.source:
            ui._set_error_message("原存放位置已变化，请重新选择。", ui._VOICE_PAGE_INDEX)
            return
        opts = model_voice.preferences(ui._config)
        location = "" if move.destination == ui._config_root else str(move.destination)
        if location:
            opts["folders"][target.kind] = location
        else:
            opts["folders"].pop(target.kind, None)
        with local_transcription.component_access(ui._config_root):
            retained = move.commit(lambda: _save_voice_preference(ui, model_voice.KEY, opts, "存放位置"))
        if retained is None:
            ui._set_error_message("存放位置保存失败，原文件已保留，请稍后重试。", ui._VOICE_PAGE_INDEX)
            return
        target.finish_move(location)
        message = "已更改存放位置。"
        if retained:
            message += "部分旧文件正在使用或已变化，已留在原位置。"
        elif move.source is None:
            message += "原位置不可用，未移动旧文件。"
        ui._set_page_feedback(ui._VOICE_PAGE_INDEX, status=message, error="")
    except (OSError, ValueError, RuntimeError):
        ui._set_error_message("未能切换位置，原文件已保留。请在录音结束后检查文件夹再试。", ui._VOICE_PAGE_INDEX)
    finally:
        try:
            move.close()
        except OSError:
            ui._set_error_message("临时文件未能清理，请检查所选文件夹。", ui._VOICE_PAGE_INDEX)
        ui.localVoiceChanged.emit()
        ui.voiceRuntimeStatusChanged.emit()


def prepare_local_voice_removal(ui, polish=False) -> str:
    if not ui._can_remove_local_voice(polish):
        ui.cancelLocalVoiceRemoval(polish)
        return ""
    try:
        size = _components(ui, polish).prepare_removal()
    except OSError:
        ui._set_error_message("无法确认组件文件的位置或权限，未删除。", ui._VOICE_PAGE_INDEX)
        return ""
    if not size:
        ui._set_error_message("没有可删除的组件。", ui._VOICE_PAGE_INDEX)
    return size


def remove_local_voice(ui, polish=False) -> None:
    remove = _components(ui, polish).removal_task(
        lambda: ui._can_remove_local_voice(polish), ui._localRemovalFinished.emit)
    if remove is None:
        return
    ui._set_page_feedback(ui._VOICE_PAGE_INDEX, status="", error="")
    ui.localVoiceChanged.emit()
    try:
        ui._start_background_task(remove, "local-voice-remove")
    except RuntimeError:
        ui._on_local_removal_finished("未能开始删除，请稍后重试。")


def on_local_removal_finished(ui, error: str, deferred: bool = False) -> None:
    if ui._background_shutdown_event.is_set():
        return
    message = ui._local_components.active.finish_removal(deferred)
    ui._set_page_feedback(ui._VOICE_PAGE_INDEX, error=error, status="" if error else message)
    ui.localVoiceChanged.emit()
    ui.voiceRuntimeStatusChanged.emit()


def select_local_voice(ui, enabled: bool) -> None:
    if (enabled == ui.localVoiceSelected or ui.localVoiceRemoving or ui._endpoint_preflight_busy
            or ui._voice_settings_write_start_blocked()
            or _driver_action_active_event.is_set() or _vb_cable_test_active_event.is_set()):
        return
    if not ui._set_application_voice_enabled("local_transcription_enabled", enabled, "转写方式"):
        return
    ui._clear_pending_voice_hotkey_load()
    ui._local_components.route_changed()
    ui.localVoiceChanged.emit()
    ui.voiceRuntimeStatusChanged.emit()
    ui._set_status_message("", ui._VOICE_PAGE_INDEX)
    if not enabled:
        ui._request_endpoint_options_refresh()
        ui.refreshVoiceProgramStatus()
        ui.refreshVoiceProgramOptions()
        ui.loadVoiceHotkeyFromProvider()


def download_local_voice(ui, polish=False) -> None:
    target = _components(ui, polish)
    if ui._local_components.busy and target is not ui._local_components.active:
        return
    if polish and target.progress < 0:
        opts = model_voice.preferences(ui._config)
        if not opts["enabled"] or opts["polish"] != model_voice.LOCAL_POLISH:
            return
    if target.progress < 0 and target.storage_root() is None:
        ui._set_error_message("存放位置不可用，请接回磁盘或在「···」中更改存放位置。", ui._VOICE_PAGE_INDEX)
        return
    download = target.download_task(
        can_start=ui.localVoiceSelected and not ui.configurationReadOnly and not ui.voiceRuntimeBusy,
        report=ui.localDownloadUpdate.emit,
    )
    if download is None:
        return
    ui._set_page_feedback(ui._VOICE_PAGE_INDEX, status="", error="")
    ui.localVoiceChanged.emit()
    try:
        ui._start_background_task(download, "local-voice-download")
    except RuntimeError:
        ui._on_local_download_update(local_voice_settings.FAILED)


def on_local_download_update(ui, value: int) -> None:
    if ui._background_shutdown_event.is_set():
        return
    ui._local_components.active.update_download(value)
    if value < 0:
        ui.voiceRuntimeStatusChanged.emit()
        if value == local_voice_settings.FAILED and ui.localVoiceSelected:
            ui._set_error_message("组件下载或校验失败，请检查网络和磁盘空间。重试会沿用有效进度。", ui._VOICE_PAGE_INDEX)
    ui.localVoiceChanged.emit()


def voice_bubble_area():
    from PySide6.QtWidgets import QApplication

    from PySide6.QtGui import QCursor
    screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
    area = screen.availableGeometry()
    return dict(x=area.x(), bottom=area.y() + area.height(), width=area.width())


def copy_voice_result(text):
    from PySide6.QtWidgets import QApplication

    if not text:
        return False
    clipboard = QApplication.clipboard()
    clipboard.setText(text)
    return clipboard.text() == text


def set_work_buddy_native_voice_enabled(ui, enabled: bool) -> None:
    if ui._set_application_voice_enabled(workbuddy_voice.ENABLED_SETTING, enabled, "WorkBuddy"):
        ui.workBuddyNativeVoiceChanged.emit()


def set_doubao_chat_voice_enabled(ui, enabled: bool) -> None:
    if ui._set_application_voice_enabled(app_voice_controls.DOUBAO.enabled_setting, enabled, "豆包"):
        ui.doubaoChatVoiceChanged.emit()


def set_codex_native_voice_enabled(ui, enabled: bool) -> None:
    if ui._set_application_voice_enabled(app_voice_controls.CODEX.enabled_setting, enabled, "Codex"):
        ui.codexNativeVoiceChanged.emit()


def set_application_voice_enabled(ui, key, enabled, label):
    return _save_voice_preference(ui, key, enabled, label)


def save_model(ui, options):
    if (not ui.localVoiceSelected or ui._local_components.busy or ui._model_testing
            or not _save_voice_preference(ui, model_voice.KEY, options, "模型转写")):
        ui.localVoiceChanged.emit()
        return False
    ui._local_components.select(options["speech"])
    ui._local_components.polish.cancel_removal()
    ui.localVoiceChanged.emit()
    ui.voiceRuntimeStatusChanged.emit()
    return True


def configure_service(ui, key, url, model, token, remove):
    opts = model_voice.preferences(ui._config)
    if key not in model_voice.CLOUD or key not in (opts["speech"], opts["polish"]):
        return False
    if remove:
        opts["services"].pop(key, None)
    else:
        try:
            opts["services"][key] = model_services.configure(
                key, url, model, token, opts["services"].get(key, {}))
        except (OSError, ValueError, TypeError):
            return False
    if not save_model(ui, opts):
        return False
    ui._model_tests.pop(key, None)
    ui.localVoiceChanged.emit()
    return True


def test_service(ui, key):
    opts = model_voice.preferences(ui._config)
    if (ui._model_testing or ui.voiceRuntimeBusy or not ui.localVoiceSelected
            or key not in (opts["speech"], opts["polish"])
            or key not in opts["services"]):
        return
    ui._model_testing = key
    ui._model_tests[key] = "测试中"
    ui.localVoiceChanged.emit()

    def check():
        try:
            model_services.run(lambda: model_services.check(opts, key), ui._background_shutdown_event, 10)
            message = "已连接"
        except model_services.ServiceError as error:
            message = str(error)
        except Exception:
            message = "测试失败"
        if not ui._background_shutdown_event.is_set():
            ui.modelTestFinished.emit(key, message)

    try:
        ui._start_background_task(check, "model-service-test")
    except RuntimeError:
        ui._on_model_test_finished(key, "测试失败")


def edit_model(ui, field, value):
    options = model_voice.preferences(ui._config)
    choices = {"speech": model_voice.SPEECH, "polish": model_voice.POLISH, "style": model_voice.STYLES}
    if field in choices:
        if value not in choices[field]:
            return False
        options[field] = value
    elif field == "enabled":
        options[field] = value == "true"
    elif field == "prompt":
        if not value.strip():
            return False
        style = options["style"]
        if value == model_voice.default_prompt(options):
            options["prompts"].pop(style, None)
        else:
            options["prompts"][style] = value
    elif field == "words":
        options[field] = list(dict.fromkeys(w.strip() for w in value.splitlines() if w.strip()))
    else:
        return False
    return save_model(ui, options)


def _save_voice_preference(ui, key, value, label):
    if (ui.configurationReadOnly or ui._remote_selection_busy
            or ui._settings_save_busy or ui.inputCaptureInUse
            or ui._voice_hotkey_busy or ui.voiceRuntimeBusy):
        return False
    updated = {**ui._config, key: value}
    try:
        ui._config = config.save_config_and_load(
            config.config_path(ui._config_root), updated
        )
    except config.ConfigTransactionError:
        ui._set_error_message("语音设置保存失败，无法确认原设置是否恢复，请重新打开无线麦核对。", ui._VOICE_PAGE_INDEX)
        return False
    except (OSError, ValueError, config.ConfigPrivacyError) as exc:
        logging_setup.get_logger(ui._config_root).warning(
            "%s voice preference save failed: %s", label, type(exc).__name__
        )
        ui._set_error_message(f"{label} 语音设置保存失败，请重试。", ui._VOICE_PAGE_INDEX)
        return False
    ui._set_error_message("", ui._VOICE_PAGE_INDEX)
    ui._bump_settings_revision()
    return True


def set_remote_recording_preferences(ui, mode_index: int, limit_index: int) -> None:
    if ui.configurationReadOnly:
        return
    from .chromecast_voice import MODES, LIMITS
    logger = logging_setup.get_logger(ui._config_root)
    if (ui.isRc003Device or ui._remote_selection_busy or ui._settings_save_busy
            or ui.inputCaptureInUse or ui._voice_hotkey_busy or ui.voiceRuntimeBusy
            or mode_index not in range(len(MODES)) or limit_index not in range(len(LIMITS))):
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message("当前无法更改录音设置，原设置已保留；请稍后重试。", 2)
        ui.remoteSelectionChanged.emit()
        logger.info("recording preferences rejected: mode_index=%s limit_index=%s hotkey_busy=%s voice_state=%s",
                    mode_index, limit_index, ui._voice_hotkey_busy, ui.voiceRuntimeState)
        return
    updated = dict(ui._config)
    mode_changed = updated.get("remote_recording_mode") != MODES[mode_index]
    updated["remote_recording_mode"] = MODES[mode_index]
    updated["remote_recording_limit_seconds"] = LIMITS[limit_index]
    try:
        saved = config.save_config_and_load(config.config_path(ui._config_root), updated)
    except Exception as exc:
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        message = ("录音模式保存失败，无法确认原设置是否恢复，请重新打开无线麦核对。"
                   if isinstance(exc, config.ConfigTransactionError)
                   else "录音模式保存失败，原设置已保留。")
        ui._set_error_message(message, ui._VOICE_PAGE_INDEX)
        ui.remoteSelectionChanged.emit()
        logger.warning("recording preferences save failed: mode=%s limit=%s",
                       MODES[mode_index], LIMITS[limit_index])
        return
    ui._config = saved
    logger.info("recording preferences saved: mode=%s limit=%s",
                saved["remote_recording_mode"], saved["remote_recording_limit_seconds"])
    ui._set_voice_hotkey_text(key_mapping.VoiceTriggerMode.HOLD,
                               ui._display_voice_hotkey())
    ui.voiceHotkeySourceChanged.emit()
    ui._bump_settings_revision()
    ui.remoteSelectionChanged.emit()
    ui._set_error_message("", ui._VOICE_PAGE_INDEX)
    ui._set_status_message("录音设置已保存，下一次录音使用新设置。", 2)
    if mode_changed and not ui.localVoiceSelected:
        # Silent providers read the newly selected mode. WeType stays
        # explicit-only; manual shortcuts are preserved by the loader.
        ui.loadVoiceHotkeyFromProvider()


def set_voice_program_settings_dirty(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._voice_program_settings_dirty:
        return
    ui._voice_program_settings_dirty = value
    ui.voiceProgramSettingsDirtyChanged.emit()


def voice_program_status_payload(settings: dict, root: Path | None) -> tuple[str, str, str, dict]:
    try:
        status = voice_program_manager.inspect_voice_program(
            settings
        )
        text = voice_program_manager.status_text(status)
        code = status.code
        elevation_status = (
            "elevated"
            if status.running and status.elevated is True
            else "standard"
            if status.running and status.elevated is False
            else "unknown"
        )
    except Exception:
        return "无法读取语音程序状态", "unknown", "unknown", {}
    try:
        version = voice_program_versions.inspect_version(status, root) if root is not None else {}
    except Exception:
        # A missing or inaccessible version must never hide the running state.
        version = {"details": "", "message": "暂时无法读取版本", "state": "unknown"}
    return text, code, elevation_status, version


def _apply_voice_program_status_payload(
    ui, payload: tuple[str, str, str, dict]
) -> None:
    text, code, elevation_status, version = payload
    if version != ui._voice_program_version:
        ui._voice_program_version = version
        ui.voiceProgramVersionChanged.emit()
    if elevation_status != ui._voice_program_elevation_status:
        ui._voice_program_elevation_status = elevation_status
        ui.voiceProgramElevationStatusChanged.emit()
    if text != ui._voice_program_status_text:
        ui._voice_program_status_text = text
        ui.voiceProgramStatusTextChanged.emit()
    if code != ui._voice_program_status_code:
        ui._voice_program_status_code = code
        ui.voiceProgramStatusCodeChanged.emit()


def on_voice_catalog_changed(ui, scope) -> None:
    provider = ui._voice_program_settings.get("provider")
    if (not ui._background_shutdown_event.is_set()
            and ui._active_page_index == ui._VOICE_PAGE_INDEX
            and voice_program_versions.SCOPES.get(provider) == scope):
        ui._request_voice_program_status_refresh()


def refresh_voice_program_status(ui) -> None:
    _apply_voice_program_status_payload(ui,
        ui._voice_program_status_payload(
            dict(ui._voice_program_settings)
        )
    )


def request_voice_program_status_refresh(ui) -> None:
    if ui.localVoiceSelected:
        return
    if ui._voice_program_status_refresh_running:
        ui._voice_program_status_refresh_pending = True
        return

    settings_snapshot = dict(ui._voice_program_settings)
    ui._voice_program_status_refresh_running = True

    def run() -> None:
        payload = ui._voice_program_status_payload(settings_snapshot)
        ui._emit_background_result(
            ui._voiceProgramStatusRefreshReady,
            (settings_snapshot, payload),
        )

    try:
        ui._start_background_task(
            run,
            "voice-program-status-refresh",
        )
    except Exception:
        ui._voice_program_status_refresh_running = False
        _apply_voice_program_status_payload(ui,
            ("无法读取语音程序状态", "unknown", "unknown", {})
        )


def on_voice_program_status_refresh_ready(ui, result: object) -> None:
    if ui._background_shutdown_event.is_set():
        return
    ui._voice_program_status_refresh_running = False
    settings_snapshot, payload = result
    stale = settings_snapshot != ui._voice_program_settings
    if not stale:
        _apply_voice_program_status_payload(ui, payload)

    refresh_again = ui._voice_program_status_refresh_pending or stale
    ui._voice_program_status_refresh_pending = False
    if refresh_again:
        ui._schedule_voice_program_status_refresh()


def schedule_voice_program_status_refresh(ui) -> None:
    from PySide6.QtCore import QTimer

    QTimer.singleShot(0, ui._request_voice_program_status_refresh)


def _voice_program_options_payload(settings_snapshot: dict) -> List[str]:
    options = voice_program_manager.provider_options()
    for provider_id in (
        voice_program_manager.VOICE_PROGRAM_SOGOU,
        voice_program_manager.VOICE_PROGRAM_WETYPE,
        voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
        voice_program_manager.VOICE_PROGRAM_CHATTERFLY,
    ):
        candidate = dict(settings_snapshot)
        candidate["provider"] = provider_id
        try:
            status = voice_program_manager.inspect_voice_program(candidate)
        except Exception:  # noqa: BLE001 - leave the stable name intact
            continue
        if status.code != "not_found":
            continue
        index = voice_program_manager.VOICE_PROGRAM_SELECTABLE_PROVIDER_ORDER.index(provider_id)
        options[index] += "（未安装）"
    return options


def request_voice_program_options_refresh(ui) -> None:
    if ui.localVoiceSelected:
        return
    if ui._voice_program_options_refresh_running:
        ui._voice_program_options_refresh_pending = True
        return
    settings_snapshot = dict(ui._voice_program_settings)
    ui._voice_program_options_refresh_running = True

    def run() -> None:
        payload = _voice_program_options_payload(settings_snapshot)
        ui._emit_background_result(
            ui._voiceProgramOptionsRefreshReady,
            payload,
        )

    try:
        ui._start_background_task(
            run,
            "voice-program-options-refresh",
        )
    except Exception:
        ui._voice_program_options_refresh_running = False


def on_voice_program_options_refresh_ready(ui, payload: object) -> None:
    from PySide6.QtCore import QTimer

    if ui._background_shutdown_event.is_set():
        return
    ui._voice_program_options_refresh_running = False
    options = [str(item) for item in payload]
    if options != ui._voice_program_options:
        ui._voice_program_options = options
        ui.voiceProgramOptionsChanged.emit()
    refresh_again = ui._voice_program_options_refresh_pending
    ui._voice_program_options_refresh_pending = False
    if refresh_again:
        QTimer.singleShot(0, ui._request_voice_program_options_refresh)


def replace_voice_program_settings(ui, raw: object) -> None:
    previous = dict(ui._voice_program_settings)
    current = voice_program_manager.normalize_voice_program_settings(raw)
    ui._voice_program_settings = current
    if current["provider"] != previous.get("provider"):
        ui.selectedVoiceProgramIndexChanged.emit()
        ui.voiceHotkeySourceChanged.emit()
        # Do not display the previous provider's running/installed
        # state while the newly-selected provider is checked.
        _apply_voice_program_status_payload(ui,
            ("", "unknown", "unknown", {})
        )
    if current["custom_executable"] != previous.get("custom_executable"):
        ui.voiceProgramCustomPathChanged.emit()
    if current["launch_on_bridge_start"] != previous.get(
        "launch_on_bridge_start"
    ):
        ui.voiceProgramLaunchOnBridgeStartChanged.emit()
    if current["launch_elevated"] != previous.get("launch_elevated"):
        ui.voiceProgramLaunchElevatedChanged.emit()
    ui._request_voice_program_status_refresh()


def _voice_settings_write_block_reason(ui) -> str:
    if ui.configurationReadOnly:
        return ui._configuration_error
    if _vb_cable_test_active_event.is_set():
        return "VB-CABLE 通道测试正在运行；测试结束后再修改语音设置。"
    if ui._get_bridge_launch_busy():
        return "遥控器服务正在启动；完成后再修改语音设置。"
    if ui._endpoint_preflight_busy or _driver_action_active_event.is_set():
        return "输出端点正在处理；完成后再修改语音设置。"
    return ""


def voice_settings_write_start_blocked(ui) -> bool:
    return bool(
        _voice_settings_write_block_reason(ui)
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    )


def persist_voice_settings(
    ui,
    *,
    hotkey_source: object = None,
    allow_empty_hotkey: bool = False,
) -> bool:
    block_reason = _voice_settings_write_block_reason(ui)
    if block_reason:
        ui._set_error_message(block_reason, ui._VOICE_PAGE_INDEX)
        return False

    hotkey_text = ui._voice_hotkeys[
        key_mapping.VoiceTriggerMode.HOLD
    ].strip()
    provider_id = str(ui._voice_program_settings.get("provider", ""))
    validation = voice_hotkey_sync_windows.validate_provider_hotkey(
        provider_id,
        hotkey_text,
    )
    if not validation.ok:
        if not (allow_empty_hotkey and not hotkey_text):
            ui._set_error_message(
                validation.message,
                ui._VOICE_PAGE_INDEX,
            )
            return False
        hotkey_source = config.VOICE_HOTKEY_SOURCE_DEFAULT
    else:
        hotkey_text = validation.hotkey

    new_config = dict(ui._config)
    new_config["voice_trigger_mode"] = (
        key_mapping.VoiceTriggerMode.HOLD.value
    )
    new_config.pop("voice_release_finish_tap_enabled", None)
    new_config["voice_program"] = dict(ui._voice_program_settings)
    config.set_voice_hotkey_for_provider(
        new_config,
        provider_id,
        hotkey_text,
        source=hotkey_source,
        trigger=ui._voice_hotkey_trigger(provider_id),
    )
    config_path = config.config_path(ui._config_root)
    try:
        saved_config = config.save_config_and_load(config_path, new_config)
    except Exception as exc:  # noqa: BLE001 - a Qt slot must not escape
        ui._set_error_message(
            f"语音设置保存失败：{exc}",
            ui._VOICE_PAGE_INDEX,
        )
        return False

    ui._config = saved_config
    ui._bump_settings_revision()
    ui.voiceHotkeySourceChanged.emit()
    saved_hotkey = ui._display_voice_hotkey(provider_id)
    ui._set_voice_hotkey_text(
        key_mapping.VoiceTriggerMode.HOLD, saved_hotkey
    )
    ui._replace_voice_program_settings(saved_config.get("voice_program"))
    ui._set_voice_program_settings_dirty(False)
    ui._refresh_settings_dirty_state()
    ui._set_error_message("", ui._VOICE_PAGE_INDEX)
    ui._set_status_message(
        "语音设置已自动保存。" + ui._mapping_save_status_suffix(),
        ui._VOICE_PAGE_INDEX,
    )
    return True


def update_and_persist_voice_program(
    ui,
    updated: dict,
    *,
    hotkey_source: object = None,
    allow_empty_hotkey: bool = False,
) -> bool:
    previous = dict(ui._voice_program_settings)
    previous_dirty = ui._voice_program_settings_dirty
    ui._replace_voice_program_settings(updated)
    ui._set_voice_program_settings_dirty(True)
    if ui._persist_voice_settings(
        hotkey_source=hotkey_source,
        allow_empty_hotkey=allow_empty_hotkey,
    ):
        return True
    ui._replace_voice_program_settings(previous)
    ui._set_voice_program_settings_dirty(previous_dirty)
    return False


def get_voice_program_options(ui) -> List[str]:
    return list(ui._voice_program_options)


def get_selected_voice_program_index(ui) -> int:
    return voice_program_manager.provider_index(
        ui._voice_program_settings.get("provider")
    )


def set_selected_voice_program_index(ui, value: int) -> None:
    if ui._voice_hotkey_busy or ui._voice_settings_write_start_blocked():
        return
    provider_id = voice_program_manager.provider_id_for_index(value)
    # Disabled/custom IDs remain readable for old configurations only.
    if (
        provider_id == voice_program_manager.VOICE_PROGRAM_NONE
        or provider_id not in voice_program_manager.VOICE_PROGRAM_SELECTABLE_PROVIDER_ORDER
    ):
        return
    if provider_id == ui._voice_program_settings.get("provider"):
        ui.loadVoiceHotkeyFromProvider()
        return
    remembered_hotkey = ui._display_voice_hotkey(provider_id)
    previous_hotkey = ui._get_hold_voice_hotkey_text()
    ui._set_voice_hotkey_busy(True)
    if (
        config.voice_hotkey_source_for_provider(ui._config, provider_id,
                                                trigger=ui._voice_hotkey_trigger(provider_id))
        == config.VOICE_HOTKEY_SOURCE_MANUAL
    ):
        _on_selected_voice_program_hotkey_ready(ui,
            provider_id,
            remembered_hotkey,
            previous_hotkey,
            True,
            voice_hotkey_sync_windows.VoiceHotkeySyncResult(
                provider_id,
                True,
                "manual",
                remembered_hotkey,
                "已保留手动录入的快捷键。",
            ),
        )
        return
    ui._set_status_message("正在读取语音程序快捷键…", ui._VOICE_PAGE_INDEX)
    ui._submit_voice_hotkey_step(
        lambda: voice_hotkey_sync_windows.read_provider_hotkey(
            provider_id,
            **({"trigger": "toggle"} if ui._voice_hotkey_trigger(provider_id) == "toggle" else {}),
        ),
        lambda ok, payload: _on_selected_voice_program_hotkey_ready(ui,
            provider_id,
            remembered_hotkey,
            previous_hotkey,
            ok,
            payload,
        ),
    )


def _on_selected_voice_program_hotkey_ready(
    ui,
    provider_id: str,
    remembered_hotkey: str,
    previous_hotkey: str,
    ok: bool,
    payload: object,
) -> None:
    if ok:
        read_result = payload
    else:
        read_result = voice_hotkey_sync_windows.VoiceHotkeySyncResult(
            provider_id,
            False,
            "read_failed",
            message=f"读取语音程序快捷键失败：{payload}",
        )
    selected_hotkey = (
        read_result.hotkey if read_result.ok else remembered_hotkey
    )
    ui._set_voice_hotkey_text(
        key_mapping.VoiceTriggerMode.HOLD,
        selected_hotkey,
    )
    updated = dict(ui._voice_program_settings)
    updated["provider"] = provider_id
    if voice_program_manager.is_launchable_provider(provider_id):
        preferences = dict(updated.get("launch_on_bridge_start_by_provider", {}))
        # Preserve the old first-selection default, but never overwrite
        # an explicit saved false when selecting this program again.
        preferences.setdefault(provider_id, True)
        updated["launch_on_bridge_start_by_provider"] = preferences
    hotkey_source = (
        config.VOICE_HOTKEY_SOURCE_AUTO
        if read_result.ok and read_result.code != "manual"
        else None
    )
    allow_empty_hotkey = not read_result.ok and not selected_hotkey.strip()
    if not ui._update_and_persist_voice_program(
        updated,
        hotkey_source=hotkey_source,
        allow_empty_hotkey=allow_empty_hotkey,
    ):
        ui._set_voice_hotkey_text(
            key_mapping.VoiceTriggerMode.HOLD,
            previous_hotkey,
        )
        ui._set_voice_hotkey_save_state("retry")
        ui._finish_voice_hotkey_operation()
        return
    if provider_id == voice_program_manager.VOICE_PROGRAM_CHATTERFLY:
        # Saving the provider succeeded. Keyboard readback is only a reference.
        ui._set_voice_hotkey_save_state("saved")
        ui._set_error_message("", ui._VOICE_PAGE_INDEX)
        ui._set_status_message(
            "遥控器直接控制 Chatterfly 录音，无需设置快捷键。" + ui._mapping_save_status_suffix(),
            ui._VOICE_PAGE_INDEX,
        )
    elif read_result.ok:
        ui._set_voice_hotkey_save_state("saved")
        ui._set_status_message(
            read_result.message
            + (
                ui._mapping_save_status_suffix()
            ),
            ui._VOICE_PAGE_INDEX,
        )
    elif read_result.code != "local_only":
        ui._set_voice_hotkey_save_state("retry")
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            read_result.message
            + (
                " 已改用该程序上次保存的快捷键。"
                if selected_hotkey
                else " 请点击“录入”设置按住型快捷键。"
            ),
            ui._VOICE_PAGE_INDEX,
        )
    else:
        ui._set_voice_hotkey_save_state("saved")
        if provider_id == voice_program_manager.VOICE_PROGRAM_WETYPE:
            ui._set_error_message("", ui._VOICE_PAGE_INDEX)
            ui._set_status_message(read_result.message, ui._VOICE_PAGE_INDEX)
    if provider_id in {voice_program_manager.VOICE_PROGRAM_WETYPE,
                       voice_program_manager.VOICE_PROGRAM_DOUBAO_IME}:
        _prepare_selected_input_profile(ui, provider_id)
        return
    ui._finish_voice_hotkey_operation()

    if provider_id == voice_program_manager.VOICE_PROGRAM_SOGOU:
        ui._launch_voice_program(
            feedback_page_index=ui._VOICE_PAGE_INDEX,
            prior_error=(ui._page_feedback[ui._VOICE_PAGE_INDEX].error
                         if not read_result.ok and read_result.code != "local_only"
                         else ""),
        )


def _prepare_selected_input_profile(ui, provider_id: str) -> None:
    # The choice is already persisted. Keep existing dropdown exclusion
    # through activation; this operation never starts a voice session.
    if ui._voice_runtime_state in {
        bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
        bridge_runtime_status.VOICE_RUNTIME_MIC_CONFIRMED,
        bridge_runtime_status.VOICE_RUNTIME_RECEIVING_AUDIO,
        bridge_runtime_status.VOICE_RUNTIME_FINISHING,
    } or ui._get_input_capture_in_use():
        ui._finish_voice_hotkey_operation()
        ui._set_status_message(
            "选择已保存；当前语音或按键操作结束后，下次启动语音时切换。",
            ui._VOICE_PAGE_INDEX,
        )
        return
    revision = ui._settings_revision
    cancel = threading.Event()
    prior = ui._page_feedback[ui._VOICE_PAGE_INDEX]
    started = time.monotonic()
    logger = logging_setup.get_logger(ui._config_root)
    logger.info("input profile selection provider=%s phase=starting", provider_id)

    def completed(ok, value):
        logger.info(
            "input profile selection provider=%s phase=finished success=%s "
            "elapsed_ms=%d error_type=%s", provider_id, bool(ok),
            int((time.monotonic() - started) * 1000),
            "none" if ok else type(value).__name__,
        )
        if (ui._settings_revision != revision or
                ui._voice_program_settings.get("provider") != provider_id):
            ui._finish_voice_hotkey_operation()
            return
        ui._finish_voice_hotkey_operation()
        ui._set_status_message(prior.status if ok else "", ui._VOICE_PAGE_INDEX)
        if not ok:
            ui._set_error_message(
                "选择已保存，但系统输入法切换未完成；请稍后重试语音。",
                ui._VOICE_PAGE_INDEX,
            )
        elif prior.error:
            ui._set_error_message(prior.error, ui._VOICE_PAGE_INDEX)

    try:
        operation = wetype_control_windows.begin_input_profile_selection(
            provider_id, cancel_event=cancel,
        )
    except Exception as exc:
        completed(False, exc)
        return
    ui._set_status_message("正在切换输入法…", ui._VOICE_PAGE_INDEX)
    ui._submit_voice_hotkey_step(
        operation.result, completed, cancel_event=cancel,
    )


def select_voice_program_menu_option(ui, index: int) -> None:
    choices = voice_program_manager.VOICE_PROGRAM_SELECTABLE_PROVIDER_ORDER[1:]
    if 0 <= index < len(choices):
        ui._set_selected_voice_program_index(
            voice_program_manager.provider_index(choices[index])
        )


def get_voice_program_system_managed(ui) -> bool:
    return voice_program_manager.is_system_managed_provider(
        ui._voice_program_settings.get("provider")
    )


def get_voice_mapping_ready(ui) -> bool:
    raw_bindings = ui._bindings.get("bindings", {})
    if not isinstance(raw_bindings, dict):
        return False
    raw_action = raw_bindings.get("mic")
    if not isinstance(raw_action, dict):
        return False
    try:
        action = key_mapping.ButtonAction.from_dict(raw_action)
    except (KeyError, TypeError, ValueError):
        return False
    return action.kind == key_mapping.ActionKind.VOICE_HOLD


def set_voice_program_custom_path(ui, value: str) -> None:
    from PySide6.QtCore import QUrl

    if ui._voice_hotkey_busy or ui._voice_settings_write_start_blocked():
        return
    local_value = QUrl(value).toLocalFile() if value.startswith("file:") else value
    local_value = local_value.strip()
    if len(local_value) >= 2 and local_value[0] == local_value[-1] == '"':
        local_value = local_value[1:-1].strip()
    if local_value == ui._voice_program_settings.get("custom_executable"):
        return
    updated = dict(ui._voice_program_settings)
    updated["custom_executable"] = local_value
    if local_value:
        candidate = dict(updated, provider=voice_program_manager.VOICE_PROGRAM_CUSTOM)
        issue = voice_program_manager.voice_configuration_issue(candidate)
        if issue:
            ui._set_error_message(issue, ui._VOICE_PAGE_INDEX)
            ui.voiceProgramCustomPathChanged.emit()
            return
    ui._update_and_persist_voice_program(updated)


def set_voice_program_launch_on_bridge_start(ui, value: bool) -> None:
    if ui._voice_hotkey_busy or ui._voice_settings_write_start_blocked():
        return
    value = bool(value)
    if value == ui._get_voice_program_launch_on_bridge_start():
        return
    updated = dict(ui._voice_program_settings)
    provider = str(updated.get("provider", ""))
    if provider != voice_program_manager.VOICE_PROGRAM_CUSTOM:
        return
    preferences = dict(updated.get("launch_on_bridge_start_by_provider", {}))
    preferences[provider] = value
    updated["launch_on_bridge_start_by_provider"] = preferences
    updated["launch_on_bridge_start"] = value
    ui._update_and_persist_voice_program(updated)


def set_voice_program_launch_elevated(ui, value: bool) -> None:
    if ui._voice_hotkey_busy or ui._voice_settings_write_start_blocked():
        return
    value = bool(value)
    if value == ui._get_voice_program_launch_elevated():
        return
    updated = dict(ui._voice_program_settings)
    provider_id = str(updated.get("provider", ""))
    preferences = updated.get("launch_elevated_by_provider")
    next_preferences = (
        dict(preferences) if isinstance(preferences, dict) else {}
    )
    next_preferences[provider_id] = value
    updated["launch_elevated_by_provider"] = next_preferences
    updated["launch_elevated"] = value
    ui._update_and_persist_voice_program(updated)


def launch_voice_program(
    ui,
    *,
    feedback_page_index: int,
    prior_error: str = "",
) -> None:
    if ui._voice_hotkey_busy or ui._voice_settings_write_start_blocked():
        return
    settings_snapshot = dict(ui._voice_program_settings)
    ui._set_voice_hotkey_busy(True)
    ui._set_error_message("", feedback_page_index)
    ui._set_status_message("正在启动语音程序…", feedback_page_index)

    def run() -> None:
        try:
            result = voice_program_manager.launch_voice_program(settings_snapshot)
        except Exception:  # noqa: BLE001 - optional launch must remain retryable
            result = None
        ui._emit_background_result(
            ui._voiceProgramLaunchReady, (feedback_page_index, result, prior_error)
        )

    try:
        ui._start_background_task(run, "voice-program-launch")
    except RuntimeError:
        ui._on_voice_program_launch_ready((feedback_page_index, None, prior_error))


def on_voice_program_launch_ready(ui, payload: object) -> None:
    if ui._background_shutdown_event.is_set():
        return
    feedback_page_index, result = payload[:2]
    prior_error = payload[2] if len(payload) > 2 else ""
    ui._set_voice_hotkey_busy(False)
    ui._schedule_application_exit_poll()
    if ui._application_exit_intent.is_set() or ui._application_exit_requested:
        return
    if result is None:
        ui._set_status_message("", feedback_page_index)
        ui._set_error_message(
            prior_error + f"语音程序启动失败，请手动启动后再试；{product_identity.DISPLAY_NAME}和遥控器服务不受影响。",
            feedback_page_index,
        )
        ui._request_voice_program_status_refresh()
        return
    message = voice_program_manager.launch_result_text(result)
    if result.code in {
        "not_found",
        "launch_failed",
        "launch_unconfirmed",
        "restart_elevated_required",
    }:
        ui._set_status_message("", feedback_page_index)
        ui._set_error_message(prior_error + message, feedback_page_index)
    else:
        ui._set_error_message(prior_error, feedback_page_index)
        ui._set_status_message(message + ui._mapping_save_status_suffix(), feedback_page_index)
    ui._request_voice_program_status_refresh()


def open_voice_program_settings(ui) -> None:
    try:
        target = (
            voice_program_manager.resolve_voice_program_settings_target(
                ui._voice_program_settings
            )
        )
    except Exception as exc:  # noqa: BLE001 - Qt slot must not escape
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        ui._set_error_message(
            f"无法查找语音程序设置入口（{exc}）",
            ui._VOICE_PAGE_INDEX,
        )
        return
    if not target.available:
        if (
            target.provider_id
            == voice_program_manager.VOICE_PROGRAM_SOGOU
        ):
            ui._set_error_message("", ui._VOICE_PAGE_INDEX)
            ui._set_status_message(
                "未安装搜狗语音，请在搜狗输入法 AI 工具箱中手动安装。",
                ui._VOICE_PAGE_INDEX,
            )
            return
        ui._set_status_message("", ui._VOICE_PAGE_INDEX)
        message = (
            "未找到微信输入法设置程序。"
            if target.provider_id
            == voice_program_manager.VOICE_PROGRAM_WETYPE
            else "未找到豆包输入法设置程序。"
            if target.provider_id
            == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
            else "未找到 Chatterfly 设置程序。"
            if target.provider_id
            == voice_program_manager.VOICE_PROGRAM_CHATTERFLY
            else "当前语音程序没有可打开的设置入口。"
        )
        ui._set_error_message(message, ui._VOICE_PAGE_INDEX)
        return

    success_message = f"已打开{target.display_name}设置。"
    if target.kind == "sogou_manual":
        ui._set_error_message("", ui._VOICE_PAGE_INDEX)
        ui._set_status_message(
            "请在任务栏通知区域（必要时先展开隐藏图标）右键搜狗语音图标，选择“设置”。",
            ui._VOICE_PAGE_INDEX,
        )
        return
    if target.kind == "sogou_toolbox":
        try:
            voice_program_manager.open_voice_program_settings(
                Path(target.target),
                target.arguments,
            )
        except Exception as exc:  # noqa: BLE001 - Qt slot must not escape
            ui._set_status_message("", ui._VOICE_PAGE_INDEX)
            ui._set_error_message(
                f"无法打开搜狗输入法 AI 工具箱（{exc}）",
                ui._VOICE_PAGE_INDEX,
            )
            return
        success_message = (
            "未安装搜狗语音，已打开 AI 工具箱，请手动安装。"
        )
    elif target.kind == "uri":
        result = shell_targets.open_external_target(target.target)
        if result.outcome is not shell_targets.ExternalTargetOutcome.OPENED:
            ui._set_status_message("", ui._VOICE_PAGE_INDEX)
            ui._set_error_message(
                f"无法打开{target.display_name}设置（{result.error}）",
                ui._VOICE_PAGE_INDEX,
            )
            return
    else:
        try:
            voice_program_manager.open_voice_program_settings(
                Path(target.target),
                target.arguments,
            )
        except Exception as exc:  # noqa: BLE001 - Qt slot must not escape
            ui._set_status_message("", ui._VOICE_PAGE_INDEX)
            ui._set_error_message(
                f"无法打开{target.display_name}设置（{exc}）",
                ui._VOICE_PAGE_INDEX,
            )
            return

    ui._set_error_message("", ui._VOICE_PAGE_INDEX)
    ui._set_status_message(
        success_message,
        ui._VOICE_PAGE_INDEX,
    )


def open_speech_settings(ui) -> None:
    ui._report_external_target(
        shell_targets.open_external_target(shell_targets.SPEECH_SETTINGS_URI),
        ui._VOICE_PAGE_INDEX,
    )
