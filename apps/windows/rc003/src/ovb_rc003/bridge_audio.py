"""Own the playback session and route decoded frames to the selected destination."""

from __future__ import annotations

from typing import Optional

from . import voice_route
from . import (
    audio_output,
    audio_playback,
    bridge_runtime_status,
    rc003_doubao_session,
    voice_audio_session,
    voice_playback_session_windows,
    workbuddy_voice,
)


def initialize(bridge) -> None:
    bridge._voice_audio = voice_audio_session.VoiceAudioSession(
        config=lambda: bridge._config,
        logger=bridge._logger,
        request_cleanup=lambda: bridge._supervisor.request_reconnect(),
        disable_forwarding=lambda: setattr(bridge, "_voice_pcm_forwarding_enabled", False),
        on_first_frame=bridge._on_voice_audio_first_frame,
    )


def on_voice_audio_first_frame(bridge):
    with bridge._runtime_status_lock:
        voice_active = bridge._runtime_voice_active
    if voice_active:
        bridge._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_RECEIVING_AUDIO)


def prepare_wetype_playback_mute_guard(bridge):
    sink = bridge._voice_audio.sink
    if sink is None or not getattr(sink, "ready", False):
        return None
    name = getattr(sink, "endpoint_name", "")
    if not isinstance(name, str) or not name:
        return None
    return voice_playback_session_windows.prepare_playback_mute_guard(name)


def create_private_doubao_playback(snapshot: rc003_doubao_session.DoubaoAttemptSnapshot
):
    endpoints = audio_output.enumerate_output_endpoints()
    audio_output.resolve_selected_endpoint(
        endpoints,
        snapshot.endpoint_name,
        snapshot.endpoint_host_api,
    )
    sink = audio_playback.EndpointPlaybackSink(
        snapshot.endpoint_name,
        snapshot.endpoint_host_api,
    )
    return sink


def flush_app_voice_tail(bridge, reason):
    flush = bridge._voice_audio.flush(reason)
    if flush.ok and bridge._voice_audio.stats.frames:
        workbuddy_voice.wait_for_capture_tail()
    return flush


def on_pcm_frame(
    bridge,
    samples,
    *,
    _ble_generation: Optional[int] = None,
    _arrival_sequence: Optional[int] = None,
) -> None:
    """Queue one immutable PCM frame without blocking the BLE worker."""

    with bridge._voice_shortcut.lock:
        if bridge._device_mic_capture is not None:
            if (bridge._device_mic_audio_started and bridge._device_mic_capture.accepting_audio()
                    and bridge._accepts_ble_callback(_ble_generation)
                    and len(samples) > 0):
                bridge._device_mic_received = True
            return
        if voice_route.uses_local(bridge._config):
            if (bridge._local_recording and bridge._voice_audio_stream_active
                    and bridge._accepts_ble_callback(_ble_generation)):
                bridge._local_voice.append(samples)
            return
        sink = bridge._voice_audio.sink
        if bridge._app_voice_startup is not None and bridge._accepts_ble_callback(_ble_generation):
            bridge._app_voice_startup.buffer(samples)
            return
        doubao_attempt = bridge._active_doubao_attempt_locked()
        if (
            doubao_attempt is not None
            and not bridge._doubao_attempt_target_healthy(doubao_attempt)
        ):
            bridge._voice_pcm_forwarding_enabled = False
            bridge._voice_shortcut.controller.on_mic_button_released()
            bridge._request_active_doubao_cleanup_locked(
                doubao_attempt,
                reason="physicalizer target lost",
            )
            return
        cutoff = bridge._voice_pcm_min_arrival_sequence
        arrived_before_ready = bool(
            cutoff is not None
            and _arrival_sequence is not None
            and int(_arrival_sequence) <= cutoff
        )
        if arrived_before_ready:
            bridge._diagnostic_trace.emit(
                "doubao_pcm_discarded",
                **bridge._diagnostic_trace.current_context(),
                arrival_sequence=int(_arrival_sequence),
                readiness_watermark=int(cutoff),
            )
        if (
            sink is None
            or not bridge._accepts_ble_callback(_ble_generation)
            or not bridge._voice_pcm_forwarding_enabled
            or arrived_before_ready
        ):
            return
        if not bridge._voice_audio.ensure_writer(sink):
            bridge._voice_pcm_forwarding_enabled = False
            if bridge._voice_shortcut.app_recording is not None:
                bridge._voice_shortcut.app_recording.audio_failed = True
            return
        writer = bridge._voice_audio.writer
        if writer is None or not writer.submit(samples):
            bridge._voice_pcm_forwarding_enabled = False
            if bridge._voice_shortcut.app_recording is not None:
                bridge._voice_shortcut.app_recording.audio_failed = True
