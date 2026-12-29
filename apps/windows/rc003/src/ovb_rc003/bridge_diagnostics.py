"""Record device identity, correlate voice attempts and log focus observations."""

from __future__ import annotations

import json
import os
import sys
import uuid
import hashlib
from typing import Optional, Tuple

from . import __version__
from . import (
    diagnostic_trace,
    element_navigation_runtime,
    logging_setup,
    remote_selection,
    voice_interaction_diagnostics_windows,
    voice_key_physicalizer_windows,
    voice_program_manager,
    wetype_control_windows,
    win32_input,
    win32_keys,
)
from .voice_shortcut_session import (
    _VOICE_HOTKEY_BACKEND_DOUBAO,
    _VOICE_HOTKEY_BACKEND_MARKED,
    _VOICE_HOTKEY_BACKEND_WETYPE,
)


def initialize(bridge) -> None:
    bridge._last_raw_input_lookup_diagnostic = None
    bridge._diagnostic_trace = diagnostic_trace.DiagnosticTrace(
        bridge._config_root,
        enabled=bool(bridge._config.get("diagnostic_trace_enabled", False)),
    )
    win32_input.set_diagnostic_trace(bridge._diagnostic_trace)
    voice_key_physicalizer_windows.set_diagnostic_trace(bridge._diagnostic_trace)
    wetype_control_windows.set_diagnostic_trace(bridge._diagnostic_trace)
    if not getattr(sys, "frozen", False):
        from . import doubao_rpc
        doubao_rpc.set_diagnostic_trace(bridge._diagnostic_trace)
    element_navigation_runtime.set_diagnostic_trace(bridge._diagnostic_trace)
    bridge._diagnostic_application_id = uuid.uuid4().hex
    logging_setup.log_diagnostic(bridge._logger, 'application_context',
                                 operation_id=bridge._diagnostic_application_id,
                                 app_version=__version__, trace_enabled=bridge._diagnostic_trace.enabled)
    bridge._record_device_diagnostic_context()
    bridge._voice_attempt_id: Optional[str] = None


def initialize_focus(bridge) -> None:
    bridge._voice_focus_before: Optional[
        voice_interaction_diagnostics_windows.FocusSnapshot
    ] = None
    bridge._voice_focus_provider = ""
    bridge._voice_focus_submit_method = ""
    bridge._voice_text_observation = "unknown"


def report_chromecast_keys(bridge, run: str, *, end_connection: bool = False) -> None:
    with bridge._raw_input_lifecycle_lock:
        listener = bridge._hid_listener
        if end_connection and bridge._chromecast_raw_run == run:
            bridge._chromecast_raw_run = None
    if listener is None:
        logging_setup.log_diagnostic(
            bridge._logger, "chromecast_raw_input", stage="receiver_fault",
            receiver_run=run[:12], registered="listener_unavailable", connection_confirmed=False,
        )
    else:
        listener.report_button_observation("receiver_fault", run, end_connection=end_connection)


def record_chromecast_voice_round(bridge, identity, record) -> None:
    if identity.entity != bridge._selected_remote_key:
        return
    run = identity.generation[:12]
    attempt = record.get("attempt")
    bridge._diagnostic_trace.emit(
        "chromecast_voice_round", selected_ref=identity.entity[:12], receiver_run=run,
        operation_id=f"{run}:voice:{attempt}" if attempt else run, record=record,
    )


def record_raw_input_lookup(bridge, generation, outcome, enumeration, selection) -> None:
    # The producers supply only fixed labels/counts/codes, never device paths.
    fields = dict(outcome=outcome, enumeration=enumeration, selection=selection,
                  selected_ref=bridge._selected_remote_key[:12]
                  if remote_selection.valid_key(bridge._selected_remote_key) else "")
    signature = json.dumps(fields, sort_keys=True, ensure_ascii=True)
    if signature == bridge._last_raw_input_lookup_diagnostic:
        return
    fields.update(generation=generation, app_pid=os.getpid())
    extra = {}
    if outcome in {"no_device", "unavailable", "ambiguous"}:
        extra = dict(failure_key="hid_discovery:raw_input", failure_id=uuid.uuid4().hex)
        fields.update(extra)
    recorded = False
    try:
        bridge._logger.info("HID diagnostic: %s", json.dumps(
            dict(event="hid_raw_input_lookup", **fields), ensure_ascii=True), extra=extra)
        recorded = True
    except Exception:
        pass
    try:
        recorded = bridge._diagnostic_trace.emit("hid_raw_input_lookup", **fields) or recorded
    except Exception:
        pass
    if recorded:
        bridge._last_raw_input_lookup_diagnostic = signature


