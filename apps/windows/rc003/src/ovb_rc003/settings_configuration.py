"""Coordinate settings revisions, saving, rollback and restoring defaults."""

from __future__ import annotations

from typing import Callable, Optional

from . import (
    config,
    key_mapping,
    logging_setup,
    remote_layout,
    settings_ui,
    voice_program_manager,
    voice_route,
)
from .settings_operations import _driver_action_active_event, _vb_cable_test_active_event


def describe_load_issues(ui) -> None:
    ui._configuration_error = ""
    if ui._configuration_issues:
        details = "；".join(
            f"{issue.filename}：{issue.message}" for issue in ui._configuration_issues
        )
        ui._configuration_error = (
            f"{details} 原文件已保留，当前仅供查看；未读出的内容使用临时显示值。"
            "保存和遥控器服务已暂停，可在支持页导出日志；修复配置后请重新打开。"
        )
        try:
            logger = logging_setup.get_logger(ui._config_root)
            for issue in ui._configuration_issues:
                logger.error(
                    "settings load failed: file=%s error_type=%s reason=%s",
                    issue.filename, issue.error_type, issue.message,
                )
            if not logging_setup.flush_application_logs(logging_setup.log_dir(ui._config_root)):
                ui._configuration_error += " 本次原因未能完整写入日志。"
        except Exception:
            # A read-only/unavailable data directory must not also
            # prevent the user from seeing the recovery explanation.
            ui._configuration_error += " 本次原因未能写入日志。"


def initialize_revision(ui) -> None:
    ui._settings_dirty = bool(ui._removed_voice_bindings) and not ui.configurationReadOnly
    ui._mapping_dirty = bool(ui._removed_voice_bindings) and not ui.configurationReadOnly
    ui._mapping_legacy_only = ui._mapping_dirty
    ui._settings_revision = 0
    ui._settings_save_busy = False


