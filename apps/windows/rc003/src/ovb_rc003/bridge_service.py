"""Run and stop the receiver, publish status and coordinate disconnect cleanup."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import List, Optional

from . import __version__
from . import (
    bridge_runtime_status,
    chatterfly_control_windows,
    connection_supervisor,
    element_navigation_runtime,
    logging_setup,
    remote_selection,
    voice_program_manager,
    voice_route,
)
from .voice_shortcut_session import _VOICE_HOTKEY_BACKEND_DOUBAO


class CleanupIncompleteError(RuntimeError):
    """Raised when an owned BLE/audio or process-input resource stays live."""


_RUNTIME_STATUS_HEARTBEAT_SECONDS = 5.0


def initialize_status(bridge) -> None:
    bridge._runtime_identity = bridge_runtime_status.current_runtime_identity(
        __version__
    )
    bridge._runtime_status_lock = threading.Lock()
    bridge._runtime_connection_state = (
        bridge_runtime_status.BridgeConnectionState.WAITING_FOR_DEVICE
    )
    bridge._runtime_raw_input_state = "starting"
    bridge._runtime_hid_tap_state = "starting"
    bridge._runtime_voice_key_physicalizer_state = "starting"
    bridge._runtime_last_button_at: Optional[float] = None
    bridge._runtime_button_presses: set[tuple[str, str]] = set()
    bridge._runtime_complete_button_received = False


def initialize_observations(bridge) -> None:
    bridge._runtime_last_button_source = ""
    bridge._runtime_voice_active = False
    bridge._runtime_voice_state = bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED
    bridge._runtime_voice_provider = ""
    bridge._runtime_voice_updated_at: Optional[float] = None
    bridge._runtime_battery_level: Optional[int] = None
    bridge._runtime_last_button_publish_monotonic = 0.0


def initialize_supervisor(bridge) -> None:
    bridge._event_loop = asyncio.get_event_loop()
    # Physical input belongs to the bridge-worker lifetime, not to one BLE
    # connection attempt. BLE callbacks have their own generation gate.
    bridge._accept_input_events = True
    bridge._accept_ble_events = False
    bridge._ble_callback_generation = 0

    bridge._supervisor = connection_supervisor.ConnectionSupervisor(
        connect=bridge._connect_once,
        cleanup=bridge._cleanup_once,
        retry_delay=float(bridge._config.get("retry_delay", 2.0)),
        max_retry_delay=float(bridge._config.get("max_retry_delay", 60.0)),
        logger=bridge._logger,
        loop=bridge._event_loop,
        prepare=bridge._prepare_connection,
        retry_cleanup_on=(CleanupIncompleteError,),
    )


async def run_forever(bridge) -> None:
    heartbeat = bridge._event_loop.create_task(
        _runtime_status_heartbeat(bridge)
    )
    try:
        bridge._sync_navigation_prewarm()
        element_navigation_runtime.set_prewarm_source(bridge._navigation_prewarm)
        if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
            await bridge._chromecast_runtime.run()
            return
        bridge._start_input_channels()
        await bridge._supervisor.run_forever()
    finally:
        element_navigation_runtime.set_prewarm_source(None)
        try:
            if bridge._remote_profile != remote_selection.CHROMECAST_PROFILE:
                bridge._stop_input_channels()
        finally:
            element_navigation_runtime.clear_diagnostic_trace(bridge._diagnostic_trace)
            bridge._diagnostic_trace.close()
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)


async def stop(bridge) -> None:
    bridge._local_voice.cancel()
    if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
        await bridge._chromecast_runtime.stop()
        return
    await bridge._supervisor.stop()


def request_connection_retry_now(bridge) -> None:
    if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
        return  # No unsolicited, repeated UAC prompts or cross-device retry.
    bridge._logger.info("manual reconnect requested; waking retry backoff")
    bridge._supervisor.request_retry_now()


async def _runtime_status_heartbeat(bridge) -> None:
    waiting_for_close = False
    while True:
        bridge._expire_device_mic_capture()
        pending = (chatterfly_control_windows.previous_close_pending()
                   and not voice_route.uses_local(bridge._config))
        if pending != waiting_for_close:
            waiting_for_close = pending
            if pending:
                bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING,
                                                 provider=voice_program_manager.VOICE_PROGRAM_CHATTERFLY)
            elif bridge._current_voice_runtime_state() == bridge_runtime_status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING:
                bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED)
        bridge._publish_runtime_status()
        await asyncio.sleep(_RUNTIME_STATUS_HEARTBEAT_SECONDS)
        if (bridge._remote_profile == remote_selection.RC003_PROFILE
                and bridge._runtime_connection_state == bridge_runtime_status.BridgeConnectionState.CONNECTED
                and bridge._ble_session is not None and not bridge._xiaomi_recovery_pending
                and await bridge._xiaomi_input_recovery_due()):
            # The supervisor closes voice subscriptions before any device change.
            bridge._xiaomi_recovery_pending = True
            bridge._supervisor.request_reconnect()


def publish_runtime_status(
    bridge,
    state: Optional[bridge_runtime_status.BridgeConnectionState] = None,
) -> None:
    with bridge._runtime_status_lock:
        if state is not None:
            bridge._runtime_connection_state = state
        if (
            bridge._runtime_connection_state
            is not bridge_runtime_status.BridgeConnectionState.CONNECTED
        ):
            bridge._runtime_battery_level = None
            bridge._runtime_button_presses.clear()
            bridge._runtime_complete_button_received = False
        try:
            runtime = getattr(bridge, "_chromecast_runtime", None)
            voice_host = getattr(runtime, "voice_host", None)
            client = getattr(runtime, "client", None)
            bridge_runtime_status.publish_status(
                bridge._config_root,
                bridge._runtime_connection_state,
                identity=bridge._runtime_identity,
                raw_input_state=bridge._runtime_raw_input_state,
                hid_tap_state=bridge._runtime_hid_tap_state,
                voice_key_physicalizer_state=(
                    bridge._runtime_voice_key_physicalizer_state
                ),
                last_button_at=bridge._runtime_last_button_at,
                complete_button_received=bridge._runtime_complete_button_received,
                last_button_source=bridge._runtime_last_button_source,
                voice_active=bridge._runtime_voice_active,
                voice_runtime_state=bridge._runtime_voice_state,
                voice_runtime_provider=bridge._runtime_voice_provider,
                voice_runtime_updated_at=bridge._runtime_voice_updated_at,
                battery_level=bridge._runtime_battery_level,
                chromecast_limited_hold=(
                    getattr(voice_host, "limited_hold", False) is True
                    and bridge._remote_profile == remote_selection.CHROMECAST_PROFILE
                    and client is not None and voice_host.client is client
                    and not runtime.stopping.is_set() and not voice_host.stopping.is_set()
                    and client.identity.entity == bridge._selected_remote_key
                ),
            )
        except (OSError, ValueError):
            bridge._logger.exception(
                "bridge runtime status update failed: state=%s",
                bridge._runtime_connection_state.value,
            )


def set_runtime_input_state(
    bridge,
    *,
    raw_input_state: Optional[str] = None,
    hid_tap_state: Optional[str] = None,
    voice_key_physicalizer_state: Optional[str] = None,
) -> None:
    with bridge._runtime_status_lock:
        previous_ready = bridge_runtime_status.button_receiver_usable(
            bridge._remote_profile, raw_input_state=bridge._runtime_raw_input_state,
            hid_tap_state=bridge._runtime_hid_tap_state,
            voice_key_physicalizer_state=bridge._runtime_voice_key_physicalizer_state,
        )
        if raw_input_state is not None:
            bridge._runtime_raw_input_state = str(raw_input_state)
        if hid_tap_state is not None:
            bridge._runtime_hid_tap_state = str(hid_tap_state)
        if voice_key_physicalizer_state is not None:
            bridge._runtime_voice_key_physicalizer_state = str(
                voice_key_physicalizer_state
            )
        ready = bridge_runtime_status.button_receiver_usable(
            bridge._remote_profile, raw_input_state=bridge._runtime_raw_input_state,
            hid_tap_state=bridge._runtime_hid_tap_state,
            voice_key_physicalizer_state=bridge._runtime_voice_key_physicalizer_state,
        )
        if ready != previous_ready:
            # A previous receiver must not confirm the newly ready path.
            bridge._runtime_last_button_at = None
            bridge._runtime_button_presses.clear()
            bridge._runtime_complete_button_received = False
            bridge._runtime_last_button_source = ""
            bridge._runtime_last_button_publish_monotonic = 0.0
    bridge._publish_runtime_status()


def set_runtime_voice_active(bridge, active: bool) -> None:
    active = bool(active)
    with bridge._runtime_status_lock:
        if active == bridge._runtime_voice_active:
            return
        bridge._runtime_voice_active = active
    bridge._publish_runtime_status()


def set_runtime_voice_result(
    bridge,
    state: str,
    *,
    provider: Optional[str] = None,
) -> None:
    resolved_provider = provider
    if resolved_provider is None:
        resolved_provider = str(
            voice_program_manager.normalize_voice_program_settings(
                bridge._config.get("voice_program")
            )["provider"]
        )
    with bridge._runtime_status_lock:
        previous_state = getattr(bridge, '_runtime_voice_state', 'not_tested')
        previous_provider = getattr(bridge, '_runtime_voice_provider', '')
        bridge._runtime_voice_state = str(state)
        bridge._runtime_voice_provider = str(resolved_provider)
        bridge._runtime_voice_updated_at = time.time()
    bridge._publish_runtime_status()
    trace = getattr(bridge, '_diagnostic_trace', None)
    failed = state in {bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED,
                       bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED,
                       bridge_runtime_status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING,
                       bridge_runtime_status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED,
                       bridge_runtime_status.VOICE_RUNTIME_OUTPUT_WRITE_FAILED}
    if not failed and (previous_state, previous_provider) != (str(state), str(resolved_provider)):
        logging_setup.log_diagnostic(getattr(bridge, '_logger', None), 'voice_result',
                                     operation_id=getattr(bridge, '_voice_operation_id', None),
                                     state=str(state), previous_state=previous_state,
                                     provider=str(resolved_provider))
    if ((previous_state, previous_provider) != (str(state), str(resolved_provider))
            and failed):
        bridge._logger.warning("Voice runtime failed: state=%s provider=%s", state, resolved_provider,
                             extra={"failure_key": f"voice:{resolved_provider}:{state}",
                                    'diagnostic_event': dict(event='voice_result',
                                        operation_id=getattr(bridge, '_voice_operation_id', None),
                                        state=str(state), previous_state=previous_state,
                                        provider=str(resolved_provider))})
    if (state == bridge_runtime_status.VOICE_RUNTIME_HOST_UNCONFIRMED
            and (previous_state, previous_provider) != (str(state), str(resolved_provider))):
        bridge._logger.info("Voice runtime unconfirmed: state=%s provider=%s; audio received, host capture unknown",
                          state, resolved_provider)
    if trace is not None and (previous_state, previous_provider) != (str(state), str(resolved_provider)):
        try:
            trace.emit('voice_runtime_state', state=str(state), previous_state=previous_state,
                       provider=str(resolved_provider), **trace.current_context())
        except Exception:
            pass  # Diagnostic failures must never change voice state or cleanup.


def observe_complete_button(bridge, button_id, pressed, source) -> None:
    if button_id == "mic" or bridge._runtime_complete_button_received:
        return
    with bridge._runtime_status_lock:
        if bridge._runtime_connection_state is not bridge_runtime_status.BridgeConnectionState.CONNECTED:
            return
        edge = (source, button_id)
        if pressed:
            bridge._runtime_button_presses.add(edge)
            return
        if edge not in bridge._runtime_button_presses:
            return
        bridge._runtime_button_presses.clear()
        bridge._runtime_complete_button_received = True
    bridge._publish_runtime_status()


def record_runtime_button(bridge, event_source: str) -> None:
    now_wall = time.time()
    now_monotonic = time.monotonic()
    with bridge._runtime_status_lock:
        bridge._runtime_last_button_at = now_wall
        bridge._runtime_last_button_source = str(event_source)
        if now_monotonic - bridge._runtime_last_button_publish_monotonic < 0.5:
            return
        bridge._runtime_last_button_publish_monotonic = now_monotonic
    bridge._publish_runtime_status()


def clear_runtime_status(bridge) -> None:
    try:
        bridge_runtime_status.clear_status(
            bridge._config_root,
            pid=os.getpid(),
        )
    except OSError:
        bridge._logger.exception("bridge runtime status cleanup failed")


async def cleanup_once(bridge, doubao_attempt_join_timeout_seconds) -> None:
    """Release one BLE/voice/audio attempt without stopping input."""

    bridge._local_voice.cancel()
    bridge._local_recording = False
    with bridge._runtime_status_lock:
        connection_state = bridge._runtime_connection_state
        bridge._runtime_battery_level = None
    if connection_state is bridge_runtime_status.BridgeConnectionState.CONNECTED:
        bridge._publish_runtime_status(
            bridge_runtime_status.BridgeConnectionState.WAITING_FOR_DEVICE
        )
    elif connection_state is bridge_runtime_status.BridgeConnectionState.CONNECTING:
        bridge._publish_runtime_status(
            bridge_runtime_status.BridgeConnectionState.RETRY_WAIT
        )
    failures: List[str] = []
    with bridge._voice_shortcut.lock:
        bridge._accept_ble_events = False
        bridge._finish_device_mic_capture(publish=False)
        attempt = bridge._doubao_session.cancel_current()
        active_attempt = bridge._active_doubao_attempt_locked()
        cleanup_attempt = active_attempt
        if (
            cleanup_attempt is None
            and attempt is not None
            and (
                attempt.has_cleanup_debt("hotkey")
                or attempt.has_cleanup_debt("playback")
            )
        ):
            cleanup_attempt = attempt
        if cleanup_attempt is not None:
            bridge._voice_shortcut.controller.reset()
            bridge._voice_pcm_forwarding_enabled = False
            bridge._voice_pcm_min_arrival_sequence = None
            bridge._request_active_doubao_cleanup_locked(
                cleanup_attempt,
                reason="connection cleanup",
            )

    doubao_settled = await asyncio.to_thread(
        bridge._doubao_session.wait_current,
        doubao_attempt_join_timeout_seconds,
    )

    try:
        with bridge._voice_shortcut.lock:
            doubao_cleanup_running = bool(
                attempt is not None and attempt.cleanup_worker_running
            )
            bridge._voice_audio_start_fallback_pending = False
            bridge._voice_raw_input_trigger_pending = False
            bridge._voice_audio_stream_active = False
            bridge._voice_audio_stop_processed = False
            bridge._voice_pcm_forwarding_enabled = False
            bridge._voice_pcm_min_arrival_sequence = None
            # Cancel native dictation before flushing or retiring queued audio.
            if bridge._voice_shortcut.app_recording is not None:
                if bridge._voice_shortcut.finish_app_recording():
                    bridge._voice_shortcut.controller.cancel_pending()
            if not doubao_cleanup_running:
                # The flush records any missing audio. Resource ownership
                # depends on whether the writer and sink actually stop.
                bridge._voice_audio.flush("cleanup")
            bridge._rc003_mic_close_pending = False
            bridge._voice_audio_session_id = 0
            bridge._finish_voice_mic_gesture()
            if bridge._voice_shortcut.pending_tokens is not None:
                doubao_release_owned = bool(
                    attempt is not None
                    and attempt.has_cleanup_debt("hotkey")
                    and bridge._voice_shortcut.pending_backend
                    == _VOICE_HOTKEY_BACKEND_DOUBAO
                )
                if doubao_release_owned:
                    bridge._request_active_doubao_cleanup_locked(
                        attempt,
                        reason="connection cleanup",
                    )
                elif bridge._voice_shortcut.release_pending():
                    bridge._voice_shortcut.controller.cancel_pending()
                else:
                    failures.append(
                        "voice hotkey safety release did not fully deliver; state retained"
                    )
            else:
                reset_action = bridge._voice_shortcut.controller.reset()
                if reset_action is not None and not bridge._voice_shortcut.apply(
                    reset_action
                ):
                    # _apply_voice_action() already logged the specific failure.
                    # reset() already cleared the controller's own pending
                    # state before we knew delivery would fail - restore it so
                    # a held shortcut isn't recorded as released while it may
                    # still be physically down (XRBM-019 review round 1 P1 #4).
                    bridge._voice_shortcut.controller.restore_pending(reset_action)
                    failures.append(
                        "voice hotkey release did not fully deliver; state retained"
                    )
            bridge._voice_focus_before = None
            bridge._voice_focus_provider = ""
            bridge._voice_focus_submit_method = ""
            bridge._finish_voice_diagnostic_attempt(
                "unknown",
                reason="connection_cleanup",
            )
    except Exception:
        bridge._logger.exception("cleanup: releasing the voice hotkey failed")
        failures.append("voice hotkey cleanup failed; state retained")

    if not bridge._release_pending_button_inputs():
        failures.append(
            "ordinary button input safety release did not fully deliver; "
            "state retained"
        )

    if bridge._ble_session is not None:
        try:
            await bridge._ble_session.close()
            bridge._ble_session = None
        except Exception:
            bridge._logger.exception("cleanup: closing the BLE session failed")
            failures.append("BLE session did not fully close; owner retained")
            # bridge._ble_session is intentionally NOT cleared here either.

    doubao_cleanup_running = bool(
        attempt is not None and attempt.cleanup_worker_running
    )
    playback_writer_stopped = not doubao_cleanup_running
    if doubao_cleanup_running:
        failures.append(
            "Doubao asynchronous cleanup still owns audio resources"
        )
    elif bridge._voice_audio.writer is not None:
        playback_writer_stopped = bridge._voice_audio.stop_writer()
        if playback_writer_stopped:
            if attempt is not None:
                attempt.resolve_cleanup_debt("playback")
        else:
            failures.append(
                "audio playback writer did not stop; owner retained"
            )

    if bridge._voice_audio.sink is not None and playback_writer_stopped:
        playback = bridge._voice_audio.sink
        try:
            bridge._voice_audio.close_sink()
            if attempt is not None:
                if attempt.release_resource("endpoint", playback):
                    attempt.resolve_cleanup_debt("endpoint")
        except Exception:
            bridge._logger.exception("cleanup: closing audio playback failed")
            failures.append("audio playback did not fully close; owner retained")
            # bridge._voice_audio.sink is intentionally NOT cleared here either -
            # it owns a PortAudio stream; discarding the reference would
            # hide an incompletely closed resource and let a reconnect
            # open a second sink over it (XRBM-019 review round 1 P1
            # #5).

    if attempt is not None and not attempt.settled.is_set():
        failures.append(
            "Doubao attempt cleanup remains unsettled; owner retained"
        )
    elif not doubao_settled and attempt is not None:
        bridge._logger.info(
            "Doubao attempt settled during independent cleanup"
        )

    if not failures:
        with bridge._voice_shortcut.lock:
            bridge._set_runtime_voice_active(False)
            if bridge._current_voice_runtime_state() in bridge_runtime_status.VOICE_RUNTIME_BUSY_STATES:
                bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED)
            bridge._apply_pending_voice_settings_if_idle_locked()

    bridge._logger.info("cleanup: attempted release of hotkey state and BLE/HID/audio")

    if failures:
        raise CleanupIncompleteError(
            "cleanup could not release all owned resources: " + "; ".join(failures)
        )


def on_disconnected(bridge, *, _ble_generation: Optional[int] = None) -> None:
    if not bridge._accepts_ble_callback(_ble_generation):
        return
    bridge._local_voice.cancel()
    bridge._publish_runtime_status(
        bridge_runtime_status.BridgeConnectionState.WAITING_FOR_DEVICE
    )
    with bridge._voice_shortcut.lock:
        bridge._finish_device_mic_capture(publish=False)
    bridge._logger.info("BLE reported disconnected; requesting reconnect")
    bridge._supervisor.request_reconnect()


def on_session_error(
    bridge,
    exc: BaseException,
    *,
    _ble_generation: Optional[int] = None,
) -> None:
    if not bridge._accepts_ble_callback(_ble_generation):
        return
    bridge._local_voice.cancel()
    bridge._publish_runtime_status(
        bridge_runtime_status.BridgeConnectionState.RETRY_WAIT
    )
    bridge._logger.info("ATVV protocol error, requesting reconnect: %s", exc)
    bridge._supervisor.request_reconnect()
