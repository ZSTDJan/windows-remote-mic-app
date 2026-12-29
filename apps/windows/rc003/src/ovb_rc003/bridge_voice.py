"""Route voice gestures, audio control events and recording completion."""

from __future__ import annotations

import threading
import time
from typing import Optional, Tuple

from . import local_transcription, voice_route
from .logging_setup import log_diagnostic
from .bridge_settings import runtime_voice_hotkey_text as _runtime_voice_hotkey_text
from . import (
    app_voice_controls,
    bridge_runtime_status,
    chatterfly_control_windows,
    chromecast_host_activity,
    config,
    remote_selection,
    voice_program_manager,
    voice_shortcut_session,
    win32_input,
    win32_keys,
    workbuddy_voice,
)
from .atvv_session import AudioStarted, AudioStopped, CapsReceived, MicButtonPressed
from .voice_shortcut_session import (
    _VOICE_HOTKEY_BACKEND_CHATTERFLY,
    _VOICE_HOTKEY_BACKEND_DOUBAO,
)
from .bridge_doubao import _DOUBAO_HOST_READY_POLL_SECONDS


_VOICE_HOLD_SAFETY_SECONDS = 120.0


def initialize_route(bridge, launch_voice_program_on_start, selected_profile) -> None:
    bridge._local_voice = local_transcription.LocalTranscription(
        bridge._config_root,
        lambda state: bridge._set_runtime_voice_result(state, provider=local_transcription.PROVIDER),
        bridge._logger,
        settings=lambda: bridge._config,
    )
    bridge._local_recording = False
    if launch_voice_program_on_start and not voice_route.uses_local(bridge._config) and (
        selected_profile != remote_selection.CHROMECAST_PROFILE
        or bridge._config.get("voice_program", {}).get("provider")
        == voice_program_manager.VOICE_PROGRAM_SOGOU
    ):
        try:
            voice_program_result = (
                voice_program_manager.launch_configured_at_bridge_start(bridge._config)
            )
        except Exception:
            bridge._logger.exception(
                "voice program: optional bridge-start launch failed unexpectedly"
            )
        else:
            if voice_program_result.code not in {"not_requested", "disabled"}:
                bridge._logger.info(
                    "voice program: provider=%s launch_result=%s",
                    voice_program_result.provider_id,
                    voice_program_result.code,
                )
    else:
        bridge._logger.info(
            "voice program: startup launch skipped during diagnostics recovery"
        )


def initialize_shortcuts(bridge) -> None:
    bridge._voice_shortcut = voice_shortcut_session.VoiceShortcutSession(
        hotkey_text=_runtime_voice_hotkey_text(bridge._config),
        logger=bridge._logger, trace=bridge._diagnostic_trace,
        services=voice_shortcut_session.ShortcutServices(
            configured_backend=lambda: bridge._configured_voice_hotkey_backend(),
            prepare_doubao=lambda tokens: bridge._prepare_doubao_voice_physicalizer(tokens),
            resume_tracking=lambda: bridge._resume_degraded_voice_key_physicalizer_recovery(),
            active_doubao_attempt=lambda: bridge._active_doubao_attempt_locked(),
            doubao_session=lambda: bridge._doubao_session,
            cleanup_doubao=lambda attempt, **kw: bridge._run_active_doubao_cleanup(attempt, **kw),
            set_result=lambda *args, **kw: bridge._set_runtime_voice_result(*args, **kw),
            current_state=bridge._current_voice_runtime_state,
            request_cleanup=lambda: bridge._supervisor.request_reconnect(),
            prepare_mute_guard=bridge._prepare_wetype_playback_mute_guard,
            chatterfly_state=bridge._on_chatterfly_voice_state,
        ),
    )


def initialize_gesture(bridge) -> None:
    bridge._voice_mic_gesture_active = False
    bridge._voice_mic_gesture_audio_started = False
    bridge._voice_mic_gesture_audio_stopped = False
    bridge._voice_mic_gesture_physical_seen = False
    bridge._voice_mic_gesture_hid_released = False
    bridge._voice_mic_gesture_direct_hid_seen = False
    bridge._voice_mic_gesture_token: Optional[object] = None
    bridge._voice_mic_gesture_start_failed = False
    bridge._voice_mic_gesture_sources_down: set[str] = set()
    bridge._voice_hold_watchdog_timer: Optional[object] = None
    bridge._voice_hold_watchdog_token: Optional[object] = None
    bridge._voice_hold_watchdog_timer_factory = threading.Timer


def initialize_recording(bridge) -> None:
    bridge._rc003_mic_close_pending = False
    bridge._voice_audio_stream_active = False
    bridge._voice_audio_session_id = 0
    bridge._voice_audio_stop_processed = False
    bridge._voice_pcm_forwarding_enabled = False
    bridge._voice_raw_input_trigger_pending = False


def create_chromecast_voice_host(bridge):
    from .chromecast_voice_host import VoiceHost, VoiceHostServices
    return VoiceHost(VoiceHostServices(
        local_voice=bridge._local_voice,
        audio=bridge._voice_audio,
        shortcut=bridge._voice_shortcut,
        settings=lambda: bridge._config,
        config_root=bridge._config_root,
        logger=bridge._logger,
        configured_backend=lambda: bridge._configured_voice_hotkey_backend(),
        voice_mapping_enabled=lambda: bridge._voice_mode_for_primary_button(
            "mic", bridge._primary_button_action("mic")) is not None,
        ensure_key_tracking=lambda *args: bridge._ensure_voice_key_physicalizer_for_hotkey(*args),
        reload_settings=lambda: bridge._reload_settings_if_changed(),
        apply_pending_settings=lambda: bridge._apply_pending_voice_settings_if_idle_locked(),
        begin_diagnostic=lambda *args, **kw: bridge._ensure_voice_diagnostic_attempt(*args, **kw),
        finish_diagnostic=lambda *args, **kw: bridge._finish_voice_diagnostic_attempt(*args, **kw),
        set_active=lambda active: bridge._set_runtime_voice_active(active),
        set_result=lambda *args, **kw: bridge._set_runtime_voice_result(*args, **kw),
        wait_sogou=lambda: bridge._wait_for_sogou_voice_process(),
        disable_forwarding=lambda: setattr(bridge, "_voice_pcm_forwarding_enabled", False),
    ))