def set_settings_dirty(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._settings_dirty:
        return
    ui._settings_dirty = value
    ui.settingsDirtyChanged.emit()


def set_mapping_dirty(ui, value: bool) -> None:
    value = bool(value)
    if not value:
        ui._mapping_legacy_only = False
    if value == ui._mapping_dirty:
        return
    ui._mapping_dirty = value
    ui.mappingDirtyChanged.emit()


def set_settings_save_busy(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._settings_save_busy:
        return
    ui._settings_save_busy = value
    ui.settingsSaveBusyChanged.emit()


def set_mapping_auto_save_retry_available(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._mapping_auto_save_retry_available:
        return
    ui._mapping_auto_save_retry_available = value
    ui.mappingAutoSaveRetryAvailableChanged.emit()


def bump_settings_revision(ui) -> None:
    ui._settings_revision += 1


def mark_settings_dirty(ui, page_index: int) -> None:
    ui._set_status_message("", page_index)
    ui._bump_settings_revision()
    ui._set_settings_dirty(True)


def has_unsaved_non_mapping_settings(ui) -> bool:
    saved_hotkey = ui._display_voice_hotkey()
    if (
        ui._voice_hotkeys[key_mapping.VoiceTriggerMode.HOLD]
        != saved_hotkey
    ):
        return True

    saved_program = voice_program_manager.normalize_voice_program_settings(
        ui._config.get("voice_program")
    )
    if (
        ui._voice_program_settings_dirty
        or ui._voice_program_settings != saved_program
    ):
        return True

    if 0 <= ui._selected_endpoint_index < len(ui._endpoint_values):
        selected_endpoint = ui._endpoint_values[
            ui._selected_endpoint_index
        ]
        if (
            selected_endpoint.name
            != str(ui._config.get("output_endpoint_name", ""))
            or selected_endpoint.host_api
            != str(ui._config.get("output_endpoint_host_api", ""))
        ):
            return True
    return False


def refresh_settings_dirty_state(ui) -> None:
    ui._set_settings_dirty(
        ui._mapping_dirty or ui._has_unsaved_non_mapping_settings()
    )


def save(
    ui,
    completion: Optional[Callable[[bool], None]] = None,
) -> bool:
    """Same validation as before (settings_ui.build_save_model);
    returns True only on an actual successful save, so
    saveAndLaunch() can gate the launch on it exactly like the
    previous Tk _save_and_launch() did.
    """

    def finish(result: bool) -> bool:
        if completion is not None:
            completion(bool(result))
        if ui._application_exit_waiting_for_save:
            if result:
                ui._begin_application_exit()
            else:
                ui._fail_application_exit(
                    "设置保存未完成，程序没有退出。"
                )
        return bool(result)

    if ui.configurationReadOnly:
        return finish(False)

    if ui._settings_save_busy:
        ui._set_error_message(
            "按键映射正在保存，请等待完成。",
            ui._BUTTONS_PAGE_INDEX,
        )
        return finish(False)

    if ui._voice_hotkey_busy:
        ui._set_error_message(
            "语音快捷键正在处理；完成后再保存设置。",
            ui._BUTTONS_PAGE_INDEX,
        )
        return finish(False)

    if _vb_cable_test_active_event.is_set():
        ui._set_error_message(
            "VB-CABLE 通道测试正在运行；测试结束后再保存设置。",
            ui._BUTTONS_PAGE_INDEX,
        )
        return finish(False)

    trigger_mode = key_mapping.VoiceTriggerMode.HOLD
    endpoint_display = (
        ui._endpoint_options[ui._selected_endpoint_index]
        if 0 <= ui._selected_endpoint_index < len(ui._endpoint_options)
        else ""
    )
    try:
        new_config, new_bindings = settings_ui.build_save_model(
            button_display_map=ui._model.to_display_map(),
            secondary_display_map=ui._model.to_secondary_display_map(),
            display_note_map=ui._model.to_display_note_map(),
            text_content_map=ui._model.to_text_content_map(),
            text_input_mode_map=ui._model.to_text_input_mode_map(),
            program_path_map=ui._model.to_program_path_map(),
            hotkey_text=(config.voice_hotkey_for_provider(ui._config, ui._voice_program_settings.get("provider"))
                         if ui._voice_hotkey_trigger() == "toggle" else ui._voice_hotkeys[trigger_mode]),
            trigger_mode=trigger_mode,
            endpoint_display_text=endpoint_display,
            base_config=ui._config,
            base_bindings=ui._bindings,
            selected_device_profile=ui._selected_device_id(),
            validate_voice_hotkeys=not ui.localVoiceSelected,
            voice_hotkeys={
                mode.value: (config.voice_hotkey_for_provider(ui._config, ui._voice_program_settings.get("provider"))
                             if ui._voice_hotkey_trigger() == "toggle" else ui._voice_hotkeys[mode])
                for mode in ui._TRIGGER_MODE_ORDER
            },
        )
    except settings_ui.SettingsValidationError as exc:
        button_name = (
            "话筒键"
            if exc.button_id == "mic"
            else remote_layout.BUTTON_DISPLAY_NAMES.get(
                exc.button_id, exc.button_id
            )
        )
        title = f"「{button_name}」映射无效" if button_name else "语音热键无效"
        ui._set_error_message(
            f"{title}：{exc.message}",
            ui._BUTTONS_PAGE_INDEX,
        )
        return finish(False)

    if ui.localVoiceSelected:
        # The inactive program's endpoint and hotkeys may not be loaded.
        new_config = {**ui._config, "selected_device_profile": new_config["selected_device_profile"]}
    else:
        new_config["voice_program"] = dict(ui._voice_program_settings)
        config.set_voice_hotkey_for_provider(
            new_config,
            ui._voice_program_settings.get("provider"),
            ui._voice_hotkeys[trigger_mode],
            trigger=ui._voice_hotkey_trigger(),
        )

    endpoint_name = new_config.get("output_endpoint_name", "")
    endpoint_host_api = new_config.get("output_endpoint_host_api", "")
    save_revision = ui._settings_revision

    def primary_voice_enabled(document: dict) -> bool:
        raw_bindings = document.get("bindings", {})
        if not isinstance(raw_bindings, dict):
            return False
        for raw_action in raw_bindings.values():
            if not isinstance(raw_action, dict):
                continue
            try:
                action = key_mapping.ButtonAction.from_dict(raw_action)
            except (KeyError, TypeError, ValueError):
                continue
            if key_mapping.is_voice_action(action):
                return True
        return False

    primary_bindings = new_bindings.get("bindings", {})
    voice_mapping_enabled = primary_voice_enabled(
        {"bindings": primary_bindings}
    )
    previous_voice_mapping_enabled = primary_voice_enabled(ui._bindings)
    endpoint_changed = (
        endpoint_name != ui._config.get("output_endpoint_name", "")
        or endpoint_host_api
        != ui._config.get("output_endpoint_host_api", "")
    )
    requires_preflight = bool(
        not voice_route.uses_local(new_config)
        and endpoint_name
        and voice_mapping_enabled
        and (endpoint_changed or not previous_voice_mapping_enabled)
    )

    def persist_candidate() -> bool:
        config_path = config.config_path(ui._config_root)
        bindings_path = config.key_bindings_path(ui._config_root)
        try:
            saved_config, saved_bindings = config.save_settings_pair_and_load(
                config_path,
                new_config,
                bindings_path,
                new_bindings,
            )
        except Exception as exc:  # noqa: BLE001 - a Qt slot must not escape
            ui._set_error_message(
                f"保存失败：{exc}",
                ui._BUTTONS_PAGE_INDEX,
            )
            return finish(False)

        previous_voice_mapping_ready = ui._get_voice_mapping_ready()
        ui._record_saved_output_change(saved_config)
        ui._config = saved_config
        ui._bindings = saved_bindings
        ui._bump_settings_revision()
        ui._replace_voice_program_settings(
            saved_config.get("voice_program")
        )
        ui._set_voice_program_settings_dirty(False)
        ui._removed_voice_bindings = (
            config.normalize_voice_product_boundary(
                ui._config,
                ui._bindings,
            )
        )
        if previous_voice_mapping_ready != ui._get_voice_mapping_ready():
            ui.voiceMappingReadyChanged.emit()
        for mode in ui._TRIGGER_MODE_ORDER:
            saved_text = ui._display_voice_hotkey()
            ui._set_voice_hotkey_text(mode, saved_text)
        ui._load_bindings_into_model()
        ui._set_settings_dirty(False)
        ui._set_mapping_dirty(False)
        ui._set_mapping_auto_save_retry_available(False)
        ui._set_error_message("", ui._BUTTONS_PAGE_INDEX)
        ui._set_status_message(
            (
                "按键映射已自动保存。"
                if ui._mapping_auto_save_running
                else "已保存。"
            )
            + "按键映射和语音触发将在下一次按键时应用；"
            "连接或输出设置需重启遥控器服务。",
            ui._BUTTONS_PAGE_INDEX,
        )
        return finish(True)

    if not requires_preflight:
        return persist_candidate()

    ui._set_settings_save_busy(True)
    ui._set_error_message("", ui._BUTTONS_PAGE_INDEX)
    ui._set_status_message(
        "正在检查语音输出端点…",
        ui._BUTTONS_PAGE_INDEX,
    )
    settled = False
    settled_result = False

    def after_preflight(ok: bool, message: str) -> None:
        nonlocal settled, settled_result
        ui._set_settings_save_busy(False)
        if not ok:
            ui._set_status_message("", ui._BUTTONS_PAGE_INDEX)
            ui._set_error_message(
                "保存失败："
                + (message or "所选语音输出设备无法实际打开。"),
                ui._BUTTONS_PAGE_INDEX,
            )
            settled_result = finish(False)
        elif ui._settings_revision != save_revision:
            ui._set_status_message("", ui._BUTTONS_PAGE_INDEX)
            ui._set_settings_dirty(True)
            ui._set_error_message(
                "保存期间设置又发生了变化；为避免覆盖新修改，请重新保存。",
                ui._BUTTONS_PAGE_INDEX,
            )
            settled_result = finish(False)
        else:
            settled_result = persist_candidate()
        settled = True
        ui._schedule_application_exit_poll()

    accepted = ui._request_endpoint_preflight(
        str(endpoint_name),
        str(endpoint_host_api),
        after_preflight,
    )
    return settled_result if settled else accepted


def save_settings(ui) -> bool:
    if (
        ui._get_bridge_launch_busy()
        or ui._endpoint_preflight_busy
        or _driver_action_active_event.is_set()
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        ui._set_error_message(
            "当前有其它操作正在进行；完成后再保存按键映射。",
            ui._BUTTONS_PAGE_INDEX,
        )
        return False
    return ui._save()


def restore_defaults(ui) -> None:
    """Resets every widget's DISPLAYED value to the defaults - never
    writes to config.json/key_bindings.json itself (XRBM-030 RETRY 1
    blocker 4: this must never look/claim to be persisted). The
    status message says so explicitly, so a user who restores
    defaults and then simply closes the window without saving is
    not misled into thinking anything was written to disk.
    """

    if ui.configurationReadOnly or ui._voice_hotkey_busy:
        return

    defaults = settings_ui.default_display_state(ui._selected_device_id())
    ui._model.load_display_map(
        defaults.button_display_map,
        defaults.secondary_display_map,
        {},
    )
    ui._set_voice_hotkey_text(
        key_mapping.VoiceTriggerMode.HOLD,
        defaults.voice_hotkeys[key_mapping.VoiceTriggerMode.HOLD.value]
    )
    ui._replace_voice_program_settings({})
    ui._set_voice_program_settings_dirty(True)
    ui._mark_mapping_dirty()
    ui._set_error_message("", ui._BUTTONS_PAGE_INDEX)
    ui._set_status_message(
        "已恢复默认显示，尚未保存。",
        ui._BUTTONS_PAGE_INDEX,
    )