def finish_doubao_diagnostic_after_cleanup_locked(
    bridge,
    *,
    reason: str,
) -> None:
    if bridge._voice_attempt_id is None:
        return
    stats = bridge._voice_audio.stats.summary()
    observation = bridge._log_voice_submission_observation()
    text_changed = bool(
        observation is not None
        and observation.text_delta is not None
        and observation.text_delta > 0
    )
    if text_changed:
        result = "text_changed"
    elif bridge._voice_shortcut.ui_confirmation == "confirmed" and stats["frames"] > 0:
        result = "host_confirmed_audio_ok"
    else:
        result = "unknown"
    bridge._finish_voice_diagnostic_attempt(
        result,
        frames=int(stats["frames"]),
        samples=int(stats["samples"]),
        audio_signal=bool(stats["frames"] > 0),
        reason=reason,
    )


def on_button_gesture_diagnostic(
    bridge, event: str, button_id: str, **fields: object
) -> None:
    bridge._diagnostic_trace.emit(
        event,
        gesture_id=bridge._diagnostic_trace.current_gesture(button_id) or "",
        button_id=str(button_id),
        **fields,
    )


def record_device_diagnostic_context(bridge) -> None:
    if getattr(bridge, '_diagnostic_trace', None) is None:
        return
    selected = remote_selection.normalize(bridge._config.get(remote_selection.KEY))
    active = next((row for row in selected['devices'] if row['key'] == selected['active']), {})
    program = voice_program_manager.normalize_voice_program_settings(bridge._config.get('voice_program'))
    logging_setup.log_diagnostic(bridge._logger, 'device_context',
                                 operation_id=getattr(bridge, '_diagnostic_application_id', None),
                                 app_version=__version__, selected_ref=selected['active'][:12] or 'none',
                                 profile=active.get('profile', 'unknown'), provider=program['provider'],
                                 mode=str(bridge._config.get('remote_recording_mode', 'hold')))
    bridge._diagnostic_trace.emit(
        "device_context", app_version=__version__,
        selected_ref=selected["active"][:12],
        registered=[{"device_ref": row["key"][:12], "profile": row["profile"]}
                    for row in selected["devices"]],
    )