def current_voice_runtime_state(bridge):
    with bridge._runtime_status_lock:
        return bridge._runtime_voice_state


def on_chatterfly_voice_state(bridge, generation, state):
    # Chromecast owns its ready/PCM handshake. Xiaomi enables forwarding
    # only after this attempt's actual voice window has appeared.
    if bridge._remote_profile != remote_selection.RC003_PROFILE:
        return
    with bridge._voice_shortcut.lock:
        control = bridge._voice_shortcut.chatterfly_control
        if (generation != control.current_generation
                or bridge._voice_shortcut.active_backend != _VOICE_HOTKEY_BACKEND_CHATTERFLY):
            return
        if not bridge._voice_shortcut.controller.active:
            if state == "cleanup_pending":
                bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED)
            return
        if state == "ready":
            if not bridge._accept_input_events or not bridge._accept_ble_events:
                bridge._force_voice_hold_release_locked("Chatterfly ready after input stopped")
                return
            bridge._voice_pcm_forwarding_enabled = True
            bridge._set_runtime_voice_active(True)
            bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_MIC_CONFIRMED)
            if getattr(bridge, "_chatterfly_send_device_open", False) and bridge._ble_session is not None:
                bridge._ble_session.send_mic_open_threadsafe()
        elif state in {"failed", "closed", "cleanup_pending"}:
            bridge._force_voice_hold_release_locked("Chatterfly voice session ended or failed")
            if state != "closed":
                bridge._set_runtime_voice_result(
                    bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED
                    if state == "cleanup_pending" else bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED)


def press_wetype_voice_keys(tokens):
    win32_input.send_wetype_voice_key_combo_down(tokens)


def release_wetype_voice_keys(tokens):
    win32_input.send_wetype_voice_key_combo_up(tokens)


def begin_voice_mic_gesture(
    bridge, source: str, *, physical_down: bool = False
) -> bool:
    """Claim one physical mic press for its first arriving event source.

    The caller holds ``_voice_trigger_lock``. Later sources are recorded
    for release tracking but must not toggle the host voice state again.
    """

    if bridge._voice_mic_gesture_active:
        if physical_down:
            bridge._voice_mic_gesture_physical_seen = True
            bridge._voice_mic_gesture_sources_down.add(source)
            if source == "hid_tap":
                bridge._voice_mic_gesture_direct_hid_seen = True
        return False
    bridge._voice_mic_gesture_active = True
    bridge._voice_mic_gesture_token = object()
    bridge._voice_mic_gesture_audio_started = source == "audio_started"
    bridge._voice_mic_gesture_audio_stopped = False
    bridge._voice_mic_gesture_physical_seen = physical_down
    bridge._voice_mic_gesture_hid_released = False
    bridge._voice_mic_gesture_direct_hid_seen = (
        physical_down and source == "hid_tap"
    )
    bridge._voice_mic_gesture_sources_down = {source} if physical_down else set()
    return True


def finish_voice_mic_gesture(bridge) -> None:
    """Release the current cross-source mic gesture latch."""

    bridge._cancel_voice_hold_watchdog_locked()
    bridge._app_voice_startup = None
    bridge._voice_mic_gesture_active = False
    bridge._voice_mic_gesture_token = None
    bridge._voice_mic_gesture_start_failed = False
    bridge._voice_mic_gesture_audio_started = False
    bridge._voice_mic_gesture_audio_stopped = False
    bridge._voice_mic_gesture_physical_seen = False
    bridge._voice_mic_gesture_hid_released = False
    bridge._voice_mic_gesture_direct_hid_seen = False
    bridge._voice_mic_gesture_sources_down.clear()


