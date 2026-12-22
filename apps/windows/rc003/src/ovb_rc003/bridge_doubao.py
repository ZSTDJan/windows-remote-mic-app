"""Coordinate an asynchronous Doubao recording attempt, cancellation and host cleanup."""

from __future__ import annotations

import sys
import time
from typing import Optional

from . import bridge_settings
from . import (
    audio_output,
    bridge_runtime_status,
    chromecast_host_activity,
    doubao_voice_keyboard,
    rc003_doubao_session,
    remote_selection,
    voice_controller,
    voice_program_manager,
    wetype_control_windows,
    win32_keys,
)
from .voice_shortcut_session import _VOICE_HOTKEY_BACKEND_DOUBAO


_DOUBAO_HOST_READY_TIMEOUT_SECONDS = 3.0
_DOUBAO_HOST_READY_POLL_SECONDS = 0.05


def initialize(bridge) -> None:
    bridge._doubao_session = rc003_doubao_session.DoubaoSessionCoordinator()
    bridge._doubao_keyboard_host = doubao_voice_keyboard.KeyboardHost(report=bridge._log_keyboard_failure)
    bridge._doubao_capture_watch_factory = lambda target_pid: (
        chromecast_host_activity.CaptureWatch(
            reader=lambda: chromecast_host_activity.read_doubao_capture_for_pid(
                target_pid
            ),
            fast_start=True,
        )
    )


def active_doubao_attempt_locked(
    bridge,
) -> Optional[rc003_doubao_session.DoubaoAttempt]:
    attempt = bridge._doubao_session.current
    if (
        bridge._remote_profile == remote_selection.RC003_PROFILE
        and attempt is not None
        and attempt.is_active()
    ):
        return attempt
    return None


def request_active_doubao_cleanup_locked(
    bridge,
    attempt: rc003_doubao_session.DoubaoAttempt,
    *,
    reason: str,
) -> bool:
    if attempt.has_cleanup_debt("active_session"):
        attempt.replace_cleanup_debt(
            "active_session",
            "hotkey",
            "playback",
        )
    elif attempt.resource("keyboard") is not None:
        attempt.add_cleanup_debts("hotkey")
    bridge._voice_shortcut.pending_tokens = attempt.snapshot.tokens
    bridge._voice_shortcut.pending_backend = _VOICE_HOTKEY_BACKEND_DOUBAO
    bridge._voice_shortcut.active_backend = _VOICE_HOTKEY_BACKEND_DOUBAO
    started = bridge._doubao_session.request_cleanup(
        attempt,
        lambda owned: bridge._run_active_doubao_cleanup(owned, reason=reason),
    )
    if not started and not attempt.cleanup_worker_running:
        bridge._voice_shortcut.schedule_release_retry()
        bridge._supervisor.request_reconnect()
    return started or attempt.cleanup_worker_running


