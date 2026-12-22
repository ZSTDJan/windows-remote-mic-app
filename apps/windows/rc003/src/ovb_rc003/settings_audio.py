"""Discover, verify and persist the selected audio output."""

from __future__ import annotations

from typing import Callable, List, Optional

from . import audio_output, config, settings_ui, shell_targets, windows_diagnostics
from .settings_operations import (
    _AnyEvent,
    _driver_action_active_event,
    _vb_cable_test_active_event,
)


def initialize_preflight(ui) -> None:
    ui._endpoint_preflight_busy = False
    ui._endpoint_preflight_token = 0
    ui._endpoint_preflight_completion = None
    ui._endpointPreflightReady.connect(
        ui._on_endpoint_preflight_ready
    )


def initialize_endpoints(ui) -> None:
    ui._endpoint_options: List[str] = []
    ui._endpoint_values: List[audio_output.AudioEndpoint] = []
    ui._recommended_endpoint_index = -1
    ui._selected_endpoint_index = -1
    ui._endpoint_options_refresh_running = False
    ui._endpoint_options_refresh_pending = False
    ui._endpointOptionsRefreshReady.connect(
        ui._on_endpoint_options_refresh_ready
    )


def endpoint_options_payload(config_snapshot: dict) -> dict:
    try:
        endpoints = audio_output.enumerate_output_endpoints()
        endpoints = sorted(
            endpoints,
            key=lambda endpoint: (
                audio_output.output_host_api_rank(endpoint.host_api),
                endpoint.name.casefold(),
            ),
        )
        options = [settings_ui._endpoint_display(e) for e in endpoints]
    except audio_output.AudioOutputUnavailableError:
        endpoints = []
        options = []

    endpoint_values = list(endpoints)

    recommended_display = ""
    recommendation_candidates = [
        endpoint
        for endpoint in endpoints
        if audio_output.is_cable_input_endpoint(endpoint.name)
        and endpoint.host_api
        in ("Windows WASAPI", "Windows DirectSound")
    ]
    try:
        recommended_endpoint = audio_output.select_preferred_output_endpoint(
            recommendation_candidates
        )
    except audio_output.AudioOutputUnavailableError:
        pass
    else:
        recommended_display = settings_ui._endpoint_display(
            recommended_endpoint
        )

    saved_name = config_snapshot.get("output_endpoint_name", "")
    saved_host_api = config_snapshot.get("output_endpoint_host_api", "")
    saved_display = ""
    migrated_display = ""
    migration_message = ""
    if saved_name:
        saved_display = settings_ui._endpoint_display(
            audio_output.AudioEndpoint(
                name=saved_name,
                host_api=saved_host_api,
            )
        )
    if (
        saved_display
        and audio_output.is_supported_output_host_api(saved_host_api)
        and saved_display not in options
    ):
        # The previously-saved device is no longer enumerated (e.g.
        # unplugged) - still show it as a selectable-but-absent
        # option rather than silently discarding the user's saved
        # choice, matching build_save_model()/_parse_endpoint_display()
        # round-tripping whatever text is present at save time.
        options = [saved_display] + options
        endpoint_values = [
            audio_output.AudioEndpoint(
                name=saved_name,
                host_api=saved_host_api,
            )
        ] + endpoint_values

    if saved_name and not audio_output.is_supported_output_host_api(
        saved_host_api
    ):
        cable_matches = [
            endpoint
            for endpoint in endpoints
            if audio_output.is_cable_input_endpoint(endpoint.name)
        ]
        try:
            migrated_endpoint = audio_output.select_preferred_output_endpoint(
                cable_matches
            )
        except audio_output.AudioOutputUnavailableError:
            pass
        else:
            migrated_display = settings_ui._endpoint_display(
                migrated_endpoint
            )
            migration_message = (
                "旧的 Windows WDM-KS 语音端点不可用于当前播放方式；"
                f"已为本次设置预选 {migrated_display}。请重新选择该端点以自动保存。"
            )

    recommended_index = (
        options.index(recommended_display)
        if recommended_display in options
        else -1
    )
    selected_display = migrated_display or saved_display
    selected_index = (
        options.index(selected_display) if selected_display in options else -1
    )
    return {
        "options": options,
        "values": endpoint_values,
        "recommended_index": recommended_index,
        "selected_index": selected_index,
        "migration_message": migration_message,
    }