def cancel_voice_hold_watchdog_locked(bridge) -> None:
    timer = bridge._voice_hold_watchdog_timer
    bridge._voice_hold_watchdog_timer = None
    bridge._voice_hold_watchdog_token = None
    if timer is not None:
        cancel = getattr(timer, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except BaseException as exc:  # noqa: BLE001 - token is already invalid
                bridge._logger.warning(
                    "voice hold safety timer cancel failed: error_type=%s",
                    type(exc).__name__,
                )


def arm_voice_hold_watchdog_locked(bridge) -> bool:
    bridge._cancel_voice_hold_watchdog_locked()
    token = object()
    try:
        timer = bridge._voice_hold_watchdog_timer_factory(
            _VOICE_HOLD_SAFETY_SECONDS,
            lambda token=token: bridge._voice_hold_watchdog_expired(token),
        )
        if isinstance(timer, threading.Thread):
            timer.daemon = True
        bridge._voice_hold_watchdog_token = token
        bridge._voice_hold_watchdog_timer = timer
        timer.start()
    except BaseException as exc:  # noqa: BLE001 - never leave the host key held
        if bridge._voice_hold_watchdog_token is token:
            bridge._cancel_voice_hold_watchdog_locked()
        bridge._logger.error(
            "voice hold safety timer failed to start: error_type=%s",
            type(exc).__name__,
        )
        return False
    return True


def force_voice_hold_release_locked(
    bridge,
    reason: str,
    *,
    reconnect: bool = True,
) -> bool:
    if bridge._local_recording:
        bridge._local_recording = False
        bridge._local_voice.cancel()
    if reconnect:
        # The watchdog owns the end of the current BLE attempt. Invalidate
        # every callback already queued by that session before releasing
        # the host key; reconnect publishes a fresh generation.
        bridge._accept_ble_events = False
        bridge._ble_callback_generation += 1
    bridge._voice_pcm_forwarding_enabled = False
    bridge._voice_pcm_min_arrival_sequence = None
    bridge._voice_audio_stream_active = False
    bridge._voice_audio_stop_processed = True
    bridge._voice_raw_input_trigger_pending = False
    bridge._voice_audio_start_fallback_pending = False
    bridge._voice_mic_gesture_sources_down.clear()
    bridge._voice_mic_gesture_hid_released = True

    doubao_attempt = bridge._active_doubao_attempt_locked()
    action = bridge._voice_shortcut.controller.reset()
    released = True
    doubao_cleanup_requested = False
    if doubao_attempt is not None:
        released = bridge._request_active_doubao_cleanup_locked(
            doubao_attempt,
            reason=reason,
        )
        doubao_cleanup_requested = released
        if released:
            bridge._set_runtime_voice_result(
                bridge_runtime_status.VOICE_RUNTIME_FINISHING,
                provider=voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
            )
    elif action is not None:
        released = bridge._voice_shortcut.apply(action)
        if not released:
            bridge._voice_shortcut.controller.restore_pending(action)
    elif bridge._voice_shortcut.pending_tokens is not None:
        released = bridge._voice_shortcut.release_pending()

    bridge._finish_voice_mic_gesture()
    if released and doubao_cleanup_requested:
        bridge._set_runtime_voice_active(False)
    elif released:
        bridge._set_runtime_voice_active(False)
        bridge._log_voice_submission_observation()
        bridge._finish_voice_diagnostic_attempt(
            "unknown",
            reason="forced_host_release",
        )
        bridge._apply_pending_voice_settings_if_idle_locked()
    else:
        bridge._logger.error(
            "%s; %s will retry the host release",
            reason,
            "reconnect cleanup" if reconnect else "the safety timer",
        )
    try:
        if bridge._ble_session is not None:
            bridge._ble_session.send_mic_close_threadsafe()
    except BaseException as exc:  # noqa: BLE001 - reconnect must still run
        bridge._logger.warning(
            "voice hold safety MIC_CLOSE failed: error_type=%s",
            type(exc).__name__,
        )
    finally:
        if reconnect:
            bridge._supervisor.request_reconnect()
    return released


def voice_hold_watchdog_expired(bridge, token: object) -> None:
    with bridge._voice_shortcut.lock:
        if bridge._voice_hold_watchdog_token is not token:
            return
        bridge._voice_hold_watchdog_timer = None
        bridge._voice_hold_watchdog_token = None
        if (not bridge._local_recording and not bridge._voice_shortcut.controller.active
                and bridge._voice_shortcut.pending_tokens is None):
            return

        bridge._force_voice_hold_release_locked("voice hold safety release failed")
        bridge._logger.warning(
            "voice hold exceeded %.0fs; forced host release and reconnect",
            _VOICE_HOLD_SAFETY_SECONDS,
        )


def rollover_completed_voice_mic_gesture_locked(bridge, next_source: str) -> bool:
    """Detach stale sources once a matched HID release proves a new press."""

    if not (
        bridge._voice_mic_gesture_active
        and bridge._voice_mic_gesture_audio_stopped
        and not bridge._voice_shortcut.controller.active
        and bridge._voice_mic_gesture_hid_released
    ):
        return False
    stale_sources = sorted(bridge._voice_mic_gesture_sources_down)
    bridge._finish_voice_mic_gesture()
    bridge._logger.info(
        "voice completed gesture rolled over for new source=%s; "
        "detached late duplicate sources=%s",
        next_source,
        stale_sources,
    )
    return True


def release_hold_voice_on_physical_release_locked(
    bridge,
    reason: str,
    *,
    normal_release: bool = False,
) -> bool:
    """Release HOLD shortcuts without depending solely on AUDIO_STOP."""

    if bridge._local_recording:
        # AudioStopped owns the tail. A release before any stream cannot submit.
        if not normal_release or not bridge._voice_audio_stream_active:
            bridge._local_recording = False
            bridge._local_voice.cancel(no_audio=normal_release)
            bridge._cancel_voice_hold_watchdog_locked()
            bridge._set_runtime_voice_active(False)
        return True
    bridge._doubao_session.cancel_current()
    action = bridge._voice_shortcut.controller.on_mic_button_released()
    if action is None:
        bridge._cancel_voice_hold_watchdog_locked()
        return True
    bridge._voice_raw_input_trigger_pending = False
    bridge._voice_audio_start_fallback_pending = False
    bridge._voice_pcm_forwarding_enabled = False
    bridge._voice_pcm_min_arrival_sequence = None
    doubao_attempt = bridge._active_doubao_attempt_locked()
    if doubao_attempt is not None:
        accepted = bridge._request_active_doubao_cleanup_locked(
            doubao_attempt,
            reason=reason,
        )
        if accepted:
            bridge._cancel_voice_hold_watchdog_locked()
            bridge._set_runtime_voice_result(
                bridge_runtime_status.VOICE_RUNTIME_FINISHING,
                provider=voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
            )
        return accepted
    app_recording = bridge._voice_shortcut.app_recording
    if app_recording is not None:
        bridge._app_voice_startup = None
        complete = (normal_release and bridge._accept_ble_events and bridge._ble_session is not None
                    and app_recording.capture is not None and app_recording.can_continue())
        if complete:
            flush = bridge._flush_app_voice_tail("native voice physical release")
            complete = flush.ok and bool(bridge._voice_audio.stats.frames) and not app_recording.audio_failed
        applied = bridge._voice_shortcut.finish_app_recording(
            complete=complete, cancelled=lambda: not bridge._accept_ble_events or bridge._ble_session is None)
        if applied:
            bridge._cancel_voice_hold_watchdog_locked()
            bridge._set_runtime_voice_active(False)
            bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED,
                                           provider=app_recording.target.preset.provider)
            bridge._finish_voice_diagnostic_attempt("unknown", reason=reason)
            return True
    else:
        applied = bridge._voice_shortcut.apply(action)
    if applied:
        bridge._cancel_voice_hold_watchdog_locked()
        bridge._logger.info("voice hold hotkey released on %s", reason)
        if not bridge._voice_audio_stream_active:
            bridge._set_runtime_voice_active(False)
            bridge._set_runtime_voice_result(
                bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY
            )
            bridge._log_voice_submission_observation()
            bridge._finish_voice_diagnostic_attempt(
                "unknown",
                reason="physical_release_without_audio_stop",
                audio_signal=False,
            )
        return True

    bridge._voice_shortcut.controller.restore_pending(action)
    bridge._set_runtime_voice_result(
        bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED
    )
    bridge._logger.info(
        "voice hold hotkey release failed on %s; state retained, "
        "requesting reconnect",
        reason,
    )
    bridge._supervisor.request_reconnect()
    return False