def run_active_doubao_cleanup(
    bridge,
    attempt: rc003_doubao_session.DoubaoAttempt,
    *,
    reason: str,
) -> None:
    debts = attempt.cleanup_debt_snapshot()
    native_keyboard = attempt.snapshot.keyboard_target is not None
    generation = (None if native_keyboard else bridge._voice_shortcut.control_generation(
        _VOICE_HOTKEY_BACKEND_DOUBAO))
    output_failed = getattr(bridge._voice_audio.writer, "failure", None) is not None
    if "playback" in debts:
        writer = bridge._voice_audio.writer
        if writer is None:
            attempt.resolve_cleanup_debt("playback")
        else:
            try:
                result = writer.flush()
            except Exception:
                result = None
                bridge._logger.exception(
                    "Doubao playback flush raised during %s",
                    reason,
                )
            if result is not None and result.completed:
                output_failed |= result.error is not None
                attempt.resolve_cleanup_debt("playback")
            else:
                bridge._logger.error(
                    "Doubao playback flush failed during %s: %s",
                    reason,
                    (
                        result.error
                        if result is not None and result.error
                        else "unknown error"
                    ),
                )
                bridge._supervisor.request_reconnect()

    released = True
    if "hotkey" in debts and native_keyboard:
        released = _finish_rc003_virtual_keyboard(bridge, attempt)
    elif "hotkey" in debts:
        try:
            expected_markers = len(
                tuple(
                    dict.fromkeys(
                        win32_keys.resolve_vk_codes(attempt.snapshot.tokens)
                    )
                )
            )
        except win32_keys.UnknownKeyTokenError:
            expected_markers = 0
        bridge._voice_shortcut.doubao_physicalizer.expect_markers("up", expected_markers)
        trace_context = {
            **bridge._diagnostic_trace.current_context(),
            "action": voice_controller.VoiceHostAction.KEY_UP.value,
        }
        bridge._diagnostic_trace.emit(
            "voice_hotkey_requested",
            **trace_context,
            backend=_VOICE_HOTKEY_BACKEND_DOUBAO,
            tokens=list(attempt.snapshot.tokens),
            source="rc003_doubao_session",
        )
        try:
            released = bool(bridge._voice_shortcut.doubao_control.stop())
        except Exception:
            released = False
            bridge._logger.exception(
                "Doubao asynchronous voice release failed"
            )
        bridge._diagnostic_trace.emit(
            "voice_hotkey_result",
            **trace_context,
            backend=_VOICE_HOTKEY_BACKEND_DOUBAO,
            delivered=bool(released),
            generation=int(generation) if generation is not None else -1,
            cleanup_pending=bool(
                bridge._voice_shortcut.control_flag(
                    "cleanup_pending", _VOICE_HOTKEY_BACKEND_DOUBAO
                )
            ),
        )

    with bridge._voice_shortcut.lock:
        if released and "hotkey" in debts:
            if (
                bridge._voice_shortcut.pending_tokens
                == attempt.snapshot.tokens
                and bridge._voice_shortcut.pending_backend
                == _VOICE_HOTKEY_BACKEND_DOUBAO
            ):
                bridge._voice_shortcut.pending_tokens = None
                bridge._voice_shortcut.pending_backend = None
                bridge._voice_shortcut.active_backend = None
            bridge._voice_shortcut.cancel_release_retry()
            attempt.resolve_cleanup_debt("hotkey")
        elif not released:
            bridge._voice_shortcut.schedule_release_retry()
            bridge._supervisor.request_reconnect()

        cleanup_succeeded = not (
            attempt.has_cleanup_debt("hotkey")
            or attempt.has_cleanup_debt("playback")
        )

    if generation is not None:
        bridge._voice_shortcut.on_cleanup(
            generation,
            cleanup_succeeded,
            _VOICE_HOTKEY_BACKEND_DOUBAO,
        )

    with bridge._voice_shortcut.lock:
        if native_keyboard:
            if not cleanup_succeeded:
                result = bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED
            elif output_failed:
                result = bridge_runtime_status.VOICE_RUNTIME_OUTPUT_WRITE_FAILED
            elif bridge._voice_audio.stats.frames:
                result = bridge_runtime_status.VOICE_RUNTIME_SUCCESS
            else:
                result = bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY
            bridge._set_runtime_voice_result(
                result, provider=voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
            )
        if cleanup_succeeded:
            bridge._set_runtime_voice_active(False)
            if not bridge._voice_audio_stream_active:
                if not native_keyboard:
                    bridge._voice_shortcut.record_audio_result(
                        bridge._voice_audio.stats.frames, failed=output_failed,
                    )
                bridge._finish_voice_mic_gesture()
                bridge._finish_doubao_diagnostic_after_cleanup_locked(
                    reason="asynchronous_release_complete",
                )
            bridge._apply_pending_voice_settings_if_idle_locked()
    if cleanup_succeeded:
        bridge._resume_degraded_voice_key_physicalizer_recovery()


def _doubao_settings_identity(bridge) -> tuple[object, ...]:
    return (
        bridge_settings.file_mtime_ns(bridge._config_path),
        remote_selection.active_key(bridge._config),
        bridge._configured_voice_hotkey_backend(),
        bridge._voice_shortcut.hotkey.serialize(),
        str(bridge._config.get("output_endpoint_name") or ""),
        str(bridge._config.get("output_endpoint_host_api") or ""),
    )


