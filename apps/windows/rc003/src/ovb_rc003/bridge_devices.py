"""Identify the active remote, manage its connection, battery and microphone check."""

from __future__ import annotations

import asyncio
import os
import time
from typing import Optional

from . import (
    ble_transport_winrt,
    bridge_runtime_status,
    device_mic_test,
    remote_selection,
    xiaomi_input_recovery_windows,
)


_KEY_DETECTION_MIC_RELEASE_GRACE_SECONDS = 1.0
_KEY_DETECTION_MIC_MAX_SECONDS = 10.0


def select_remote(bridge):
    from . import remote_selection
    bridge._selected_remote_key = remote_selection.active_key(bridge._config)
    bridge._xiaomi_missing_services = xiaomi_input_recovery_windows.MissingServices()
    bridge._xiaomi_recovery_pending = False
    bridge._xiaomi_recovery_target = None
    selected_profile = remote_selection.active_profile(bridge._config)
    bridge._remote_profile = selected_profile
    if selected_profile and not remote_selection.runtime_ready(selected_profile):
        raise remote_selection.SelectionError("当前型号尚未提供接收，请在设备页重新选择。")
    return selected_profile


def initialize_microphone_check(bridge) -> None:
    bridge._device_mic_connected_at = time.monotonic()
    bridge._device_mic_capture = None
    bridge._device_mic_received = False
    bridge._device_mic_audio_started = False
    bridge._device_mic_close_at = None
    bridge._device_mic_release_guard_until = 0.0


async def xiaomi_input_recovery_due(bridge) -> bool:
    if (os.name != "nt" or bridge._supervisor.stopping
            or bridge._runtime_raw_input_state != "quarbor"):
        return False
    session = bridge._ble_session
    try:
        target = bridge._xiaomi_recovery_target
        if target is None:
            target = await asyncio.to_thread(
                xiaomi_input_recovery_windows.selected_target, bridge._selected_remote_key)
            bridge._xiaomi_recovery_target = target
        state = (await asyncio.to_thread(xiaomi_input_recovery_windows.service_state, target)
                 if target is not None else "unknown")
        if state == "unknown":
            bridge._xiaomi_recovery_target = None
    except (OSError, ValueError):
        state = "unknown"
        bridge._xiaomi_recovery_target = None
    if session is not bridge._ble_session:
        return False
    due = bridge._xiaomi_missing_services.due(state, time.monotonic())
    with bridge._voice_shortcut.lock:
        if not due or bridge._runtime_voice_active or not bridge._voice_settings_idle_locked():
            return False
    if not await xiaomi_input_recovery_windows.reachable(target):
        return False
    with bridge._voice_shortcut.lock:
        return (not bridge._supervisor.stopping and session is bridge._ble_session and not bridge._runtime_voice_active
                and bridge._voice_settings_idle_locked())


def _set_runtime_battery_level(bridge, level: Optional[int]) -> None:
    resolved = None if level is None else int(level)
    if resolved is not None and not 0 <= resolved <= 100:
        return
    with bridge._runtime_status_lock:
        if (
            bridge._runtime_connection_state
            is not bridge_runtime_status.BridgeConnectionState.CONNECTED
        ):
            return
        if resolved == bridge._runtime_battery_level:
            return
        bridge._runtime_battery_level = resolved
    bridge._publish_runtime_status()


async def prepare_connection(bridge) -> None:
    # Keep the device recovery helper outside the cancellable BLE open.
    # It may already have disabled the device and still needs to enable it.
    if (bridge._remote_profile == remote_selection.RC003_PROFILE
            and (bridge._xiaomi_recovery_pending or await bridge._xiaomi_input_recovery_due())):
        bridge._xiaomi_recovery_pending = False
        with bridge._voice_shortcut.lock:
            idle = not bridge._runtime_voice_active and bridge._voice_settings_idle_locked()
        if (idle and bridge._ble_session is None and not bridge._supervisor.stopping
                and not bridge._xiaomi_missing_services.attempted):
            bridge._xiaomi_missing_services.attempted = True
            try:
                result = await asyncio.to_thread(
                    xiaomi_input_recovery_windows.launch_worker, bridge._selected_remote_key)
            except OSError as exc:
                bridge._logger.warning("RC003 input recovery helper unavailable: %s", type(exc).__name__)
            else:
                bridge._logger.info("RC003 input service recovery result=%s", result)
                if result == 2:  # Preconditions changed before any device operation.
                    bridge._xiaomi_missing_services.missing_since = None
                    bridge._xiaomi_missing_services.attempted = False