def on_control_event(
    bridge,
    event: object,
    *,
    _ble_generation: Optional[int] = None,
) -> None:
    if not bridge._accepts_ble_callback(_ble_generation):
        return
    if isinstance(event, MicButtonPressed) and bridge._device_mic_event("press"):
        return
    if isinstance(event, AudioStarted) and (
        bridge._device_mic_capture is not None or event.reason == 3
    ) and bridge._device_mic_event("audio_started"):
        return
    if isinstance(event, AudioStopped) and bridge._device_mic_event("audio_stopped"):
        return
    atvv_session_id = getattr(event, "session_id", None)
    reason = getattr(event, "reason", None)
    bridge._diagnostic_trace.emit(
        "voice_control_event",
        event_type=type(event).__name__,
        atvv_session_id=atvv_session_id if atvv_session_id is not None else -1,
        reason=reason if reason is not None else -1,
    )
    # Some machines expose no usable Raw Input/F5 edge for the mic key,
    # leaving AudioStarted as the first event of the next physical press.
    # Refresh here as well so saved voice mode/hotkey edits do not depend
    # on an ordinary HID event arriving first.
    bridge._reload_settings_if_changed()
    if isinstance(event, CapsReceived):
        bridge._logger.info(
            "voice capabilities received: version=0x%04x sample_rate=%s frame_size=%s",
            event.capabilities.version,
            event.capabilities.sample_rate,
            event.capabilities.frame_size,
        )
    elif isinstance(event, MicButtonPressed):
        detection_handled, detection_captured = (
            bridge._handle_key_detection_mic_event("atvv_press", "atvv")
        )
        if detection_handled:
            if detection_captured:
                bridge._logger.info(
                    "key detection captured button=mic source=atvv; "
                    "voice action suppressed"
                )
            return
        if not bridge._accepts_ble_callback(_ble_generation):
            return
        mic_action = bridge._primary_button_action("mic")
        mic_voice_mode = bridge._voice_mode_for_primary_button(
            "mic",
            mic_action,
        )
        if mic_voice_mode is None:
            with bridge._voice_shortcut.lock:
                if not bridge._accepts_ble_callback(_ble_generation):
                    return
                if not bridge._voice_shortcut.controller.active:
                    bridge._logger.info(
                        "ATVV mic trigger ignored: physical mic has an ordinary mapping"
                    )
                    if (
                        bridge._ble_session is not None
                        and not bridge._rc003_mic_close_pending
                    ):
                        bridge._rc003_mic_close_pending = True
                        bridge._ble_session.send_mic_close_threadsafe()
            return
        with bridge._voice_shortcut.lock:
            if not bridge._accepts_ble_callback(_ble_generation):
                return
            app_voice_target = app_voice_controls.foreground_target(bridge._config, "hold")
            if not bridge._prepare_voice_mapping_locked("mic", mic_action,
                                                      app_voice_target=app_voice_target):
                if bridge._ble_session is not None:
                    bridge._ble_session.send_mic_close_threadsafe()
                return
            if bridge._voice_mic_gesture_active:
                bridge._voice_raw_input_trigger_pending = False
                bridge._voice_audio_start_fallback_pending = False
                bridge._logger.info(
                    "voice mic trigger ignored: matched current multi-source gesture"
                )
            else:
                bridge._logger.info("voice mic trigger received from ATVV control channel")
                if bridge._begin_voice_mic_gesture("atvv"):
                    bridge._start_host_for_voice_gesture_locked(app_voice_target=app_voice_target)
    elif isinstance(event, AudioStarted):
        bridge._diagnostic_trace.emit(
            "audio_started",
            **bridge._diagnostic_trace.current_context(),
            atvv_session_id=event.session_id if event.session_id is not None else -1,
            reason=event.reason if event.reason is not None else -1,
            codec=event.codec if event.codec is not None else -1,
        )
        detection_handled, detection_captured = (
            bridge._handle_key_detection_mic_event(
                "audio_started",
                "audio_started",
            )
        )
        if detection_handled:
            if detection_captured:
                bridge._logger.info(
                    "key detection captured button=mic source=audio_started; "
                    "voice action suppressed"
                )
            return
        with bridge._voice_shortcut.lock:
            if not bridge._accepts_ble_callback(_ble_generation):
                return
            bridge._logger.info("voice audio started")
            if bridge._voice_audio_stream_active:
                bridge._logger.info(
                    "voice duplicate audio start ignored: session_id=%s",
                    event.session_id,
                )
                return
            bridge._voice_audio_stream_active = True
            bridge._voice_audio_session_id = event.session_id or 0
            bridge._voice_audio_stop_processed = False
            bridge._voice_audio.stats.reset()
            bridge._voice_audio_start_fallback_pending = False
            mic_action = bridge._primary_button_action("mic")
            mic_voice_mode = bridge._voice_mode_for_primary_button(
                "mic",
                mic_action,
            )
            if not bridge._voice_shortcut.controller.active and mic_voice_mode is None:
                _abort_voice_audio_start_locked(bridge,
                    "physical mic has an ordinary mapping"
                )
                bridge._logger.info(
                    "unsolicited mic audio ignored: physical mic has an ordinary mapping"
                )
                if (
                    bridge._ble_session is not None
                    and not bridge._rc003_mic_close_pending
                ):
                    bridge._rc003_mic_close_pending = True
                    bridge._ble_session.send_mic_close_threadsafe()
                return
            app_voice_target = (None if bridge._voice_shortcut.controller.active
                                else app_voice_controls.foreground_target(bridge._config, "hold"))
            if (
                not bridge._voice_shortcut.controller.active
                and not bridge._prepare_voice_mapping_locked("mic", mic_action,
                                                           app_voice_target=app_voice_target)
            ):
                _abort_voice_audio_start_locked(bridge,
                    "mapped shortcut is unavailable"
                )
                bridge._logger.info(
                    "voice audio failing closed: mapped shortcut is unavailable"
                )
                if bridge._ble_session is not None:
                    bridge._ble_session.send_mic_close_threadsafe()
                return
            if bridge._voice_mic_gesture_active:
                bridge._rollover_completed_voice_mic_gesture_locked(
                    "audio_started"
                )
            if bridge._voice_mic_gesture_active:
                if bridge._voice_mic_gesture_start_failed:
                    bridge._reject_rc003_voice_start_locked()
                elif bridge._voice_mic_gesture_audio_stopped:
                    bridge._logger.info(
                        "voice continuation audio start ignored until physical release"
                    )
                else:
                    bridge._voice_mic_gesture_audio_started = True
                    bridge._logger.info(
                        "voice audio start matched current multi-source gesture"
                    )
            elif not bridge._voice_shortcut.controller.active:
                bridge._logger.info("voice audio start used as microphone trigger")
                if bridge._begin_voice_mic_gesture("audio_started"):
                    started = bridge._start_host_for_voice_gesture_locked(
                        send_device_open=False, app_voice_target=app_voice_target
                    )
                    if not started and not bridge._rc003_mic_close_pending:
                        _abort_voice_audio_start_locked(bridge,
                            "voice host start failed after audio started"
                        )
                    bridge._voice_audio_start_fallback_pending = (
                        bridge._voice_shortcut.controller.active or bridge._doubao_session.busy
                    )
    elif isinstance(event, AudioStopped):
        bridge._diagnostic_trace.emit(
            "audio_stopped",
            **bridge._diagnostic_trace.current_context(),
            reason=event.reason if event.reason is not None else -1,
        )
        detection_handled, _ = bridge._handle_key_detection_mic_event(
            "audio_stopped",
            "audio_started",
        )
        if detection_handled:
            bridge._logger.info(
                "key detection mic audio stopped; voice state unchanged"
            )
            return
        with bridge._voice_shortcut.lock:
            if not bridge._accepts_ble_callback(_ble_generation):
                return
            if (
                not bridge._voice_audio_stream_active
                and bridge._voice_audio_stop_processed
            ):
                bridge._logger.info("voice duplicate audio stop ignored")
                return
            runtime_voice_was_active = bridge._runtime_voice_active
            if voice_route.uses_local(bridge._config):
                _finish_local_audio_locked(bridge)
                return
            bridge._doubao_session.cancel_current()
            bridge._voice_audio_stream_active = False
            bridge._voice_audio_session_id = 0
            bridge._voice_audio_stop_processed = True
            bridge._voice_pcm_forwarding_enabled = False
            bridge._voice_pcm_min_arrival_sequence = None
            bridge._set_runtime_voice_active(False)
            bridge._app_voice_startup = None
            app_recording = bridge._voice_shortcut.app_recording
            doubao_attempt = bridge._active_doubao_attempt_locked()
            defer_doubao_diagnostic = doubao_attempt is not None
            output_failed = False
            if doubao_attempt is None:
                flush_result = (
                    bridge._flush_app_voice_tail("application voice audio stop")
                    if bridge._voice_shortcut.active_backend == app_voice_controls.BACKEND
                    else bridge._voice_audio.flush("audio stop")
                )
                output_failed = not flush_result.ok
                if app_recording is not None and output_failed:
                    app_recording.audio_failed = True
                if flush_result.error is not None:
                    bridge._logger.error(
                        "voice playback flush completed with failure: %s",
                        flush_result.error,
                    )
            bridge._logger.info("voice audio stopped")
            stats = bridge._voice_audio.stats.summary()
            bridge._diagnostic_trace.emit(
                "audio_summary",
                **bridge._diagnostic_trace.current_context(),
                frames=int(stats["frames"]),
                samples=int(stats["samples"]),
                audio_ms=float(stats["audio_ms"]),
                peak=int(stats["peak"]),
                result=str(stats["result"]),
            )
            bridge._logger.info(
                "voice PCM summary: frames=%s samples=%s audio_ms=%.0f "
                "peak=%s rms=%.1f mean_abs=%.1f mean=%.1f "
                "clipped=%s(%.3f%%) zero_crossings=%s result=%s",
                stats["frames"],
                stats["samples"],
                stats["audio_ms"],
                stats["peak"],
                stats["rms"],
                stats["mean_abs"],
                stats["mean"],
                stats["clipped_samples"],
                stats["clipped_pct"],
                stats["zero_crossings"],
                stats["result"],
            )
            timing_snapshot = getattr(
                bridge._voice_audio.sink, "timing_snapshot", None
            )
            if callable(timing_snapshot):
                timing = timing_snapshot()
                bridge._logger.info(
                    "voice playback timing: open_ms=%.2f writes=%s "
                    "last_write_ms=%.2f max_write_ms=%.2f underflows=%s",
                    timing.open_elapsed_ms,
                    timing.write_count,
                    timing.last_write_elapsed_ms,
                    timing.max_write_elapsed_ms,
                    timing.underflow_count,
            )
            bridge._voice_audio_start_fallback_pending = False
            bridge._voice_raw_input_trigger_pending = False
            bridge._rc003_mic_close_pending = False
            if bridge._voice_mic_gesture_active:
                bridge._voice_mic_gesture_audio_started = False
                bridge._voice_mic_gesture_audio_stopped = True
            if app_recording is not None and bridge._voice_shortcut.controller.active:
                # The BLE audio stream can end before the input key-up. An
                # audio stop alone cannot authorize native completion.
                bridge._await_app_recording_release_locked(app_recording)
                return
            action = bridge._voice_shortcut.controller.on_audio_stopped()
            if doubao_attempt is not None and action is not None:
                action_applied = bridge._request_active_doubao_cleanup_locked(
                    doubao_attempt,
                    reason="audio stop",
                )
            else:
                action_applied = (
                    True if action is None else bridge._voice_shortcut.apply(action)
                )
            if action is None or action_applied:
                bridge._cancel_voice_hold_watchdog_locked()
            if action is not None and not action_applied:
                # Same rule as _cleanup_once(): on_audio_stopped() already
                # cleared the controller's pending state before we knew
                # whether the closing key-up actually delivered. A failure
                # here must not
                # be recorded as a clean close - restore the owed state and
                # fail closed by requesting a reconnect, the same way a BLE
                # disconnect or a playback write failure does (XRBM-019
                # review round 1 P1 #4).
                bridge._voice_shortcut.controller.restore_pending(action)
                bridge._logger.info(
                    "voice closing action failed to fully deliver; state retained, "
                    "requesting reconnect"
                )
                bridge._supervisor.request_reconnect()
            else:
                if (
                    bridge._voice_mic_gesture_active
                    and bridge._voice_mic_gesture_audio_stopped
                    and not bridge._voice_mic_gesture_sources_down
                ):
                    bridge._finish_voice_mic_gesture()
            native_doubao = (doubao_attempt is not None
                             and doubao_attempt.snapshot.keyboard_target is not None)
            if native_doubao:
                if runtime_voice_was_active:
                    bridge._set_runtime_voice_result(
                        bridge_runtime_status.VOICE_RUNTIME_FINISHING if action_applied
                        else bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED,
                        provider=voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
                    )
            elif runtime_voice_was_active:
                wetype_result_recorded = bridge._voice_shortcut.record_audio_result(
                    int(stats["frames"]), failed=output_failed
                )
                if action is not None and not action_applied:
                    bridge._set_runtime_voice_result(
                        bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED
                    )
                elif wetype_result_recorded:
                    pass
                elif output_failed:
                    bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_OUTPUT_WRITE_FAILED)
                elif stats["frames"] > 0:
                    bridge._set_runtime_voice_result(
                        bridge_runtime_status.VOICE_RUNTIME_SUCCESS
                    )
                else:
                    bridge._set_runtime_voice_result(
                        bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY
                    )
            observation = bridge._log_voice_submission_observation()
            text_changed = bool(
                observation is not None
                and observation.text_delta is not None
                and observation.text_delta > 0
            )
            if text_changed:
                attempt_result = "text_changed"
            elif (
                bridge._voice_shortcut.ui_confirmation == "confirmed"
                and stats["frames"] > 0
            ):
                attempt_result = "host_confirmed_audio_ok"
            else:
                attempt_result = "unknown"
            if not defer_doubao_diagnostic:
                bridge._finish_voice_diagnostic_attempt(
                    attempt_result,
                    frames=int(stats["frames"]),
                    samples=int(stats["samples"]),
                    audio_signal=bool(stats["frames"] > 0),
                )
            bridge._apply_pending_voice_settings_if_idle_locked()