def _doubao_attempt_matches_locked(
    bridge, attempt: rc003_doubao_session.DoubaoAttempt
) -> bool:
    snapshot = attempt.snapshot
    return bool(
        bridge._doubao_session.is_current(attempt)
        and not attempt.cancelled()
        and bridge._accept_input_events
        and bridge._accept_ble_events
        and snapshot.ble_generation == bridge._ble_callback_generation
        and snapshot.remote_key == bridge._selected_remote_key
        and snapshot.settings_identity == _doubao_settings_identity(bridge)
        and bridge._configured_voice_hotkey_backend()
        == _VOICE_HOTKEY_BACKEND_DOUBAO
        and bridge._voice_mic_gesture_active
        and not bridge._voice_mic_gesture_hid_released
    )


def doubao_attempt_target_healthy(
    bridge,
    attempt: rc003_doubao_session.DoubaoAttempt,
) -> bool:
    keyboard = attempt.resource("keyboard")
    if keyboard is not None:
        return keyboard.healthy()
    generation, pid = attempt.target_identity()
    return bool(
        generation is not None
        and pid is not None
        and bridge._voice_shortcut.doubao_physicalizer.is_active_generation(generation)
        and bridge._voice_shortcut.doubao_physicalizer.target_pid == pid
    )


def begin_rc003_doubao_attempt_locked(
    bridge, *, send_device_open: bool
) -> bool:
    if bridge._remote_profile != remote_selection.RC003_PROFILE:
        return False
    if bridge._doubao_session.busy:
        bridge._logger.info(
            "Doubao voice start ignored: an earlier attempt still owns cleanup"
        )
        return False
    existing_sink = bridge._voice_audio.sink
    if existing_sink is not None and not getattr(existing_sink, "ready", True):
        bridge._logger.warning(
            "Doubao voice start rejected: failed playback owner is retained"
        )
        bridge._supervisor.request_reconnect()
        return False
    tokens = tuple(bridge._voice_shortcut.hotkey.modifiers) + (bridge._voice_shortcut.hotkey.key,)
    keyboard_target = None
    if doubao_voice_keyboard.installed_service() is not None:
        try:
            keyboard_target = doubao_voice_keyboard.focus.current_target(allow_unfocused=True)
        except OSError:
            bridge._logger.info("Doubao virtual keyboard: original foreground window is unavailable")
            bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED)
            return False
    if keyboard_target is None and getattr(sys, "frozen", False):
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED)
        return False
    session = bridge._ble_session
    arrival_watermark = int(
        getattr(session, "audio_arrival_watermark", -1)
    )
    snapshot = rc003_doubao_session.DoubaoAttemptSnapshot(
        ble_generation=bridge._ble_callback_generation,
        remote_key=bridge._selected_remote_key,
        settings_identity=_doubao_settings_identity(bridge),
        tokens=tokens,
        endpoint_name=str(bridge._config.get("output_endpoint_name") or ""),
        endpoint_host_api=str(
            bridge._config.get("output_endpoint_host_api") or ""
        ),
        send_device_open=bool(send_device_open),
        arrival_watermark=arrival_watermark,
        keyboard_target=keyboard_target,
    )
    bridge._voice_pcm_forwarding_enabled = False
    bridge._voice_pcm_min_arrival_sequence = None
    gesture_token = bridge._voice_mic_gesture_token
    try:
        attempt = bridge._doubao_session.begin(
            snapshot,
            lambda owned: _run_rc003_doubao_attempt(bridge,
                owned,
                existing_sink=existing_sink,
                gesture_token=gesture_token,
            ),
        )
    except BaseException as exc:  # noqa: BLE001 - input callback must fail closed
        bridge._logger.error(
            "Doubao voice attempt worker failed to start: error_type=%s",
            type(exc).__name__,
        )
        return False
    if attempt is None:
        return False
    bridge._diagnostic_trace.emit(
        "doubao_start_pending",
        **bridge._diagnostic_trace.current_context(),
        arrival_watermark=int(arrival_watermark),
        send_device_open=bool(send_device_open),
    )
    return True


