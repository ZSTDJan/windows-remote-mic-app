"""Load the settings pair and apply pending input and voice changes at safe boundaries."""

from __future__ import annotations

from . import bridge_settings, voice_route
from . import config, hotkey, key_mapping, logging_setup, voice_controller


def load(bridge) -> None:
    bridge._config_root = config.config_root()
    bridge._config_path = config.config_path(bridge._config_root)
    bridge._bindings_path = config.key_bindings_path(bridge._config_root)
    bridge._settings_source = bridge_settings.SettingsSource(bridge._config_path, bridge._bindings_path)
    bridge._config, bridge._bindings = config.load_settings_pair(bridge._config_path, bridge._bindings_path)


def initialize_pending(bridge) -> None:
    bridge._pending_voice_settings = None
    bridge._pending_config = None
    bridge._pending_bindings = None


def sync_navigation_prewarm(bridge) -> None:
    if bridge_settings.needs_navigation(bridge._remote_profile, bridge._bindings, bridge._removed_voice_bindings):
        bridge._navigation_prewarm.set()
    else:
        bridge._navigation_prewarm.clear()


def sync_physical_bindings_to_listener(bridge) -> None:
    with bridge._button_mapping_lock:
        listener = bridge._hid_listener
        if listener is None:
            return
        set_physical_bindings = getattr(listener, "set_physical_bindings", None)
        if not callable(set_physical_bindings):
            return
        try:
            set_physical_bindings(
                bridge._bindings.get("physical_bindings", {})
            )
        except Exception as exc:  # noqa: BLE001 - keep the last live decoder
            bridge._logger.warning(
                "physical button bindings update failed: error_type=%s",
                type(exc).__name__,
            )


def voice_settings_idle_locked(bridge) -> bool:
    chromecast_host = bridge._chromecast_runtime.voice_host
    return not (
        bridge._voice_shortcut.controller.active
        or bridge._doubao_session.busy
        or bridge._voice_mic_gesture_active
        or bridge._voice_audio_stream_active
        or bridge._ordinary_mic_gesture_active
        or bridge._voice_shortcut.pending_tokens is not None
        or (
            chromecast_host is not None
            and getattr(chromecast_host, "_settings_claimed", False)
        )
    )


def ordinary_button_mappings_idle(bridge) -> bool:
    return not (
        bridge._button_gestures.has_active_gestures()
        or bridge._button_combos.has_active_combo()
    )


def apply_voice_settings_locked(
    bridge,
    trigger_mode: key_mapping.VoiceTriggerMode,
    voice_hotkey: hotkey.HotkeySpec,
) -> None:
    if trigger_mode != key_mapping.VoiceTriggerMode.HOLD:
        raise ValueError("RC003 voice settings support hold-to-talk only")
    bridge._voice_shortcut.controller = voice_controller.VoiceController()
    bridge._voice_shortcut.hotkey = voice_hotkey
    bridge._config["voice_trigger_mode"] = trigger_mode.value
    bridge._config["voice_hotkey"] = voice_hotkey.serialize()
    bridge._logger.info(
        "settings voice configuration applied: trigger_mode=%s hotkey=%s",
        trigger_mode.value,
        voice_hotkey.serialize(),
    )


def _activate_voice_config_locked(bridge, settings) -> None:
    if voice_route.uses_local(bridge._config) and not voice_route.uses_local(settings):
        bridge._local_voice.cancel()
    bridge._config = settings
    bridge._pending_config = None


def _activate_bindings_locked(bridge, bindings, removed_voice_bindings) -> None:
    bridge._button_combos.reset()
    bridge._bindings = bindings
    bridge._pending_bindings = None
    bridge._sync_physical_bindings_to_listener()
    bridge._removed_voice_bindings = removed_voice_bindings
    bridge._sync_navigation_prewarm()