def _finish_local_audio_locked(bridge) -> None:
    bridge._voice_audio_stream_active = False
    bridge._voice_audio_session_id = 0
    bridge._voice_audio_stop_processed = True
    bridge._voice_audio_start_fallback_pending = False
    bridge._voice_raw_input_trigger_pending = False
    bridge._rc003_mic_close_pending = False
    bridge._voice_mic_gesture_audio_started = False
    bridge._voice_mic_gesture_audio_stopped = True
    bridge._cancel_voice_hold_watchdog_locked()
    bridge._set_runtime_voice_active(False)
    if bridge._local_recording:
        bridge._local_recording = False
        bridge._local_voice.finish()
    if not bridge._voice_mic_gesture_sources_down:
        bridge._finish_voice_mic_gesture()
    bridge._apply_pending_voice_settings_if_idle_locked()


def start_host_for_voice_gesture_locked(
    bridge, *, send_device_open: bool = True, app_voice_target=None
) -> bool:
    if voice_route.uses_local(bridge._config):
        if not bridge._local_voice.begin():
            bridge._reject_rc003_voice_start_locked()
            # A control-only press has no physical release or AUDIO_STOP
            # to clear a rejected start. Keep real held/streaming gestures.
            if (not bridge._voice_mic_gesture_sources_down
                    and not bridge._voice_audio_stream_active
                    and not bridge._rc003_mic_close_pending):
                bridge._finish_voice_mic_gesture()
            return False
        bridge._local_recording = True
        bridge._set_runtime_voice_active(True)
        if not bridge._arm_voice_hold_watchdog_locked():
            bridge._force_voice_hold_release_locked("local voice watchdog unavailable")
            return False
        if send_device_open and bridge._ble_session is not None:
            bridge._ble_session.send_mic_open_threadsafe()
        return True
    started = bridge._handle_mic_button_pressed(send_device_open=send_device_open,
                                             app_voice_target=app_voice_target)
    if not started and bridge._configured_voice_hotkey_backend() == _VOICE_HOTKEY_BACKEND_DOUBAO:
        bridge._reject_rc003_voice_start_locked()
    return started