def _finish_cancelled_doubao_control(
    bridge,
    attempt: rc003_doubao_session.DoubaoAttempt,
    prepared: Optional[wetype_control_windows.PreparedDoubaoVoiceStart],
    *,
    dispatched: bool,
) -> set[str]:
    control = bridge._voice_shortcut.doubao_control
    if prepared is not None and not dispatched:
        try:
            control.cancel_prepared(prepared)
        except Exception:
            bridge._logger.exception("Doubao prepared start cancellation failed")
            return {"preparation"}
        wait_settled = getattr(prepared, "wait_settled", None)
        if callable(wait_settled) and not wait_settled(None):
            return {"preparation"}
    if not dispatched and not getattr(control, "cleanup_pending", False):
        return set()
    try:
        expected_markers = len(
            tuple(dict.fromkeys(win32_keys.resolve_vk_codes(attempt.snapshot.tokens)))
        )
    except win32_keys.UnknownKeyTokenError:
        expected_markers = 0
    bridge._voice_shortcut.doubao_physicalizer.expect_markers("up", expected_markers)
    try:
        released = bool(control.stop())
    except Exception:
        released = False
        bridge._logger.exception("Doubao cancelled start could not release shortcut")
    if not released:
        attempt.add_cleanup_debts("hotkey")
        with bridge._voice_shortcut.lock:
            bridge._voice_shortcut.pending_tokens = attempt.snapshot.tokens
            bridge._voice_shortcut.pending_backend = (
                _VOICE_HOTKEY_BACKEND_DOUBAO
            )
            bridge._voice_shortcut.schedule_release_retry()
        bridge._supervisor.request_reconnect()
        return {"hotkey"}
    return set()


def _finish_rc003_virtual_keyboard(bridge, attempt: rc003_doubao_session.DoubaoAttempt) -> bool:
    keyboard = attempt.resource("keyboard")
    if keyboard is None:
        return True
    deadline = time.monotonic() + 3.0
    try:
        result = None
        while time.monotonic() < deadline:
            result = keyboard.finish()
            if result is not None:
                break
            time.sleep(.025)
        keyboard.abandon()
        if not keyboard.keys_released():
            return False
        if result is not True and keyboard.sent:
            captures = keyboard.active()
            if captures and (keyboard.identity is None or keyboard.identity in captures):
                return False
        attempt.release_resource("keyboard", keyboard)
        return True
    except (OSError, RuntimeError) as error:
        doubao_voice_keyboard.report_failure(bridge._log_keyboard_failure, "stop", error=error,
                                             owner=getattr(keyboard, "prepared", None) or keyboard)
        bridge._logger.exception("Doubao virtual keyboard release failed")
    return False