def apply_pending_voice_settings_if_idle_locked(bridge) -> None:
    if not bridge._voice_settings_idle_locked():
        return
    configuration_changed = bridge._pending_config is not None
    if bridge._pending_config is not None:
        _activate_voice_config_locked(bridge, bridge._pending_config)
    if bridge._pending_voice_settings is not None:
        trigger_mode, voice_hotkey = bridge._pending_voice_settings
        bridge._pending_voice_settings = None
        bridge._apply_voice_settings_locked(trigger_mode, voice_hotkey)
    if (
        bridge._pending_bindings is not None
    ):
        with bridge._button_mapping_lock:
            if bridge._ordinary_button_mappings_idle():
                _activate_bindings_locked(bridge,
                    bridge._pending_bindings,
                    dict(bridge._pending_bindings.get(config.RUNTIME_REMOVED_VOICE_BINDINGS_KEY, {})),
                )
                bridge._logger.info(
                    "deferred settings mappings applied after active input became idle"
                )
                bridge._diagnostic_trace.emit("voice_configuration_applied", result="recovered")
    if configuration_changed:
        bridge._record_device_diagnostic_context()


def apply_pending_settings_if_idle(bridge) -> None:
    with bridge._voice_shortcut.lock:
        bridge._apply_pending_voice_settings_if_idle_locked()


def reload_settings_if_changed(bridge) -> None:
    """Apply mapping and voice-setting edits without a bridge restart."""

    def retry():
        if bridge._event_loop.is_running():
            bridge._event_loop.call_soon_threadsafe(
                bridge._event_loop.call_later, 0.5, bridge._reload_settings_if_changed
            )

    change = bridge._settings_source.read_change(bridge._config, logger=bridge._logger, retry=retry)
    if change is None:
        return
    refreshed_config, refreshed_bindings = change.settings, change.bindings
    removed_voice_bindings = change.removed_voice_bindings
    trigger_mode, voice_hotkey = key_mapping.VoiceTriggerMode.HOLD, change.hotkey
    trace_was_enabled = bridge._diagnostic_trace.enabled
    bridge._diagnostic_trace.set_enabled(
        bool(refreshed_config.get("diagnostic_trace_enabled", False))
    )
    if trace_was_enabled != bridge._diagnostic_trace.enabled:
        logging_setup.log_diagnostic(bridge._logger, 'trace_collection_state',
                                     operation_id=getattr(bridge, '_diagnostic_application_id', None),
                                     enabled=bridge._diagnostic_trace.enabled)
    with bridge._voice_shortcut.lock:
        with bridge._button_mapping_lock:
            refreshed_settings = (trigger_mode, voice_hotkey.serialize())
            current_settings = (
                bridge._voice_shortcut.controller.trigger_mode,
                bridge._voice_shortcut.hotkey.serialize(),
            )
            if bridge._voice_settings_idle_locked():
                _activate_voice_config_locked(bridge, refreshed_config)
                bridge._pending_voice_settings = None
                if refreshed_settings != current_settings:
                    bridge._apply_voice_settings_locked(trigger_mode, voice_hotkey)
                if bridge._ordinary_button_mappings_idle():
                    _activate_bindings_locked(bridge, refreshed_bindings, removed_voice_bindings)
                else:
                    bridge._pending_bindings = refreshed_bindings
                    bridge._logger.info(
                        "settings mapping reload deferred until active input is idle"
                    )
            else:
                bridge._pending_config = refreshed_config
                bridge._pending_bindings = refreshed_bindings
                bridge._pending_voice_settings = (trigger_mode, voice_hotkey)
                bridge._logger.info(
                    "settings reload deferred until active voice session is idle"
                )
                logging_setup.log_diagnostic(bridge._logger, 'configuration_state',
                                             operation_id=getattr(bridge, '_voice_operation_id', None),
                                             phase='deferred', reason='active_voice_not_idle')
                bridge._diagnostic_trace.emit("voice_configuration_deferred",
                    release_pending=bridge._voice_shortcut.pending_tokens is not None,
                    reason="active_voice_not_idle", **bridge._diagnostic_trace.current_context())
            bridge._settings_source.applied = change.revision
    if bridge._pending_config is None:
        bridge._record_device_diagnostic_context()
    if removed_voice_bindings:
        bridge._logger.warning(
            "legacy voice mappings disabled until user reselects actions: %s",
            sorted(removed_voice_bindings),
        )
    if bridge._pending_bindings is None:
        bridge._logger.info("settings reloaded from disk")