def reject_rc003_voice_start_locked(bridge) -> None:
    bridge._voice_mic_gesture_start_failed = True
    bridge._voice_pcm_forwarding_enabled = False
    if (
        bridge._voice_audio_stream_active
        and bridge._ble_session is not None
        and not bridge._rc003_mic_close_pending
    ):
        # Keep the stream owned until AUDIO_STOP acknowledges the close.
        bridge._rc003_mic_close_pending = True
        bridge._ble_session.send_mic_close_threadsafe(session_id=bridge._voice_audio_session_id)


def handle_mic_button_pressed(
    bridge,
    *,
    send_device_open: bool = True,
    app_voice_target=None,
) -> bool:
    """Resolve and open the user-selected output endpoint FIRST; only
    send the hotkey if that succeeds, and only send MIC_OPEN if the
    hotkey itself fully delivered. This is the fail-closed ordering
    XRBM-014 review RETRY P1 #3 (endpoint) and review round 2 P1 #6
    (hotkey) both require: a device streaming audio into Windows
    without the configured hotkey having actually engaged voice typing
    is exactly the "opens after host-trigger failure" defect - so
    failure at either step suppresses MIC_OPEN, not just a missing
    endpoint.
    """

    if chatterfly_control_windows.previous_close_pending():
        bridge._voice_pcm_forwarding_enabled = False
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING,
                                         provider=voice_program_manager.VOICE_PROGRAM_CHATTERFLY)
        return False
    issue = (voice_program_manager.voice_configuration_issue(bridge._config.get("voice_program"))
             if app_voice_target is None else None)
    if issue:
        bridge._logger.warning("voice startup rejected: %s", issue)
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED)
        return False
    provider = voice_program_manager.normalize_voice_program_settings(
        bridge._config.get("voice_program"))["provider"]
    missing_shortcut = (
        app_voice_target is None
        and bridge._remote_profile == remote_selection.RC003_PROFILE
        and provider in {voice_program_manager.VOICE_PROGRAM_WETYPE, voice_program_manager.VOICE_PROGRAM_SOGOU}
        and not config.voice_hotkey_for_provider(bridge._config, provider, trigger="hold")
    )
    if app_voice_target is not None:
        bridge._ensure_voice_diagnostic_attempt(
            effective_hotkey_tokens=(), effective_backend=app_voice_controls.BACKEND)
    else:
        bridge._ensure_voice_diagnostic_attempt(effective_hotkey_tokens=() if missing_shortcut else None)
    if not bridge._accept_input_events or not bridge._accept_ble_events:
        bridge._voice_pcm_forwarding_enabled = False
        bridge._finish_voice_diagnostic_attempt(
            "failed_before_send", reason="input_unavailable"
        )
        return False

    if bridge._ble_session is None:
        bridge._voice_pcm_forwarding_enabled = False
        bridge._logger.info("voice ignored: BLE voice session is not connected")
        bridge._finish_voice_diagnostic_attempt(
            "failed_before_send", reason="ble_unavailable"
        )
        return False

    if bridge._voice_shortcut.pending_tokens is not None:
        if not bridge._voice_shortcut.release_pending():
            bridge._voice_pcm_forwarding_enabled = False
            bridge._set_runtime_voice_result(
                bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED
            )
            bridge._logger.info(
                "voice failing closed: an earlier hotkey release is still pending"
            )
            bridge._finish_voice_diagnostic_attempt(
                "failed_before_send", reason="previous_release_pending"
            )
            return False
        bridge._voice_shortcut.pending_tokens = None

    if app_voice_target is not None:
        if _start_app_voice_hold_locked(bridge, app_voice_target, send_device_open):
            return True
        bridge._reject_rc003_voice_start_locked()
        return False

    if missing_shortcut:
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_SHORTCUT_MISSING)
        bridge._finish_voice_diagnostic_attempt("failed_before_send", reason="shortcut_missing")
        return False

    if (
        bridge._remote_profile == remote_selection.RC003_PROFILE
        and bridge._configured_voice_hotkey_backend()
        == _VOICE_HOTKEY_BACKEND_DOUBAO
    ):
        return bridge._begin_rc003_doubao_attempt_locked(
            send_device_open=send_device_open
        )

    bridge._voice_pcm_min_arrival_sequence = None
    if not bridge._voice_audio.open():
        bridge._voice_pcm_forwarding_enabled = False
        bridge._set_runtime_voice_result(
            bridge_runtime_status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED
        )
        bridge._logger.info(
            "voice failing closed: no usable output endpoint; hotkey/MIC_OPEN suppressed"
        )
        bridge._finish_voice_diagnostic_attempt(
            "failed_before_send", reason="output_open_failed"
        )
        return False

    if not bridge._wait_for_sogou_voice_process():
        bridge._voice_pcm_forwarding_enabled = False
        bridge._set_runtime_voice_result(
            bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED
        )
        bridge._logger.info(
            "voice failing closed: Sogou voice process is not ready; "
            "hotkey/MIC_OPEN suppressed"
        )
        bridge._finish_voice_diagnostic_attempt(
            "failed_before_send", reason="provider_not_ready"
        )
        return False

    bridge._capture_voice_focus_before()
    bridge._chatterfly_send_device_open = send_device_open
    action = bridge._voice_shortcut.controller.on_mic_button_pressed()
    action_delivered = bridge._voice_shortcut.apply(action)
    if not action_delivered:
        bridge._voice_focus_before = None
        bridge._voice_focus_provider = ""
        bridge._voice_focus_submit_method = ""
        bridge._voice_pcm_forwarding_enabled = False
        bridge._set_runtime_voice_result(
            bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED
        )
        # Nothing physically landed (win32_input.py's own batching already
        # rolled back any partial key-down), so clear the logical hold
        # without attempting a second delivery.
        bridge._voice_shortcut.controller.cancel_pending()
        bridge._logger.info(
            "voice failing closed: host hotkey delivery failed; device command suppressed"
        )
        bridge._finish_voice_diagnostic_attempt(
            "failed_after_send", reason="hotkey_delivery_failed"
        )
        return False

    if bridge._configured_voice_hotkey_backend() == _VOICE_HOTKEY_BACKEND_CHATTERFLY:
        bridge._voice_pcm_forwarding_enabled = False
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED)
        if not bridge._arm_voice_hold_watchdog_locked():
            bridge._force_voice_hold_release_locked("voice hold safety timer unavailable")
            return False
        return True  # The owned IPC observer, not the acknowledgement, enables PCM.

    bridge._voice_pcm_forwarding_enabled = True
    bridge._diagnostic_trace.emit(
        "hotkey_sent",
        **bridge._diagnostic_trace.current_context(),
        backend=bridge._configured_voice_hotkey_backend(),
    )
    bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_ACTIVE)
    bridge._set_runtime_voice_active(True)
    if not bridge._arm_voice_hold_watchdog_locked():
        bridge._force_voice_hold_release_locked(
            "voice hold safety timer unavailable"
        )
        return False
    if send_device_open and bridge._ble_session is not None:
        bridge._ble_session.send_mic_open_threadsafe()
    return True