def _run_rc003_doubao_attempt(
    bridge,
    attempt: rc003_doubao_session.DoubaoAttempt,
    *,
    existing_sink,
    gesture_token: Optional[object],
) -> None:
    snapshot = attempt.snapshot
    keyboard_target = snapshot.keyboard_target
    keyboard = None
    sink = existing_sink
    private_sink = False
    prepared = None
    dispatched = False
    dispatch_may_have_sent = False
    committed = False
    outcome = "failed_before_dispatch"
    cleanup_debts: set[str] = set()
    error_type = ""
    watch = None
    keyboard_step = None
    try:
        if sink is None:
            sink = bridge._create_private_doubao_playback(snapshot)
            private_sink = True
            attempt.retain_resource("endpoint", sink)
            sink.open()
        if attempt.cancelled():
            outcome = "cancelled_before_dispatch"
            return
        # An already running service can hear its shortcut with only a
        # foreground window. There may be no text context to switch.
        prepare_profile = (
            keyboard_target is None
            or bool(keyboard_target.focus_hwnd)
            or doubao_voice_keyboard.service_pid() is None
        )
        if prepare_profile:
            prepared = bridge._voice_shortcut.doubao_control.prepare(
                snapshot.tokens,
                cancelled=attempt.cancelled,
                cancel_event=attempt.cancel_event,
                expected_input_target=keyboard_target,
            )
            if prepared is None:
                outcome = (
                    "cancelled_before_dispatch" if attempt.cancelled() else "prepare_failed"
                )
                return
            if not getattr(prepared, "ready", True):
                outcome = "prepare_timeout"
                return
        if keyboard_target is not None:
            if prepared is not None:
                if prepared.input_target != keyboard_target:
                    outcome = "input_field_changed"
                    return
                if not prepared.wait_settled(_DOUBAO_HOST_READY_TIMEOUT_SECONDS):
                    outcome = "profile_preparation_pending"
                    return
                if not bridge._voice_shortcut.doubao_control.release_prepared(prepared):
                    outcome = "cancelled_before_dispatch"
                    return
                prepared = None
            if attempt.cancelled():
                outcome = "cancelled_before_dispatch"
                return
            if not doubao_voice_keyboard.focus.target_is_current(keyboard_target):
                outcome = "input_field_changed"
                return
            keyboard_step = "start"
            keyboard = doubao_voice_keyboard.Session(
                keyboard_target, "hold", host=bridge._doubao_keyboard_host
            )
            keyboard_step = "poll"
            bridge._logger.info("豆包快捷键已选定 mode=hold shortcut=%s read=%s",
                              keyboard.shortcut, keyboard.shortcut_read)
            attempt.retain_resource("keyboard", keyboard)
            attempt.mark_dispatch_started()
            capture_deadline = None
            while time.monotonic() < (capture_deadline or keyboard.start_deadline):
                with bridge._voice_shortcut.lock:
                    if not _doubao_attempt_matches_locked(bridge, attempt):
                        break
                    keyboard.poll_start(True)
                if keyboard.take_press_report():
                    bridge._logger.info("内置键盘已发送豆包快捷键 mode=hold shortcut=%s", keyboard.shortcut)
                dispatched = dispatch_may_have_sent = keyboard.sent
                if keyboard.sent and capture_deadline is None:
                    capture_deadline = time.monotonic() + _DOUBAO_HOST_READY_TIMEOUT_SECONDS
                if keyboard.confirm():
                    bridge._logger.info("豆包已收到快捷键并开麦 mode=hold shortcut=%s", keyboard.shortcut)
                    break
                attempt.cancel_event.wait(_DOUBAO_HOST_READY_POLL_SECONDS)
            else:
                outcome = "host_not_ready"
                doubao_voice_keyboard.report_failure(
                    bridge._log_keyboard_failure, "confirm" if keyboard.sent else "poll",
                    reason="timeout", owner=getattr(keyboard, "prepared", None) or keyboard)
                return
            keyboard_step = None
            if attempt.cancelled() or keyboard.identity is None:
                outcome = "cancelled_waiting_host"
                return
        else:
            if not bridge._prepare_doubao_voice_physicalizer(
                snapshot.tokens, cancel_event=attempt.cancel_event
            ):
                outcome = (
                    "cancelled_before_dispatch"
                    if attempt.cancelled()
                    else "physicalizer_failed"
                )
                return
            physicalizer_generation = int(bridge._voice_shortcut.doubao_physicalizer.generation)
            physicalizer_pid = bridge._voice_shortcut.doubao_physicalizer.target_pid
            if (
                physicalizer_pid is None
                or not bridge._voice_shortcut.doubao_physicalizer.is_active_generation(
                    physicalizer_generation
                )
            ):
                outcome = "physicalizer_target_unavailable"
                return
            attempt.bind_physicalizer(
                physicalizer_generation,
                int(physicalizer_pid),
            )
            try:
                watch = bridge._doubao_capture_watch_factory(int(physicalizer_pid))
            except TypeError:
                # Test/injected factories predating target scoping remain
                # usable; the production factory always consumes the PID.
                watch = bridge._doubao_capture_watch_factory()
            watch.begin()
            bridge._capture_voice_focus_before()
            with bridge._voice_shortcut.lock:
                if (
                    not _doubao_attempt_matches_locked(bridge, attempt)
                    or not bridge._doubao_attempt_target_healthy(attempt)
                ):
                    outcome = "cancelled_before_dispatch"
                    return
            try:
                expected_markers = len(
                    tuple(dict.fromkeys(win32_keys.resolve_vk_codes(snapshot.tokens)))
                )
            except win32_keys.UnknownKeyTokenError:
                expected_markers = 0
            bridge._voice_shortcut.doubao_physicalizer.expect_markers("down", expected_markers)
            trace_context = {
                **bridge._diagnostic_trace.current_context(),
                "action": voice_controller.VoiceHostAction.KEY_DOWN.value,
            }
            bridge._diagnostic_trace.emit(
                "voice_hotkey_requested",
                **trace_context,
                backend=_VOICE_HOTKEY_BACKEND_DOUBAO,
                tokens=list(snapshot.tokens),
                source="rc003_doubao_session",
            )
            attempt.mark_dispatch_started()
            dispatched = bool(
                bridge._voice_shortcut.doubao_control.dispatch_prepared(
                    prepared,
                    cancelled=attempt.cancelled,
                )
            )
            dispatch_may_have_sent = bool(
                dispatched
                or bridge._voice_shortcut.control_flag(
                    "cleanup_pending",
                    _VOICE_HOTKEY_BACKEND_DOUBAO,
                )
            )
            generation = bridge._voice_shortcut.control_generation(
                _VOICE_HOTKEY_BACKEND_DOUBAO
            )
            bridge._diagnostic_trace.emit(
                "voice_hotkey_result",
                **trace_context,
                backend=_VOICE_HOTKEY_BACKEND_DOUBAO,
                delivered=bool(dispatched),
                generation=int(generation) if generation is not None else -1,
                cleanup_pending=bool(
                    bridge._voice_shortcut.control_flag(
                        "cleanup_pending", _VOICE_HOTKEY_BACKEND_DOUBAO
                    )
                ),
            )
            if not dispatched:
                outcome = (
                    "cancelled_before_dispatch"
                    if attempt.cancelled()
                    else (
                        "dispatch_uncertain"
                        if dispatch_may_have_sent
                        else "dispatch_failed"
                    )
                )
                return
            attempt.transition(rc003_doubao_session.WAITING_HOST)
            deadline = time.monotonic() + _DOUBAO_HOST_READY_TIMEOUT_SECONDS
            host_ready = False
            while not attempt.cancelled() and time.monotonic() < deadline:
                if not bridge._doubao_attempt_target_healthy(attempt):
                    outcome = "physicalizer_target_unavailable"
                    return
                watch.poll(time.monotonic())
                if watch.identity is not None and watch.status == "tracking":
                    host_ready = True
                    break
                attempt.cancel_event.wait(_DOUBAO_HOST_READY_POLL_SECONDS)
            if not host_ready:
                outcome = (
                    "cancelled_waiting_host"
                    if attempt.cancelled()
                    else "host_not_ready"
                )
                return
        session = bridge._ble_session
        readiness_watermark = int(
            getattr(session, "audio_arrival_watermark", snapshot.arrival_watermark)
        )
        with bridge._voice_shortcut.lock:
            if (
                not _doubao_attempt_matches_locked(bridge, attempt)
                or not bridge._doubao_attempt_target_healthy(attempt)
            ):
                outcome = "cancelled_waiting_host"
                return
            if private_sink:
                if bridge._voice_audio.sink is not None:
                    outcome = "playback_owner_changed"
                    return
            elif bridge._voice_audio.sink is not sink:
                outcome = "playback_owner_changed"
                return
            action = bridge._voice_shortcut.controller.on_mic_button_pressed()
            if action != voice_controller.VoiceHostAction.KEY_DOWN:
                outcome = "logical_start_rejected"
                return
            if private_sink:
                bridge._voice_audio.adopt(sink)
            if not bridge._voice_audio.ensure_writer(sink):
                if private_sink and bridge._voice_audio.sink is sink:
                    bridge._voice_audio.detach(sink)
                bridge._voice_shortcut.controller.cancel_pending()
                outcome = "playback_writer_failed"
                return
            if private_sink:
                attempt.release_resource("endpoint", sink)
            # From this point the ordinary connection cleanup owns the
            # published sink and its writer, including a later watchdog
            # failure. The attempt must not close it behind that worker.
            private_sink = False
            bridge._voice_shortcut.active_backend = _VOICE_HOTKEY_BACKEND_DOUBAO
            bridge._voice_shortcut.pending_tokens = None
            bridge._voice_shortcut.pending_backend = None
            bridge._voice_shortcut.begin_runtime(_VOICE_HOTKEY_BACKEND_DOUBAO)
            if keyboard is None:
                generation = bridge._voice_shortcut.control_generation(
                    _VOICE_HOTKEY_BACKEND_DOUBAO
                )
                bridge._voice_shortcut.track_generation(
                    generation,
                    _VOICE_HOTKEY_BACKEND_DOUBAO,
                )
            bridge._voice_shortcut.ui_confirmation = "confirmed"
            bridge._voice_pcm_min_arrival_sequence = readiness_watermark
            bridge._voice_pcm_forwarding_enabled = True
            bridge._set_runtime_voice_result(
                bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
                provider=voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
            )
            bridge._set_runtime_voice_active(True)
            bridge._diagnostic_trace.emit(
                "hotkey_sent",
                **bridge._diagnostic_trace.current_context(),
                backend=_VOICE_HOTKEY_BACKEND_DOUBAO,
            )
            if not bridge._arm_voice_hold_watchdog_locked():
                if keyboard is None:
                    bridge._force_voice_hold_release_locked(
                        "voice hold safety timer unavailable"
                    )
                outcome = "watchdog_failed"
                return
            if snapshot.send_device_open and bridge._ble_session is not None:
                bridge._ble_session.send_mic_open_threadsafe()
            committed = True
            attempt.mark_active()
            bridge._diagnostic_trace.emit(
                "doubao_host_ready",
                **bridge._diagnostic_trace.current_context(),
                readiness_watermark=int(readiness_watermark),
            )
        outcome = "active"
    except audio_output.AudioOutputUnavailableError as exc:
        error_type = type(exc).__name__
        outcome = "output_open_failed"
        bridge._logger.info("Doubao playback unavailable, failing closed: %s", exc)
    except BaseException as exc:  # noqa: BLE001 - always settle attempt ownership
        error_type = type(exc).__name__
        outcome = "failed_after_dispatch" if dispatched else "failed_before_dispatch"
        if keyboard_step:
            doubao_voice_keyboard.report_failure(
                bridge._log_keyboard_failure, keyboard_step, error=exc,
                owner=getattr(keyboard, "prepared", None) or keyboard)
        bridge._logger.exception("Doubao asynchronous voice start failed")
    finally:
        if not committed:
            with bridge._voice_shortcut.lock:
                if (
                    gesture_token is not None
                    and bridge._voice_mic_gesture_token is gesture_token
                    and bridge._doubao_session.is_current(attempt)
                    and bridge._accepts_ble_callback(snapshot.ble_generation)
                ):
                    bridge._reject_rc003_voice_start_locked()
            if keyboard is not None:
                if not _finish_rc003_virtual_keyboard(bridge, attempt):
                    with bridge._voice_shortcut.lock:
                        bridge._request_active_doubao_cleanup_locked(attempt, reason="voice start cancelled")
            elif keyboard_target is None or prepared is not None:
                cleanup_debts.update(
                    _finish_cancelled_doubao_control(bridge,
                        attempt,
                        prepared,
                        dispatched=dispatched,
                    )
                )
            if private_sink and sink is not None:
                try:
                    sink.close()
                except Exception:
                    cleanup_debts.add("endpoint")
                    attempt.add_cleanup_debts("endpoint")
                    with bridge._voice_shortcut.lock:
                        if bridge._voice_audio.sink is None:
                            bridge._voice_audio.adopt(sink)
                    bridge._logger.exception(
                        "Doubao private playback cleanup failed; owner retained"
                    )
                    bridge._supervisor.request_reconnect()
                else:
                    attempt.release_resource("endpoint", sink)
            with bridge._voice_shortcut.lock:
                bridge._voice_pcm_forwarding_enabled = False
                bridge._voice_pcm_min_arrival_sequence = None
                if (
                    bridge._voice_shortcut.controller.active
                    and bridge._voice_shortcut.active_backend
                    in (None, _VOICE_HOTKEY_BACKEND_DOUBAO)
                ):
                    bridge._voice_shortcut.controller.cancel_pending()
                    bridge._voice_shortcut.active_backend = None
                bridge._voice_focus_before = None
                bridge._voice_focus_provider = ""
                bridge._voice_focus_submit_method = ""
                bridge._set_runtime_voice_active(False)
                bridge._set_runtime_voice_result(
                    (
                        bridge_runtime_status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED
                        if outcome == "output_open_failed"
                        else bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED
                    ),
                    provider=voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
                )
                bridge._finish_voice_diagnostic_attempt(
                    (
                        "failed_after_send"
                        if dispatch_may_have_sent
                        else "failed_before_send"
                    ),
                    reason=outcome,
                )
        if committed:
            attempt.finish(
                outcome,
                error_type=error_type,
            )
        else:
            attempt.finish(
                outcome,
                error_type=error_type,
            )
        bridge._diagnostic_trace.emit(
            "doubao_start_finished",
            outcome=outcome,
            dispatch_started=bool(attempt.dispatch_started),
            cleanup_complete=bool(attempt.cleanup_complete),
            error_type=error_type or "none",
            capture_watch_status=(
                str(watch.status) if watch is not None else "not_started"
            ),
        )
