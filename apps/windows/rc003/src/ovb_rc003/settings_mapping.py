"""Manage mapping actions, presets and automatic persistence."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import (
    action_executor,
    audio_output,
    config,
    device_catalog,
    hotkey,
    key_mapping,
    mapping_presets,
    remote_layout,
    resources,
    settings_ui,
)
from .settings_operations import _driver_action_active_event, _vb_cable_test_active_event


# Only the physical microphone button can own RC003 audio. Other buttons use
# ordinary actions; secondary gestures are ordinary actions for every button.
_ORDINARY_PRIMARY_ACTION_OPTIONS: List[str] = list(
    dict.fromkeys(
        settings_ui._PRESET_KEY_COMBOS
    )
)
_MIC_PRIMARY_ACTION_OPTIONS: List[str] = list(
    dict.fromkeys(
        settings_ui._PRIMARY_VOICE_DISPLAYS + tuple(_ORDINARY_PRIMARY_ACTION_OPTIONS)
    )
)
_SECONDARY_ACTION_OPTIONS: List[str] = list(
    dict.fromkeys(
        (settings_ui.SECONDARY_UNCONFIGURED_DISPLAY,)
        + tuple(
            option
            for option in settings_ui._PRESET_KEY_COMBOS
            if option != "禁用"
        )
    )
)


def initialize(ui) -> None:
    from PySide6.QtCore import QTimer

    ui._mapping_preset_rows: List[dict] = []
    ui._mapping_applied_overrides: Dict[str, str] = {}
    ui._mapping_auto_save_scheduled = False
    ui._mapping_auto_save_running = False
    ui._mapping_auto_save_retry_available = False
    ui._mapping_auto_save_timer = QTimer(ui)
    ui._mapping_auto_save_timer.setSingleShot(True)
    ui._mapping_auto_save_timer.timeout.connect(
        ui._run_mapping_auto_save
    )


def load_bindings_into_model(ui) -> None:
    profile = ui._selected_device_id()
    ui._model.set_profile(profile)
    if ui._selected_button_id not in remote_layout.button_order(profile):
        ui._selected_button_id = "ok"
        ui.selectedButtonIdChanged.emit()
    bindings = ui._bindings.get("bindings", {})
    display_map: Dict[str, str] = {}
    secondary_display_map: Dict[str, Dict[str, str]] = {}
    text_content_map: Dict[str, Dict[str, str]] = {}
    text_input_mode_map: Dict[str, Dict[str, str]] = {}
    program_path_map: Dict[str, Dict[str, str]] = {}
    raw_display_notes = ui._bindings.get("display_notes", {})
    display_note_map = (
        raw_display_notes if isinstance(raw_display_notes, dict) else {}
    )
    for button_id in remote_layout.button_order(profile):
        if button_id in ui._removed_voice_bindings:
            display_map[button_id] = settings_ui._REMOVED_VOICE_DISPLAY
            secondary_display_map[button_id] = {}
            continue
        action_dict = bindings.get(button_id)
        if action_dict is not None:
            try:
                action = key_mapping.ButtonAction.from_dict(action_dict)
                display_map[button_id] = settings_ui._action_to_display(action)
                if action.kind in key_mapping.TEXT_INPUT_MODES:
                    text_content_map.setdefault(button_id, {})["single_click"] = action.text
                    text_input_mode_map.setdefault(button_id, {})["single_click"] = (
                        key_mapping.TEXT_INPUT_MODES[action.kind]
                    )
                if action.kind == key_mapping.ActionKind.OPEN_PROGRAM:
                    program_path_map.setdefault(button_id, {})["single_click"] = action.program_path
            except (KeyError, TypeError, ValueError):
                display_map[button_id] = settings_ui.UNRECOGNIZED_ACTION_DISPLAY
        else:
            display_map[button_id] = ""
        secondary_display_map[button_id] = {}
        raw_secondary = ui._bindings.get("secondary_bindings", {}).get(
            button_id, {}
        )
        if isinstance(raw_secondary, dict):
            for trigger_name in (
                key_mapping.ButtonTrigger.DOUBLE_CLICK.value,
                key_mapping.ButtonTrigger.LONG_PRESS.value,
            ):
                action_dict = raw_secondary.get(trigger_name)
                if not isinstance(action_dict, dict):
                    continue
                try:
                    action = key_mapping.ButtonAction.from_dict(action_dict)
                except (KeyError, TypeError, ValueError):
                    secondary_display_map[button_id][trigger_name] = (
                        settings_ui.UNRECOGNIZED_ACTION_DISPLAY
                    )
                    continue
                secondary_display_map[button_id][trigger_name] = (
                    settings_ui._action_to_display(action)
                )
                if action.kind in key_mapping.TEXT_INPUT_MODES:
                    text_content_map.setdefault(button_id, {})[trigger_name] = action.text
                    text_input_mode_map.setdefault(button_id, {})[trigger_name] = (
                        key_mapping.TEXT_INPUT_MODES[action.kind]
                    )
                if action.kind == key_mapping.ActionKind.OPEN_PROGRAM:
                    program_path_map.setdefault(button_id, {})[trigger_name] = action.program_path
    ui._model.load_display_map(
        display_map,
        secondary_display_map,
        display_note_map,
        text_content_map,
        program_path_map,
        text_input_mode_map,
    )
    ui._model.set_selected_button(ui._selected_button_id)


def mark_mapping_dirty(ui) -> None:
    ui._mapping_legacy_only = False
    ui._set_status_message("", ui._BUTTONS_PAGE_INDEX)
    ui._bump_settings_revision()
    ui._set_mapping_dirty(True)
    ui._set_settings_dirty(True)


def queue_mapping_auto_save(ui, delay_ms: int = 0) -> None:
    if ui.configurationReadOnly:
        return
    ui._set_mapping_auto_save_retry_available(False)
    if ui._mapping_auto_save_scheduled or ui._mapping_auto_save_running:
        return
    ui._mapping_auto_save_scheduled = True
    ui._mapping_auto_save_timer.start(max(0, int(delay_ms)))


def on_mapping_edited(ui) -> None:
    if ui.configurationReadOnly:
        ui._load_bindings_into_model()
        return
    ui._mark_mapping_dirty()
    ui._set_error_message("", ui._BUTTONS_PAGE_INDEX)
    ui._set_status_message(
        "正在自动保存按键映射…",
        ui._BUTTONS_PAGE_INDEX,
    )
    ui._queue_mapping_auto_save()


def mapping_auto_save_temporarily_blocked(ui) -> bool:
    return bool(
        ui._settings_save_busy
        or ui._voice_hotkey_busy
        or _vb_cable_test_active_event.is_set()
        or ui._get_bridge_launch_busy()
        or ui._endpoint_preflight_busy
        or _driver_action_active_event.is_set()
    )


def mapping_save_status_suffix(ui) -> str:
    if not ui._mapping_dirty:
        return ""
    if ui._mapping_auto_save_retry_available:
        return "；按键映射自动保存失败，请重试。"
    return "；按键映射正在自动保存。"


def run_mapping_auto_save(ui) -> None:
    ui._mapping_auto_save_scheduled = False
    if not ui._mapping_dirty:
        ui._set_mapping_auto_save_retry_available(False)
        return
    if (
        ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
        or ui._save_then_exit_requested
    ):
        return
    if ui._mapping_auto_save_temporarily_blocked():
        ui._queue_mapping_auto_save(150)
        return

    attempt_revision = ui._settings_revision
    ui._mapping_auto_save_running = True
    completion_called = False

    def finish(saved: bool) -> None:
        nonlocal completion_called
        if completion_called:
            return
        completion_called = True
        ui._mapping_auto_save_running = False
        if saved:
            ui._set_mapping_auto_save_retry_available(False)
            return
        if ui._settings_revision != attempt_revision:
            ui._queue_mapping_auto_save()
            return
        ui._set_mapping_auto_save_retry_available(True)

    accepted = ui._save_mapping(completion=finish)
    if not accepted and not completion_called and not ui._settings_save_busy:
        finish(False)


def save_mapping(
    ui,
    completion: Optional[Callable[[bool], None]] = None,
    *, replacement: Optional[dict] = None,
) -> bool:
    """Persist the button-page model without adopting other page drafts."""

    def finish(result: bool) -> bool:
        if completion is not None:
            completion(bool(result))
        return bool(result)

    if ui.configurationReadOnly:
        return finish(False)

    new_bindings = replacement
    if new_bindings is None:
        saved_voice_hotkeys = ui._config.get("voice_hotkeys", {})
        saved_hotkey = str(
            saved_voice_hotkeys.get(
                key_mapping.VoiceTriggerMode.HOLD.value,
                ui._config.get("voice_hotkey", ""),
            )
        )
        saved_endpoint_name = str(
            ui._config.get("output_endpoint_name", "")
        )
        saved_endpoint_host_api = str(
            ui._config.get("output_endpoint_host_api", "")
        )
        saved_endpoint_display = (
            settings_ui._endpoint_display(
                audio_output.AudioEndpoint(
                    name=saved_endpoint_name,
                    host_api=saved_endpoint_host_api,
                )
            )
            if saved_endpoint_name
            else ""
        )
        try:
            _, new_bindings = settings_ui.build_save_model(
                button_display_map=ui._model.to_display_map(),
                secondary_display_map=ui._model.to_secondary_display_map(),
                display_note_map=ui._model.to_display_note_map(),
                text_content_map=ui._model.to_text_content_map(),
                text_input_mode_map=ui._model.to_text_input_mode_map(),
                program_path_map=ui._model.to_program_path_map(),
                hotkey_text=saved_hotkey,
                trigger_mode=key_mapping.VoiceTriggerMode.HOLD,
                endpoint_display_text=saved_endpoint_display,
                base_config=ui._config,
                base_bindings=ui._bindings,
                selected_device_profile=str(
                    ui._config.get(
                        "selected_device_profile",
                        device_catalog.RC003_ID,
                    )
                ),
                voice_hotkeys={
                    key_mapping.VoiceTriggerMode.HOLD.value: saved_hotkey
                },
                validate_voice_hotkeys=False,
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

    config_path = config.config_path(ui._config_root)
    bindings_path = config.key_bindings_path(ui._config_root)
    try:
        saved_config, saved_bindings = config.save_settings_pair_and_load(
            config_path,
            dict(ui._config),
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
    ui._config = saved_config
    ui._bindings = saved_bindings
    ui._bump_settings_revision()
    ui._removed_voice_bindings = config.normalize_voice_product_boundary(
        ui._config,
        ui._bindings,
    )
    if previous_voice_mapping_ready != ui._get_voice_mapping_ready():
        ui.voiceMappingReadyChanged.emit()
    ui._load_bindings_into_model()
    ui._set_mapping_dirty(False)
    unsaved_other_settings = ui._has_unsaved_non_mapping_settings()
    ui._refresh_settings_dirty_state()
    ui._set_mapping_auto_save_retry_available(False)
    status = "按键映射已自动保存。"
    if unsaved_other_settings:
        status += "其它设置仍未保存。"
    else:
        status += "将在下一次按键时应用。"
    ui._set_status_message(status, ui._BUTTONS_PAGE_INDEX)
    return finish(True)


def get_primary_action_options() -> List[str]:
    return list(_ORDINARY_PRIMARY_ACTION_OPTIONS)


def _mapping_options_available_now(ui, options: List[str]) -> List[str]:
    if ui._available_mapping_app_labels is None:
        available = set()
        for option in dict(settings_ui.ACTION_OPTION_GROUPS)["启动应用"]:
            action = settings_ui._display_to_action(option)
            if (action.kind == key_mapping.ActionKind.OPEN_PROGRAM
                    or action_executor.resolve_application_command(action) is not None):
                available.add(option)
        ui._available_mapping_app_labels = available
    return [
        option for option in options
        if settings_ui.ACTION_OPTION_GROUP_BY_LABEL.get(option) != "启动应用"
        or option in ui._available_mapping_app_labels
    ]


def primary_action_options_for(ui, button_id: str) -> List[str]:
    if not button_id:
        return list(_ORDINARY_PRIMARY_ACTION_OPTIONS)
    if button_id == "mic":
        return _mapping_options_available_now(ui, _MIC_PRIMARY_ACTION_OPTIONS)
    return _mapping_options_available_now(ui, _ORDINARY_PRIMARY_ACTION_OPTIONS)


def action_option_group_title(option: str) -> str:
    return settings_ui.ACTION_OPTION_GROUP_BY_LABEL.get(option, "")


def action_option_starts_group(option: str) -> bool:
    return option in settings_ui.ACTION_OPTION_GROUP_STARTS


def format_action_text(text: str) -> str:
    return settings_ui.format_action_text(text)


def program_path_from_file_url(value: str) -> str:
    from PySide6.QtCore import QUrl

    url = QUrl(value)
    return url.toLocalFile() if url.isLocalFile() else ""


def format_hotkey_text(text: str) -> str:
    return hotkey.format_hotkey_text(text)


def normalize_mapping_hotkey_text(text: str) -> object:
    try:
        normalized = settings_ui.normalize_mapping_hotkey_text(text)
    except hotkey.HotkeyParseError as exc:
        return {"ok": False, "text": "", "message": str(exc)}
    return {"ok": True, "text": normalized, "message": ""}


def button_action_validation_message(
    ui,
    button_id: str,
    trigger: str,
    text: str,
    text_content: Optional[str] = None,
    program_path: Optional[str] = None,
    text_input_mode: Optional[str] = None,
) -> str:
    return settings_ui.button_action_validation_message(
        button_id,
        trigger,
        text,
        base_bindings=ui._bindings,
        text_content=text_content,
        program_path=program_path,
        text_input_mode=text_input_mode,
    )


def get_secondary_action_options() -> List[str]:
    return list(_SECONDARY_ACTION_OPTIONS)


def secondary_action_options_for(ui, button_id: str) -> List[str]:
    if not button_id:
        return list(_SECONDARY_ACTION_OPTIONS)
    return _mapping_options_available_now(ui, _SECONDARY_ACTION_OPTIONS)


def long_press_action_options_for(ui, button_id: str) -> List[str]:
    return ui.secondaryActionOptionsFor(button_id) + list(settings_ui.LONG_PRESS_ACTION_LABELS.values())


def get_photo_source(ui) -> str:
    from PySide6.QtCore import QUrl

    photo_path = resources.find_remote_photo(ui._selected_device_id())
    if photo_path is None:
        return ""
    return QUrl.fromLocalFile(str(photo_path)).toString()


def get_photo_available(ui) -> bool:
    return resources.find_remote_photo(ui._selected_device_id()) is not None


def retry_mapping_auto_save(ui) -> bool:
    if not ui._mapping_dirty:
        ui._set_mapping_auto_save_retry_available(False)
        return True
    if (
        ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        return False
    ui._set_error_message("", ui._BUTTONS_PAGE_INDEX)
    ui._set_status_message(
        "正在重新保存按键映射…",
        ui._BUTTONS_PAGE_INDEX,
    )
    ui._queue_mapping_auto_save()
    return True


def restore_mapping_defaults(ui) -> None:
    """Reset only the button-page values without touching voice setup."""

    if ui.configurationReadOnly:
        return
    defaults = settings_ui.default_display_state(ui._selected_device_id())
    ui._model.load_display_map(
        defaults.button_display_map,
        defaults.secondary_display_map,
        {},
    )
    ui._mark_mapping_dirty()
    ui._set_mapping_auto_save_retry_available(False)
    ui._set_error_message("", ui._BUTTONS_PAGE_INDEX)
    ui._set_status_message(
        "已恢复内置默认，正在自动保存按键映射…",
        ui._BUTTONS_PAGE_INDEX,
    )
    ui._queue_mapping_auto_save()


def refresh_mapping_presets(ui) -> None:
    profile = ui._selected_device_id()
    remote_key = ui.activeRemoteKey
    store = mapping_presets.PresetStore(ui._config_root)
    if ui.configurationReadOnly:
        ui._mapping_preset_rows = [
            {"id": entry["id"], "name": f'{entry["name"]}（{device_catalog.profile_for(entry["profile"]).display_name}）',
             "automatic": False, "applied": False, "problem": entry.get("problem", "")}
            for entry in store.load()
        ]
    else:
        entries = store.view(ui._bindings, profile, remote_key=remote_key,
            applied_override=ui._mapping_applied_overrides.get(remote_key or profile))
        ui._mapping_preset_rows = [
            {key: entry.get(key, "") for key in ("id", "name", "automatic", "applied", "problem")}
            for entry in entries
        ]
    ui.mappingPresetsChanged.emit()


def mapping_preset_action(ui, operation: str, identity: str, text: str) -> dict:
    from PySide6.QtCore import QUrl

    """Modal UI operations use stable ids, never mutable row indices."""
    try:
        if ui.configurationReadOnly and (operation not in {"refresh", "export"}
                or (operation == "export" and identity == mapping_presets.AUTO_ID)):
            raise config.ConfigReadOnlyError(ui._configuration_error)
        read_only_operation = operation == "refresh" or (
            operation == "export" and identity != mapping_presets.AUTO_ID
        )
        if ui._application_exit_requested or (not read_only_operation and (
            ui._mapping_auto_save_temporarily_blocked() or ui._remote_selection_busy
            or ui._get_input_capture_in_use()
        )):
            raise ValueError("正在处理设置或输入，请完成后重试。")
        store = mapping_presets.PresetStore(ui._config_root)
        profile = ui._selected_device_id()
        message = ""
        if operation == "refresh":
            pass
        elif operation == "import":
            url = QUrl(text)
            if not url.isLocalFile():
                raise ValueError("请选择本地 JSON 配置文件。")
            identity = store.import_file(Path(url.toLocalFile()), profile)
            message = "配置已导入；点击“应用配置”后才会生效。"
        else:
            if identity == mapping_presets.AUTO_ID:
                if operation in ("rename", "delete"):
                    raise ValueError("自动保存项代表当前按键设置，不能重命名或删除。")
                if ui._mapping_dirty:
                    raise ValueError("当前映射尚未保存，请先完成自动保存或重试保存。")
                entry = {"id": mapping_presets.AUTO_ID, "name": mapping_presets.AUTO_NAME,
                         "profile": profile,
                         "mapping": mapping_presets.snapshot(ui._bindings, profile)}
            else:
                entry = store.get(identity)
            if entry["profile"] != profile and not (operation == "export" and ui.configurationReadOnly):
                raise ValueError("所选配置与当前遥控器型号不符，请重新打开面板。")
            if operation in ("copy", "apply", "export") and entry.get("problem"):
                raise ValueError(entry["problem"])
            if operation == "copy":
                identity = store.create(text, profile, entry["mapping"])
                message = "配置已复制。"
            elif operation == "rename":
                store.rename(identity, text)
                message = "配置已重命名。"
            elif operation == "delete":
                store.delete(identity)
                identity = ""
                message = "保存的配置已删除，当前按键设置不变。"
            elif operation == "apply":
                if ui._mapping_dirty and not ui._mapping_legacy_only:
                    raise ValueError("当前映射尚未保存，请先完成自动保存或重试保存。")
                bindings = mapping_presets.apply_to(ui._bindings, entry, profile)
                ui._set_error_message("", ui._BUTTONS_PAGE_INDEX)
                if not ui._save_mapping(replacement=bindings):
                    detail = ui._page_feedback[ui._BUTTONS_PAGE_INDEX].error
                    raise ValueError(detail or "未能确认配置保存成功，请重试。")
                message = "配置已应用；正在按住的按键结束后生效。"
                remote_key = ui.activeRemoteKey
                marker_owner = remote_key or profile
                try:
                    store.mark_applied(profile, identity, remote_key=remote_key)
                    ui._mapping_applied_overrides.pop(marker_owner, None)
                except Exception:
                    # Applying the mapping already succeeded. A separate marker failure
                    # must not misreport it as an unapplied configuration.
                    ui._mapping_applied_overrides[marker_owner] = identity
                    message += " 应用标记未能保存，重启后可能无法保留加粗提示。"
            elif operation == "export":
                url = QUrl(text)
                if not url.isLocalFile():
                    raise ValueError("请选择本地 JSON 保存位置。")
                store.export_entry(entry, Path(url.toLocalFile()))
                message = "配置已导出。"
            else:
                raise ValueError("不支持的配置操作。")
        try:
            ui._refresh_mapping_presets()
        except Exception:
            if operation == "refresh":
                raise
            # The operation has already committed. Do not invite the user
            # to repeat an import/copy because a later list read failed.
            return {"ok": True, "id": identity,
                    "message": message + " 列表未能刷新，请重新打开面板查看。"}
        if not identity:
            rows = ui._mapping_preset_rows
            identity = next((row["id"] for row in rows if row["applied"]), rows[0]["id"] if rows else "")
        return {"ok": True, "id": identity, "message": message}
    except Exception as exc:  # Qt slots must preserve UI state on bad files or disk errors.
        if operation == "refresh" and ui._mapping_preset_rows:
            ui._mapping_preset_rows = []
            ui.mappingPresetsChanged.emit()
        # Imported values can appear in parser errors; keep the modal usable.
        detail = str(exc)
        message = detail if len(detail) <= 240 else detail[:240] + "…"
        return {"ok": False, "id": identity, "message": message,
                "retryName": isinstance(exc, mapping_presets.PresetNameError)}


def select_button(ui, button_id: str) -> None:
    if button_id == ui._selected_button_id:
        return
    ui._model.set_selected_button(button_id)
    ui._selected_button_id = ui._model.selected_button_id()
    ui.selectedButtonIdChanged.emit()