def _start_app_voice_hold_locked(bridge, target, send_device_open):
    provider = target.preset.provider
    bridge._voice_pcm_forwarding_enabled = False
    bridge._voice_pcm_min_arrival_sequence = None
    if not workbuddy_voice.cable_selected(bridge._config) or not bridge._voice_audio.open():
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED,
                                       provider=provider)
        bridge._finish_voice_diagnostic_attempt("failed_before_send", reason="application_voice_output")
        return False
    try:
        watch = target.capture_watch()
    except OSError:
        watch = None
    if watch is None or not target.can_press():
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED,
                                       provider=provider)
        bridge._finish_voice_diagnostic_attempt("failed_before_send", reason="application_voice_not_ready")
        return False
    bridge._voice_focus_before = None
    bridge._voice_audio.stats.reset()
    bridge._voice_shortcut.controller.on_mic_button_pressed()
    started = bridge._voice_shortcut.start_app_recording(
        target, operation_id=getattr(bridge, "_voice_operation_id", None),
        cancelled=lambda: not bridge._accept_ble_events or bridge._ble_session is None)
    if not started:
        bridge._voice_shortcut.controller.cancel_pending()
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED,
                                       provider=provider)
        bridge._finish_voice_diagnostic_attempt("failed_after_send", reason="application_voice_start")
        return False
    if not bridge._arm_voice_hold_watchdog_locked():
        bridge._force_voice_hold_release_locked("application hold safety timer unavailable")
        return False
    startup = workbuddy_voice.PendingStart(watch)
    bridge._app_voice_startup = startup
    try:
        threading.Thread(target=bridge._await_app_voice_capture,
                         args=(startup, send_device_open), daemon=True).start()
    except RuntimeError:
        bridge._app_voice_startup = None
        bridge._force_voice_hold_release_locked("application capture observer unavailable")
        return False
    return True