def apply_endpoint_options_payload(ui, payload: dict) -> None:
    options = list(payload["options"])
    values = list(payload["values"])
    recommended_index = int(payload["recommended_index"])
    selected_index = int(payload["selected_index"])
    options_changed = options != ui._endpoint_options
    recommended_changed = (
        recommended_index != ui._recommended_endpoint_index
    )
    selected_changed = selected_index != ui._selected_endpoint_index
    ui._endpoint_options = options
    ui._endpoint_values = values
    ui._recommended_endpoint_index = recommended_index
    ui._selected_endpoint_index = selected_index
    if options_changed:
        ui.endpointOptionsChanged.emit()
    if recommended_changed:
        ui.recommendedEndpointIndexChanged.emit()
    # Replacing the QML ComboBox model resets its currentIndex. Restore
    # the saved selection even when its numeric index (including -1)
    # stayed the same; the first item is not a fallback selection.
    if options_changed or selected_changed:
        ui.selectedEndpointIndexChanged.emit()
    migration_message = str(payload.get("migration_message", ""))
    if migration_message:
        ui._mark_settings_dirty(ui._VOICE_PAGE_INDEX)
        ui._set_status_message(
            migration_message,
            ui._VOICE_PAGE_INDEX,
        )
    elif ui._settings_dirty:
        ui._refresh_settings_dirty_state()


def _refresh_endpoint_options(ui) -> None:
    ui._apply_endpoint_options_payload(
        ui._endpoint_options_payload(dict(ui._config))
    )


def request_endpoint_options_refresh(ui) -> None:
    if ui._endpoint_options_refresh_running:
        ui._endpoint_options_refresh_pending = True
        return
    config_snapshot = dict(ui._config)
    ui._endpoint_options_refresh_running = True

    def run() -> None:
        payload = ui._endpoint_options_payload(config_snapshot)
        ui._emit_background_result(
            ui._endpointOptionsRefreshReady,
            (config_snapshot, payload),
        )

    try:
        ui._start_background_task(run, "audio-endpoint-refresh")
    except Exception:
        ui._endpoint_options_refresh_running = False


def on_endpoint_options_refresh_ready(ui, result: object) -> None:
    from PySide6.QtCore import QTimer

    if ui._background_shutdown_event.is_set():
        return
    ui._endpoint_options_refresh_running = False
    config_snapshot, payload = result
    tracked_keys = (
        "output_endpoint_name",
        "output_endpoint_host_api",
        "_remote_settings_owner",
    )
    stale = any(
        config_snapshot.get(key) != ui._config.get(key)
        for key in tracked_keys
    )
    if not stale:
        ui._apply_endpoint_options_payload(payload)
    refresh_again = ui._endpoint_options_refresh_pending or stale
    ui._endpoint_options_refresh_pending = False
    if refresh_again:
        QTimer.singleShot(0, ui._request_endpoint_options_refresh)


def record_saved_output_change(ui, saved_config: dict) -> None:
    """Keep the existing restart action available until the service stops."""
    if ui._bridge_running and not ui._output_endpoint_restart_required and any(
        saved_config.get(key, "") != ui._config.get(key, "")
        for key in ("output_endpoint_name", "output_endpoint_host_api")
    ):
        ui._output_endpoint_restart_required = True
        ui._set_bridge_restart_recommended(True)
        ui.outputEndpointRestartRequiredChanged.emit()