def ensure_voice_diagnostic_attempt(
    bridge,
    *,
    provider_shortcut_mode: Optional[str] = None,
    effective_hotkey_tokens: Optional[Tuple[str, ...]] = None,
    effective_backend: Optional[str] = None,
) -> None:
    if bridge._voice_attempt_id is not None:
        return
    bridge._voice_operation_id = uuid.uuid4().hex
    audio = getattr(bridge, '_voice_audio', None)
    if (audio is not None and remote_selection.active_profile(bridge._config)
            != remote_selection.CHROMECAST_PROFILE):
        audio.begin_observation(bridge._voice_operation_id)
    try:
        backend = effective_backend or bridge._configured_voice_hotkey_backend()
        tokens = effective_hotkey_tokens if effective_hotkey_tokens is not None else tuple(
            (*bridge._voice_shortcut.hotkey.modifiers, bridge._voice_shortcut.hotkey.key))
        mode = str(provider_shortcut_mode or bridge._voice_shortcut.controller.trigger_mode.value)
        effective = (backend, tokens, mode, bridge._config.get('remote_recording_mode', 'hold'),
                     bridge._config.get('output_endpoint_name'), bridge._config.get('output_endpoint_host_api'),
                     bridge._config.get('gain_db'))
        logging_setup.log_diagnostic(bridge._logger, 'voice_attempt_begin',
                                     operation_id=bridge._voice_operation_id,
                                     application_id=getattr(bridge, '_diagnostic_application_id', 'unknown'),
                                     audio_operation_id=getattr(audio, 'operation_id', None),
                                     backend=backend, shortcut_mode=mode,
                                     settings_ref=hashlib.sha256(repr(effective).encode('utf-8')).hexdigest()[:16],
                                     mode=str(bridge._config.get('remote_recording_mode', 'hold')),
                                     provider=voice_program_manager.normalize_voice_program_settings(
                                         bridge._config.get('voice_program'))['provider'])
    except Exception:
        pass
    bridge._voice_shortcut.ui_confirmation = "unknown"
    bridge._voice_text_observation = "unknown"
    if not bridge._diagnostic_trace.enabled:
        # Preserve the active-attempt sentinel without collecting diagnostics.
        bridge._voice_attempt_id = ""
        return
    backend = effective_backend or bridge._configured_voice_hotkey_backend()
    tokens = effective_hotkey_tokens if effective_hotkey_tokens is not None else tuple(
        (*bridge._voice_shortcut.hotkey.modifiers, bridge._voice_shortcut.hotkey.key)
    )
    shortcut_mode = str(
        provider_shortcut_mode or bridge._voice_shortcut.controller.trigger_mode.value
    )
    provider = voice_program_manager.normalize_voice_program_settings(
        bridge._config.get("voice_program")
    )["provider"]
    physicalizer_generation = -1
    physicalizer_installation_epoch = -1
    physicalizer_observed_generation = -1
    physicalizer_observed_installation_epoch = -1
    physicalizer_binding = "not_required"
    physicalizer_observation = "not_required"
    try:
        uses_right_alt = (
            win32_keys.VK_CODES["ralt"]
            in win32_keys.resolve_vk_codes(tokens)
        )
    except win32_keys.UnknownKeyTokenError:
        uses_right_alt = False
    if (
        uses_right_alt and backend in {
            _VOICE_HOTKEY_BACKEND_MARKED,
            _VOICE_HOTKEY_BACKEND_DOUBAO,
        }
    ):
        with bridge._voice_key_physicalizer_lifecycle_lock:
            physicalizer = bridge._voice_key_physicalizer
            if physicalizer is not None:
                physicalizer_observed_generation = int(
                    getattr(physicalizer, "tracker_generation", -1)
                )
                physicalizer_observed_installation_epoch = int(
                    getattr(physicalizer, "installation_epoch", -1)
                )
                physicalizer_binding = "observed"
                physicalizer_observation = (
                    "accepting"
                    if bool(getattr(physicalizer, "accepts_new_down", True))
                    else "degraded"
                )
            else:
                physicalizer_binding = "unbound"
                physicalizer_observation = "missing"
    bridge._voice_attempt_id = bridge._diagnostic_trace.begin_attempt(
        bridge._diagnostic_trace.current_gesture("mic"),
        provider=provider,
    )
    bridge._diagnostic_trace.emit(
        "voice_attempt_context",
        **bridge._diagnostic_trace.current_context(),
        backend=str(backend),
        remote_recording_mode=str(
            bridge._config.get("remote_recording_mode", "hold")
        ),
        provider_shortcut_mode=shortcut_mode,
        hotkey_tokens=list(tokens),
        physicalizer_binding=physicalizer_binding,
        physicalizer_generation=physicalizer_generation,
        physicalizer_installation_epoch=physicalizer_installation_epoch,
        physicalizer_observation=physicalizer_observation,
        physicalizer_observed_generation=physicalizer_observed_generation,
        physicalizer_observed_installation_epoch=(
            physicalizer_observed_installation_epoch
        ),
        **diagnostic_trace.foreground_context(),
    )


def finish_voice_diagnostic_attempt(
    bridge, result: str, **fields: object
) -> None:
    logging_setup.log_diagnostic(getattr(bridge, '_logger', None), 'voice_attempt_end',
                                 operation_id=getattr(bridge, '_voice_operation_id', None),
                                 result=str(result), **fields)
    audio = getattr(bridge, '_voice_audio', None)
    if audio is not None:
        observe = getattr(audio, 'observe', None)
        if callable(observe):
            observe('attempt_end', result=str(result))
    payload = {
        "host_ui": bridge._voice_shortcut.ui_confirmation or "unknown",
        "text_state": bridge._voice_text_observation or "unknown",
    }
    payload.update(fields)
    bridge._diagnostic_trace.end_attempt(
        bridge._voice_attempt_id,
        str(result),
        **payload,
    )
    bridge._voice_attempt_id = None


def log_keyboard_failure(bridge, **fields):
    # The helper's reader can finish after its gesture; correlate native
    # errors by helper PID, never by the next gesture's operation ID.
    operation = (getattr(bridge, "_voice_operation_id", None)
                 if fields["step"] in ("start", "poll", "confirm", "stop") else None)
    logging_setup.log_diagnostic(bridge._logger, "keyboard_failure", operation_id=operation, **fields)