async def connect_once(bridge) -> None:
    with bridge._voice_shortcut.lock:
        bridge._ble_callback_generation += 1
        callback_generation = bridge._ble_callback_generation
        bridge._accept_ble_events = True
    with bridge._runtime_status_lock:
        bridge._runtime_battery_level = None
    bridge._publish_runtime_status(
        bridge_runtime_status.BridgeConnectionState.CONNECTING
    )
    bridge._set_runtime_voice_active(False)
    stage = "discover_candidates"
    from .ble_connection_diagnostics import ConnectionDiagnostics
    connection_evidence = ConnectionDiagnostics(selected_key=bridge._selected_remote_key)
    try:
        bridge._logger.info("startup: resolving RC003 identity")
        with connection_evidence.step("discover_candidates") as evidence:
            candidates = await ble_transport_winrt.discover_candidates(with_device_keys=True)
            evidence["item_count"] = len(candidates)
        # The selection is fixed for this service lifetime. Reconnection
        # must never probe or select a different physical remote.
        stage = "select_connectable_candidate"
        with connection_evidence.step("select_candidate"):
            candidate = await ble_transport_winrt.select_connectable_candidate(
                candidates, selected_key=bridge._selected_remote_key
            )
        bridge._logger.info("startup: exactly one RC003 candidate resolved")

        stage = "create_ble_session"
        bridge._ble_session = ble_transport_winrt.RC003BleSession(
            on_pcm_frame=lambda samples: bridge._on_pcm_frame(
                samples,
                _ble_generation=callback_generation,
            ),
            on_pcm_frame_with_sequence=lambda samples, sequence: bridge._on_pcm_frame(
                samples,
                _ble_generation=callback_generation,
                _arrival_sequence=sequence,
            ),
            on_control_event=lambda event: bridge._on_control_event(
                event,
                _ble_generation=callback_generation,
            ),
            on_error=lambda exc: bridge._on_session_error(
                exc,
                _ble_generation=callback_generation,
            ),
            on_disconnected=lambda: bridge._on_disconnected(
                _ble_generation=callback_generation,
            ),
            on_battery_level=lambda level: bridge._on_battery_level(
                level,
                _ble_generation=callback_generation,
            ),
            gain_db=float(bridge._config["gain_db"]),
            diagnostics=connection_evidence,
        )
        stage = "connect_gatt"
        bridge._device_mic_connected_at = time.monotonic()
        await bridge._ble_session.connect(candidate)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        bridge._publish_runtime_status(
            bridge_runtime_status.BridgeConnectionState.RETRY_WAIT
        )
        bridge._logger.error(
            "startup: RC003 connection failed: stage=%s error_type=%s",
            stage,
            type(exc).__name__,
        )
        raise

    bridge._publish_runtime_status(
        bridge_runtime_status.BridgeConnectionState.CONNECTED
    )
    start_battery_monitor = getattr(
        bridge._ble_session,
        "start_battery_monitor",
        None,
    )
    if callable(start_battery_monitor):
        try:
            start_battery_monitor()
        except Exception as exc:
            bridge._logger.warning(
                "optional RC003 battery monitor start failed: error_type=%s",
                type(exc).__name__,
            )


def on_battery_level(
    bridge,
    level: int,
    *,
    _ble_generation: Optional[int] = None,
) -> None:
    if not bridge._accepts_ble_callback(_ble_generation):
        return
    _set_runtime_battery_level(bridge, level)


def accepts_ble_callback(bridge, generation: Optional[int]) -> bool:
    """Reject callbacks left behind by an older BLE session."""

    return bridge._accept_ble_events and (
        generation is None or generation == bridge._ble_callback_generation
    )


def finish_device_mic_capture(bridge, *, publish: bool) -> None:
    request = bridge._device_mic_capture
    if request is not None and publish:
        device_mic_test.finish(bridge._config_root, request, bridge._device_mic_received)
        bridge._device_mic_release_guard_until = time.monotonic() + _KEY_DETECTION_MIC_RELEASE_GRACE_SECONDS
    bridge._device_mic_capture = None
    bridge._device_mic_audio_started = False
    bridge._device_mic_close_at = None
    bridge._device_mic_received = False


def device_mic_event(bridge, kind: str) -> bool:
    with bridge._voice_shortcut.lock:
        request = bridge._device_mic_capture
        if request is None:
            if kind == "release" and time.monotonic() < bridge._device_mic_release_guard_until:
                return True
            if (kind not in ("press", "audio_started") or not bridge._selected_remote_key
                    or bridge._runtime_voice_active or bridge._voice_mic_gesture_active
                    or bridge._ble_session is None):
                return False
            request = device_mic_test.pending(
                bridge._config_root, bridge._selected_remote_key, bridge._device_mic_connected_at)
            if request is None:
                return False
            bridge._device_mic_capture = request
            if not request.accepting_audio() or device_mic_test.poll(bridge._config_root, request) is not None:
                if kind == "audio_started" or bridge._ble_session.session.mic_open:
                    bridge._device_mic_close_at = time.monotonic()
                    bridge._ble_session.send_mic_close_threadsafe()
                return True
            if kind == "press" and not bridge._ble_session.session.mic_open:
                bridge._ble_session.send_mic_open_threadsafe()
        if kind == "audio_started" and bridge._device_mic_close_at is None:
            if request.accepting_audio() and device_mic_test.poll(bridge._config_root, request) is None:
                bridge._device_mic_audio_started = True
            else:
                bridge._device_mic_close_at = time.monotonic()
                bridge._ble_session.send_mic_close_threadsafe()
        elif kind == "audio_stopped":
            bridge._finish_device_mic_capture(publish=True)
        elif kind == "release" and bridge._device_mic_close_at is None:
            bridge._device_mic_close_at = time.monotonic()
            if bridge._ble_session is not None:
                bridge._ble_session.send_mic_close_threadsafe()
        return True


def expire_device_mic_capture(bridge) -> None:
    with bridge._voice_shortcut.lock:
        request = bridge._device_mic_capture
        if request is None:
            return
        if bridge._ble_session is None or not bridge._accept_ble_events:
            bridge._finish_device_mic_capture(publish=False)
            return
        now = time.monotonic()
        if bridge._device_mic_close_at is None:
            if request.accepting_audio() and device_mic_test.pending(
                    bridge._config_root, bridge._selected_remote_key, bridge._device_mic_connected_at) == request:
                return
            bridge._device_mic_close_at = now
            bridge._ble_session.send_mic_close_threadsafe()
            return
        if not bridge._ble_session.session.mic_open:
            bridge._finish_device_mic_capture(publish=True)
        elif now - bridge._device_mic_close_at >= 2.0:
            bridge._supervisor.request_reconnect()