def _set_endpoint_preflight_busy(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._endpoint_preflight_busy:
        return
    ui._endpoint_preflight_busy = value
    ui.endpointPreflightBusyChanged.emit()


def request_endpoint_preflight(
    ui,
    endpoint_name: str,
    endpoint_host_api: str,
    completion: Callable[[bool, str], None],
) -> bool:
    if ui._endpoint_preflight_busy:
        completion(False, "另一个输出端点正在检查，请稍后重试。")
        return False
    ui._endpoint_preflight_token += 1
    token = ui._endpoint_preflight_token
    ui._endpoint_preflight_completion = completion
    _set_endpoint_preflight_busy(ui, True)

    def run() -> None:
        try:
            windows_diagnostics.preflight_output_endpoint_isolated(
                endpoint_name,
                endpoint_host_api,
                cancel_event=_AnyEvent(
                    ui._background_shutdown_event,
                    ui._application_exit_intent,
                ),
            )
        except windows_diagnostics.OutputEndpointPreflightTimeoutError:
            result = (False, windows_diagnostics.OUTPUT_ENDPOINT_TIMEOUT_MESSAGE)
        except audio_output.AudioOutputUnavailableError:
            result = (False, "所选语音输出设备无法实际打开。")
        except Exception:  # noqa: BLE001 - keep UI text sanitized
            result = (False, "输出端点检查失败，请稍后重试。")
        else:
            result = (True, "")
        ui._emit_background_result(
            ui._endpointPreflightReady,
            (token, result),
        )

    try:
        ui._start_background_task(run, "audio-endpoint-preflight")
    except Exception:
        ui._endpoint_preflight_completion = None
        _set_endpoint_preflight_busy(ui, False)
        completion(False, "无法启动输出端点检查。")
        return False
    return True


def on_endpoint_preflight_ready(ui, result: object) -> None:
    if ui._background_shutdown_event.is_set():
        return
    token, payload = result
    if token != ui._endpoint_preflight_token:
        return
    completion = ui._endpoint_preflight_completion
    ui._endpoint_preflight_completion = None
    _set_endpoint_preflight_busy(ui, False)
    if completion is not None:
        ok, message = payload
        completion(bool(ok), str(message))
    ui._schedule_application_exit_poll()


def get_endpoint_options(ui) -> List[str]:
    return list(ui._endpoint_options)


def set_selected_endpoint_index(ui, value: int) -> None:
    if value != ui._selected_endpoint_index:
        ui.selectAndPersistOutputEndpointIndex(value)


def open_microphone_privacy_settings(ui) -> None:
    ui._report_external_target(
        shell_targets.open_external_target(
            shell_targets.MICROPHONE_PRIVACY_SETTINGS_URI
        ),
        ui._VOICE_PAGE_INDEX,
    )


def open_sound_settings(ui) -> None:
    ui._report_external_target(
        shell_targets.open_external_target(shell_targets.SOUND_SETTINGS_URI),
        ui._VOICE_PAGE_INDEX,
    )


def select_and_persist_output_endpoint(
    ui,
    name: str,
    host_api: str,
    completion: Optional[Callable[[bool, str], None]] = None,
    *,
    allow_driver_action: bool = False,
) -> bool:
    if ui.configurationReadOnly:
        if completion is not None:
            completion(False, ui._configuration_error)
        return False
    if (
        _vb_cable_test_active_event.is_set()
        or ui._xiaomi_driver_busy
        or ui._voice_hotkey_busy
        or ui._settings_save_busy
        or ui._get_bridge_launch_busy()
        or (
            _driver_action_active_event.is_set()
            and not allow_driver_action
        )
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
    ):
        if completion is not None:
            completion(False, "当前有其它操作正在进行。")
        return False

    current = (
        str(ui._config.get("output_endpoint_name", "")),
        str(ui._config.get("output_endpoint_host_api", "")),
    )
    requested = (str(name), str(host_api))
    settled = False
    settled_result = False

    def finish(ok: bool, message: str) -> None:
        nonlocal settled, settled_result
        if (
            ui._application_exit_requested
            or ui._application_exit_confirmed
            or ui._application_exit_intent.is_set()
        ):
            ok = False
            message = "程序正在退出，未保存输出端点。"
        if ok and requested != current:
            new_config = dict(ui._config)
            new_config["output_endpoint_name"] = requested[0]
            new_config["output_endpoint_host_api"] = requested[1]
            try:
                saved_config = config.save_config_and_load(
                    config.config_path(ui._config_root), new_config
                )
            except Exception:  # noqa: BLE001 - keep UI text sanitized
                ok = False
                message = "输出端点设置无法写入。"
            else:
                ui._record_saved_output_change(saved_config)
                ui._config = saved_config
                ui._bump_settings_revision()
                ui._request_endpoint_options_refresh()
                ui.outputEndpointPersisted.emit()
        settled = True
        settled_result = bool(ok)
        if completion is not None:
            completion(bool(ok), str(message))

    accepted = ui._request_endpoint_preflight(
        requested[0], requested[1], finish
    )
    return settled_result if settled else accepted


def request_select_and_persist_output_endpoint(ui, name: str, host_api: str) -> bool:
    """Queue an isolated endpoint preflight and persist on success."""

    return ui._select_and_persist_output_endpoint(name, host_api)


def select_and_persist_output_endpoint_index(ui, index: int) -> bool:
    if not 0 <= index < len(ui._endpoint_values):
        ui._set_error_message(
            "输出端点保存失败：所选端点已经不可用。",
            ui._VOICE_PAGE_INDEX,
        )
        ui.selectedEndpointIndexChanged.emit()
        return False

    endpoint = ui._endpoint_values[index]
    ui._set_error_message("", ui._VOICE_PAGE_INDEX)
    ui._set_status_message(
        "正在检查输出端点…",
        ui._VOICE_PAGE_INDEX,
    )

    def finished(ok: bool, message: str) -> None:
        if not ok:
            ui._set_status_message("", ui._VOICE_PAGE_INDEX)
            ui._set_error_message(
                "输出端点保存失败："
                + (message or "所选设备无法打开或设置无法写入。"),
                ui._VOICE_PAGE_INDEX,
            )
            ui.selectedEndpointIndexChanged.emit()
            return
        ui._set_error_message("", ui._VOICE_PAGE_INDEX)
        ui._set_status_message(
            "输出端点已自动保存；重启遥控器服务后生效。"
            + ui._mapping_save_status_suffix(),
            ui._VOICE_PAGE_INDEX,
        )

    accepted = ui._select_and_persist_output_endpoint(
        endpoint.name,
        endpoint.host_api,
        finished,
    )
    if not accepted and not ui._endpoint_preflight_busy:
        ui.selectedEndpointIndexChanged.emit()
    return accepted