def await_app_voice_capture(bridge, startup, send_device_open):
    deadline = time.monotonic() + workbuddy_voice.START_TIMEOUT_SECONDS
    while True:
        now = time.monotonic()
        startup.watch.poll(now)
        with bridge._voice_shortcut.lock:
            if bridge._app_voice_startup is not startup:
                return
            app_recording = bridge._voice_shortcut.app_recording
            if app_recording is None:
                return
            provider = app_recording.target.preset.provider
            if not app_recording.can_continue():
                bridge._release_hold_voice_on_physical_release_locked("native voice focus lost")
                bridge._reject_rc003_voice_start_locked()
                return
            if startup.watch.status == "tracking":
                bridge._app_voice_startup = None
                if not app_recording.confirm_capture(startup.watch.identity):
                    bridge._release_hold_voice_on_physical_release_locked("application capture changed")
                    bridge._reject_rc003_voice_start_locked()
                    return
                writer = bridge._voice_audio.writer
                if writer is None or (startup.samples and not writer.submit(startup.samples)):
                    bridge._release_hold_voice_on_physical_release_locked("application playback unavailable")
                    bridge._reject_rc003_voice_start_locked()
                    bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED,
                                                   provider=provider)
                    return
                bridge._set_runtime_voice_active(True)
                bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
                                               provider=provider)
                bridge._voice_pcm_forwarding_enabled = True
                if (send_device_open and not bridge._voice_audio_stream_active
                        and bridge._ble_session is not None):
                    bridge._ble_session.send_mic_open_threadsafe()
                break
            if now >= deadline:
                observation = getattr(startup.watch, "observation", {})
                log_diagnostic(bridge._logger, "capture_observation", failure=True,
                               operation_id=getattr(bridge, "_voice_operation_id", None),
                               provider=provider, state=startup.watch.status,
                               **(observation if isinstance(observation, dict) else {}))
                bridge._app_voice_startup = None
                bridge._release_hold_voice_on_physical_release_locked("application capture timeout")
                bridge._reject_rc003_voice_start_locked()
                bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED,
                                               provider=provider)
                return
        time.sleep(chromecast_host_activity.STARTUP_POLL_SECONDS)

    while not app_recording.focus.closed.wait(.05):
        if app_recording.can_continue() and not startup.watch.poll(time.monotonic()):
            continue
        with bridge._voice_shortcut.lock:
            if (bridge._voice_shortcut.app_recording is app_recording
                    and bridge._voice_shortcut.controller.active):
                bridge._release_hold_voice_on_physical_release_locked("native voice target lost")
                bridge._reject_rc003_voice_start_locked()
        return


def await_app_recording_release_locked(bridge, recording):
    def cancel_without_release():
        with bridge._voice_shortcut.lock:
            if (bridge._voice_shortcut.app_recording is recording
                    and bridge._voice_shortcut.controller.active):
                bridge._release_hold_voice_on_physical_release_locked("native voice audio ended")

    timer = threading.Timer(.5, cancel_without_release)
    timer.daemon = True
    try:
        timer.start()
    except RuntimeError:
        bridge._release_hold_voice_on_physical_release_locked("native voice release timer unavailable")


def _abort_voice_audio_start_locked(bridge, reason: str) -> None:
    bridge._voice_audio_stream_active = False
    bridge._voice_audio_stop_processed = True
    bridge._voice_audio_start_fallback_pending = False
    bridge._voice_raw_input_trigger_pending = False
    bridge._voice_pcm_forwarding_enabled = False
    bridge._set_runtime_voice_active(False)
    flush_result = bridge._voice_audio.flush(reason)
    if flush_result.error is not None:
        bridge._logger.error(
            "voice audio start rollback flush failed: %s",
            flush_result.error,
        )
    if bridge._voice_mic_gesture_active:
        bridge._voice_mic_gesture_audio_started = False
        bridge._voice_mic_gesture_audio_stopped = True
        if not bridge._voice_mic_gesture_sources_down:
            bridge._finish_voice_mic_gesture()


def wait_for_sogou_voice_process(bridge) -> bool:
    provider_settings = voice_program_manager.normalize_voice_program_settings(
        bridge._config.get("voice_program")
    )
    if provider_settings["provider"] != voice_program_manager.VOICE_PROGRAM_SOGOU:
        return True
    ready = voice_program_manager.wait_for_sogou_voice_process(timeout=0.6)
    if ready:
        bridge._logger.info("voice program: Sogou voice process ready")
    else:
        bridge._logger.warning("voice program: Sogou voice process is not running")
    return ready


def prepare_doubao_voice_physicalizer(
    bridge, doubao_process_ready_timeout_seconds,
    tokens: Tuple[str, ...],
    *,
    cancel_event: Optional[threading.Event] = None,
) -> bool:
    try:
        vk_codes = tuple(win32_keys.resolve_vk_codes(tokens))
    except win32_keys.UnknownKeyTokenError:
        bridge._logger.exception(
            "Doubao voice physicalizer rejected an unknown hotkey token"
        )
        return False
    # ActivateProfile can finish before ImeService.exe is created. Only
    # the asynchronous RC003 attempt may wait here; synchronous callers
    # retain their non-waiting behavior. Never retry a hook/permission/
    # version failure, or resend a shortcut while waiting for the host.
    deadline = time.monotonic() + doubao_process_ready_timeout_seconds
    waiting_logged = False
    while cancel_event is None or not cancel_event.is_set():
        if bridge._voice_shortcut.doubao_physicalizer.start(vk_codes):
            bridge._logger.info(
                "Doubao voice physicalizer ready for configured shortcut"
            )
            return True
        if (
            cancel_event is None
            or bridge._voice_shortcut.doubao_physicalizer.status != "unavailable"
            or bridge._voice_shortcut.doubao_physicalizer.error != "ImeService.exe is not running"
        ):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not waiting_logged:
            bridge._logger.info("Waiting for Doubao process after profile activation")
            waiting_logged = True
        if cancel_event.wait(min(_DOUBAO_HOST_READY_POLL_SECONDS, remaining)):
            return False
        if time.monotonic() >= deadline:
            break
    bridge._logger.warning(
        "Doubao voice physicalizer unavailable: status=%s error=%s",
        bridge._voice_shortcut.doubao_physicalizer.status,
        bridge._voice_shortcut.doubao_physicalizer.error or "unknown",
    )
    return False