def capture_voice_focus_before(bridge) -> None:
    provider_settings = voice_program_manager.normalize_voice_program_settings(
        bridge._config.get("voice_program")
    )
    bridge._voice_focus_provider = str(provider_settings["provider"])
    bridge._voice_focus_submit_method = (
        "wetype_hotkey"
        if bridge._configured_voice_hotkey_backend() == _VOICE_HOTKEY_BACKEND_WETYPE
        else "hotkey_hold"
    )
    snapshot = voice_interaction_diagnostics_windows.capture_focus_snapshot()
    bridge._voice_focus_before = snapshot
    bridge._diagnostic_trace.emit(
        "voice_focus_snapshot",
        **bridge._diagnostic_trace.current_context(),
        phase="before",
        provider=bridge._voice_focus_provider,
        submit_method=bridge._voice_focus_submit_method,
        supported=bool(snapshot.supported),
        foreground_pid=int(snapshot.foreground_pid),
        foreground_class=snapshot.foreground_class or "unknown",
        focus_handle=int(snapshot.focus_handle),
        focus_class=snapshot.focus_class or "unknown",
        text_length=(
            int(snapshot.text_length)
            if snapshot.text_length is not None
            else -1
        ),
        diagnostic=snapshot.error or "captured",
        voice_ui="unknown",
        foreground_executable=snapshot.foreground_executable,
        process_query_status=snapshot.process_query_status,
        foreground_thread_id=snapshot.foreground_thread_id,
        foreground_handle=snapshot.foreground_handle,
        foreground_stable=snapshot.foreground_stable,
        keyboard_layout=snapshot.keyboard_layout,
    )
    bridge._logger.info(
        "voice interaction start: provider=%s method=%s foreground_pid=%s "
        "foreground_class=%s focus_class=%s text_length=%s diagnostic=%s program=%s keyboard_layout=%s",
        bridge._voice_focus_provider,
        bridge._voice_focus_submit_method,
        snapshot.foreground_pid,
        snapshot.foreground_class or "unknown",
        snapshot.focus_class or "unknown",
        snapshot.text_length if snapshot.text_length is not None else "unavailable",
        snapshot.error or "captured",
        snapshot.foreground_executable or "unknown",
        snapshot.keyboard_layout,
    )


def log_voice_submission_observation(bridge):
    before = bridge._voice_focus_before
    if before is None:
        return None
    after = voice_interaction_diagnostics_windows.capture_focus_snapshot()
    observation = voice_interaction_diagnostics_windows.compare_submission(
        before,
        after,
    )
    bridge._voice_text_observation = str(observation.text_state)
    bridge._diagnostic_trace.emit(
        "voice_submission_observation",
        **bridge._diagnostic_trace.current_context(),
        provider=bridge._voice_focus_provider or "unknown",
        submit_method=bridge._voice_focus_submit_method or "unknown",
        supported=bool(after.supported),
        foreground_pid=int(after.foreground_pid),
        foreground_class=after.foreground_class or "unknown",
        focus_handle=int(after.focus_handle),
        focus_class=after.focus_class or "unknown",
        text_length=(
            int(after.text_length) if after.text_length is not None else -1
        ),
        focus_state=str(observation.focus_state),
        text_state=str(observation.text_state),
        text_delta=(
            int(observation.text_delta)
            if observation.text_delta is not None
            else -1
        ),
        diagnostic=after.error or "captured",
        voice_ui=bridge._voice_shortcut.ui_confirmation or "unknown",
        foreground_executable=after.foreground_executable,
        process_query_status=after.process_query_status,
        foreground_thread_id=after.foreground_thread_id,
        foreground_handle=after.foreground_handle,
        foreground_stable=after.foreground_stable,
        keyboard_layout=after.keyboard_layout,
        keyboard_layout_change=(
            "changed" if before.keyboard_layout != after.keyboard_layout else "same"
        ) if before.keyboard_layout and after.keyboard_layout and before.foreground_stable and after.foreground_stable else "unknown",
    )
    bridge._logger.info(
        "voice interaction result: provider=%s method=%s focus=%s "
        "text_length=%s delta=%s; host control completion alone does not prove "
        "text insertion",
        bridge._voice_focus_provider or "unknown",
        bridge._voice_focus_submit_method or "unknown",
        observation.focus_state,
        observation.text_state,
        (
            observation.text_delta
            if observation.text_delta is not None
            else "unavailable"
        ),
    )
    bridge._voice_focus_before = None
    bridge._voice_focus_provider = ""
    bridge._voice_focus_submit_method = ""
    return observation
