"""Entry point wiring: connects the pieces into a running RC003 client.

Windows-only end-to-end (BLE via winrt, HID via Raw Input, key injection via
SendInput). NOT exercised against real hardware in this candidate - no
device pairing/control happens anywhere in this repository or its tests, per
the project's hard boundary. See this package's top-level README.md "Known
gaps" section for what remains 待核验 (to be verified) on a real Windows
machine with a paired RC003.

Reconnect/cleanup contract (fixed after XRBM-014 review RETRY P1 #2 - see
XRBM-014's independent review): ``RC003App`` no longer connects once
and waits forever. ``connection_supervisor.ConnectionSupervisor`` drives a
connect/wait/cleanup/retry loop; a BLE disconnect notification or a protocol
error both call ``request_reconnect()``, which ends the current wait and
guarantees ``_cleanup_once()`` runs before the next connect attempt.
``_cleanup_once()`` releases the voice hotkey and closes the BLE/audio attempt.
Raw Input, the verified HID tap, and the marked voice-key
physicalizer instead belong to the bridge-worker lifetime: BLE discovery or
reconnect failure cannot turn ordinary button handling off. Final worker exit
stops those three input owners once, after BLE/voice cleanup has run.

Voice fail-closed ordering (P1 #3): the output endpoint is resolved and
opened BEFORE any hotkey/MIC_OPEN is sent, not lazily after the device has
already started streaming. If the endpoint is missing or fails to open,
neither the hotkey nor MIC_OPEN are sent at all - voice fails fully closed
while ordinary buttons keep working.

Further fail-closed ordering (XRBM-018, fixing XRBM-014 review round 2 P1
#6): the host hotkey is now sent BEFORE MIC_OPEN, and if it fails to fully
deliver, MIC_OPEN is never sent at all - a device streaming into Windows
without ever having actually tapped/held the configured hotkey is exactly
the "voice opened after host-trigger failure" defect the round-2 review
found. A playback write failure now also fails closed (closes and discards
the sink during reconnect cleanup) and requests a reconnect, instead of
logging indefinitely while the device keeps streaming into nothing. Blocking
writes run on a bounded FIFO worker, so ordinary BLE control handling does not
wait for every PortAudio write.

Cleanup ownership (XRBM-019 P1 #2, fixing XRBM-018 round 2 finding #2):
an owner reference is cleared only after that resource confirms it stopped.
BLE/audio cleanup failures end the reconnect supervisor rather than starting
a new session over a live owner. Final input shutdown follows the same rule
for Raw Input, HID tap, and the voice-key physicalizer.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from typing import List, Optional, Tuple

from . import (
    __version__,
    action_executor,
    app_voice_controls,
    audio_output,
    audio_playback,
    audio_playback_worker,
    ble_transport_winrt,
    bridge_audio,
    bridge_buttons,
    bridge_configuration,
    bridge_devices,
    bridge_diagnostics,
    bridge_doubao,
    bridge_input,
    bridge_input_sources,
    bridge_launcher,
    bridge_mapping,
    bridge_runtime_status,
    bridge_service,
    bridge_tray_windows,
    bridge_voice,
    button_gesture,
    chromecast_runtime,
    config,
    doubao_voice_keyboard,
    element_navigation_control_windows,
    element_navigation_runtime,
    hid_identity,
    hotkey,
    key_mapping,
    logging_setup,
    quarbor_input_windows,
    raw_input_windows,
    rc003_doubao_session,
    remote_selection,
    voice_controller,
    voice_interaction_diagnostics_windows,
    voice_key_physicalizer_windows,
    voice_playback_session_windows,
    voice_program_manager,
    wetype_control_windows,
    xiaomi_input_recovery_windows,
)
from .bridge_buttons import (
    _BUTTON_INPUT_RELEASE_RETRY_INITIAL_SECONDS,
    _ORDINARY_MIC_SOURCE_STALE_SECONDS,
)
from .bridge_devices import _KEY_DETECTION_MIC_RELEASE_GRACE_SECONDS
from .bridge_input_sources import _RAW_FALLBACK_KEY_TOKENS
from .bridge_service import CleanupIncompleteError
from .bridge_settings import runtime_voice_hotkey_text as _runtime_voice_hotkey_text
from .voice_shortcut_session import (
    _VOICE_HOTKEY_BACKEND_DOUBAO,
    _VOICE_HOTKEY_BACKEND_MARKED,
    _VOICE_HOTKEY_BACKEND_WETYPE,
    _VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS,
)

if getattr(sys, "frozen", False):
    from . import xiaomi_input_reports as frida_compat
else:
    # Retain the historical source adapter for legacy fixture tests.
    from . import frida_compat


_DOUBAO_PROCESS_READY_TIMEOUT_SECONDS = 2.0
_DOUBAO_ATTEMPT_JOIN_TIMEOUT_SECONDS = 3.5


def open_configured_application(action: key_mapping.ButtonAction) -> bool:
    """Application-action seam kept at the app boundary for testability."""

    return action_executor.open_configured_application(action)


class RC003App:
    def __init__(self, *, launch_voice_program_on_start: bool = True) -> None:
        bridge_configuration.load(self)
        selected_profile = bridge_devices.select_remote(self)
        self._removed_voice_bindings = config.normalize_voice_product_boundary(
            self._config,
            self._bindings,
        )
        self._navigation_prewarm = threading.Event()
        bridge_buttons.initialize_gestures(self)
        self._logger: logging.Logger = logging_setup.get_logger(self._config_root)
        bridge_diagnostics.initialize(self)
        bridge_service.initialize_status(self)
        bridge_devices.initialize_microphone_check(self)
        bridge_service.initialize_observations(self)
        self._logger.info(
            "startup: app identity: version=%s runtime=%s package=%s",
            self._runtime_identity.app_version,
            self._runtime_identity.runtime_kind,
            self._runtime_identity.package_name,
        )
        bridge_voice.initialize_route(self, launch_voice_program_on_start, selected_profile)
        if self._removed_voice_bindings:
            self._logger.warning(
                "legacy voice mappings disabled until user reselects actions: %s",
                sorted(self._removed_voice_bindings),
            )
        bridge_voice.initialize_shortcuts(self)
        bridge_configuration.initialize_pending(self)
        self._voice_audio_start_fallback_pending = False
        bridge_diagnostics.initialize_focus(self)
        bridge_doubao.initialize(self)
        self._voice_pcm_min_arrival_sequence: Optional[int] = None
        self._app_voice_startup = None
        bridge_buttons.initialize_actions(self)
        # Raw Input and the ATVV control channel arrive on different worker
        # threads. Serialize the voice state machine so one physical press
        # cannot race into two host shortcut deliveries.
        self._logger.info(
            "startup: voice settings active: trigger_mode=%s hotkey=%s",
            self._voice_shortcut.controller.trigger_mode.value,
            self._voice_shortcut.hotkey.serialize(),
        )
        # One RC003 microphone press is reported independently by HID, the
        # ATVV mic opcode, and sometimes AUDIO_STARTED first. Keep all reports
        # in one gesture so one real press produces one host down and release.
        bridge_voice.initialize_gesture(self)
        bridge_buttons.initialize_microphone_button(self)
        bridge_voice.initialize_recording(self)
        self._ble_session: Optional[ble_transport_winrt.RC003BleSession] = None
        bridge_input.initialize(self)
        bridge_input_sources.initialize(self)
        bridge_buttons.initialize_suppression(self)
        bridge_mapping.initialize_detection(self)
        bridge_audio.initialize(self)
        bridge_service.initialize_supervisor(self)

        # Construct shared-service bindings after their state is initialized.
        self._chromecast_runtime = chromecast_runtime.ChromecastRuntime(
            chromecast_runtime.RuntimeServices(
                selected_key=lambda: self._selected_remote_key,
                logger=self._logger,
                create_voice_host=self._create_chromecast_voice_host,
                set_input_state=lambda **kw: self._set_runtime_input_state(**kw),
                publish_status=lambda state: self._publish_runtime_status(state),
                start_input=lambda: self._start_input_channels(),
                stop_input=lambda: self._stop_input_channels(),
                disable_input=lambda: setattr(self, "_accept_input_events", False),
                cancel_mappings=self._cancel_chromecast_mappings,
                release_inputs=self._release_chromecast_inputs,
                route_edge=self._route_chromecast_edge,
                resume_input=self._resume_chromecast_input,
                observe_input_fault=self._report_chromecast_keys,
                observe_voice_round=self._record_chromecast_voice_round,
            )
        )

    def _create_chromecast_voice_host(self):
        return bridge_voice.create_chromecast_voice_host(self)

    def _current_voice_runtime_state(self):
        return bridge_voice.current_voice_runtime_state(self)

    def _on_voice_audio_first_frame(self):
        return bridge_audio.on_voice_audio_first_frame(self)

    def _on_chatterfly_voice_state(self, generation, state):
        return bridge_voice.on_chatterfly_voice_state(self, generation, state)

    def _cancel_chromecast_mappings(self):
        return bridge_input.cancel_chromecast_mappings(self)

    def _resume_chromecast_input(self, run: str | None = None):
        return bridge_input.resume_chromecast_input(self, run)

    def _release_chromecast_inputs(self):
        return bridge_input.release_chromecast_inputs(self)

    def _route_chromecast_edge(self, edge):
        return bridge_input.route_chromecast_edge(self, edge)

    # -- lifecycle: driven by ConnectionSupervisor -------------------------

    async def run_forever(self) -> None:
        return await bridge_service.run_forever(self)

    async def stop(self) -> None:
        return await bridge_service.stop(self)

    def request_connection_retry_now(self) -> None:
        return bridge_service.request_connection_retry_now(self)

    def _press_wetype_voice_keys(self, tokens):
        return bridge_voice.press_wetype_voice_keys(tokens)

    def _release_wetype_voice_keys(self, tokens):
        return bridge_voice.release_wetype_voice_keys(tokens)




    async def _xiaomi_input_recovery_due(self) -> bool:
        return await bridge_devices.xiaomi_input_recovery_due(self)

    def _publish_runtime_status(
        self,
        state: Optional[bridge_runtime_status.BridgeConnectionState] = None,
    ) -> None:
        return bridge_service.publish_runtime_status(self, state)

    def _set_runtime_input_state(
        self,
        *,
        raw_input_state: Optional[str] = None,
        hid_tap_state: Optional[str] = None,
        voice_key_physicalizer_state: Optional[str] = None,
    ) -> None:
        return bridge_service.set_runtime_input_state(
            self,
            raw_input_state=raw_input_state,
            hid_tap_state=hid_tap_state,
            voice_key_physicalizer_state=voice_key_physicalizer_state,
        )

    def _set_runtime_voice_active(self, active: bool) -> None:
        return bridge_service.set_runtime_voice_active(self, active)

    def _set_runtime_voice_result(
        self,
        state: str,
        *,
        provider: Optional[str] = None,
    ) -> None:
        return bridge_service.set_runtime_voice_result(self, state, provider=provider)



    def _prepare_wetype_playback_mute_guard(self):
        return bridge_audio.prepare_wetype_playback_mute_guard(self)








    def _observe_complete_button(self, button_id, pressed, source) -> None:
        return bridge_service.observe_complete_button(self, button_id, pressed, source)

    def _record_runtime_button(self, event_source: str) -> None:
        return bridge_service.record_runtime_button(self, event_source)

    def clear_runtime_status(self) -> None:
        return bridge_service.clear_runtime_status(self)

    async def _prepare_connection(self) -> None:
        return await bridge_devices.prepare_connection(self)

    async def _connect_once(self) -> None:
        return await bridge_devices.connect_once(self)

    def _start_input_channels(self) -> None:
        return bridge_input.start_input_channels(self)

    def _start_voice_key_physicalizer(self, *, recovering: bool = False) -> None:
        return bridge_input.start_voice_key_physicalizer(self, recovering=recovering)

    def _cancel_voice_key_physicalizer_retry_locked(self) -> None:
        return bridge_input.cancel_voice_key_physicalizer_retry_locked(self)

    def _schedule_voice_key_physicalizer_recovery_locked(self) -> None:
        return bridge_input.schedule_voice_key_physicalizer_recovery_locked(self)

    def _recover_voice_key_physicalizer(
        self,
        token: object,
        expected_physicalizer: Optional[
            voice_key_physicalizer_windows.VoiceKeyPhysicalizer
        ],
        expected_generation: int,
    ) -> None:
        return bridge_input.recover_voice_key_physicalizer(
            self,
            token,
            expected_physicalizer,
            expected_generation,
        )

    def _resume_degraded_voice_key_physicalizer_recovery(self) -> None:
        return bridge_input.resume_degraded_voice_key_physicalizer_recovery(self)


    def _cancel_raw_input_retry_locked(self) -> None:
        return bridge_input.cancel_raw_input_retry_locked(self)

    def _schedule_raw_input_recovery_locked(self) -> None:
        return bridge_input.schedule_raw_input_recovery_locked(self)

    def _raw_input_callback_is_current(
        self,
        listener: Optional[raw_input_windows.RawInputButtonListener],
        generation: Optional[int],
    ) -> bool:
        return bridge_input.raw_input_callback_is_current(self, listener, generation)

    def _cancel_raw_input_ownership_locked(self, *, reason: str) -> set[str]:
        return bridge_input.cancel_raw_input_ownership_locked(self, reason=reason)

    def _recover_raw_input_listener(self, token: object) -> None:
        return bridge_input.recover_raw_input_listener(self, token)

    def _start_hid_listener(self, *, recovering: bool = False) -> None:
        return bridge_input.start_hid_listener(self, recovering=recovering)

    def _report_chromecast_keys(self, run: str, *, end_connection: bool = False) -> None:
        return bridge_diagnostics.report_chromecast_keys(self, run, end_connection=end_connection)

    def _record_chromecast_voice_round(self, identity, record) -> None:
        return bridge_diagnostics.record_chromecast_voice_round(self, identity, record)

    def _set_raw_listener_state(self, state: str) -> None:
        return bridge_input.set_raw_listener_state(self, state)

    def _record_raw_input_lookup(self, generation, outcome, enumeration, selection) -> None:
        return bridge_diagnostics.record_raw_input_lookup(
            self,
            generation,
            outcome,
            enumeration,
            selection,
        )

    def _start_hid_listener_owned(self, *, recovering: bool = False) -> None:
        return bridge_input.start_hid_listener_owned(self, recovering=recovering)

    def _sync_navigation_prewarm(self) -> None:
        return bridge_configuration.sync_navigation_prewarm(self)

    def _sync_physical_bindings_to_listener(self) -> None:
        return bridge_configuration.sync_physical_bindings_to_listener(self)

    def _start_hid_report_tap(self) -> None:
        return bridge_input_sources.start_hid_report_tap(self)

    @staticmethod
    def _direct_buttons_for_usages(usages: set[int]) -> set[str]:
        return bridge_input_sources.direct_buttons_for_usages(usages)

    def _cancel_input_gestures(
        self,
        buttons: set[str],
        *,
        reason: str,
        block_until_release: bool,
    ) -> None:
        return bridge_input_sources.cancel_input_gestures(
            self,
            buttons,
            reason=reason,
            block_until_release=block_until_release,
        )

    def _cancel_input_gestures_for_buttons(
        self,
        buttons: set[str],
        *,
        reason: str,
        block_until_release: bool,
    ) -> None:
        return bridge_input_sources.cancel_input_gestures_for_buttons(
            self,
            buttons,
            reason=reason,
            block_until_release=block_until_release,
        )

    def _on_raw_physical_event(
        self,
        event: raw_input_windows.RawInputEvent,
        *,
        _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
        _generation: Optional[int] = None,
    ) -> None:
        return bridge_input_sources.on_raw_physical_event(
            self,
            event,
            _listener=_listener,
            _generation=_generation,
        )

    def _take_raw_fallback_physical_buttons_locked(
        self,
        logical_buttons: set[str],
    ) -> set[str]:
        return bridge_input_sources.take_raw_fallback_physical_buttons_locked(self, logical_buttons)

    def _raw_fallback_tracked_button_ids_locked(
        self,
    ) -> tuple[set[str], set[str]]:
        return bridge_input_sources.raw_fallback_tracked_button_ids_locked(self)

    def _windows_buttons_down_before_hid_handover(
        self,
    ) -> Optional[set[str]]:
        return bridge_input_sources.windows_buttons_down_before_hid_handover(self)

    def _release_raw_fallback_keyups(
        self,
        physical_buttons: set[str],
        *,
        reason: str,
    ) -> None:
        return bridge_input_sources.release_raw_fallback_keyups(
            self,
            physical_buttons,
            reason=reason,
        )

    def _cancel_raw_fallback_hold_guard_locked(self, button_id: str) -> None:
        return bridge_input_sources.cancel_raw_fallback_hold_guard_locked(self, button_id)

    def _cancel_all_raw_fallback_hold_guards_locked(self) -> None:
        return bridge_input_sources.cancel_all_raw_fallback_hold_guards_locked(self)

    def _arm_raw_fallback_hold_guard_locked(self, button_id: str) -> bool:
        return bridge_input_sources.arm_raw_fallback_hold_guard_locked(self, button_id)

    def _on_raw_input_device_removed(
        self,
        *,
        _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
        _generation: Optional[int] = None,
    ) -> None:
        return bridge_input_sources.on_raw_input_device_removed(
            self,
            _listener=_listener,
            _generation=_generation,
        )

    def _on_raw_input_corruption(
        self,
        reason: str,
        *,
        _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
        _generation: Optional[int] = None,
    ) -> None:
        return bridge_input_sources.on_raw_input_corruption(
            self,
            reason,
            _listener=_listener,
            _generation=_generation,
        )

    def _on_physical_keyboard_tracking_lost(
        self,
        reason: str,
        *,
        _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
        _generation: Optional[int] = None,
    ) -> None:
        return bridge_input_sources.on_physical_keyboard_tracking_lost(
            self,
            reason,
            _listener=_listener,
            _generation=_generation,
        )

    def _on_voice_key_physicalizer_tracking_lost(
        self,
        physicalizer: Optional[
            voice_key_physicalizer_windows.VoiceKeyPhysicalizer
        ] = None,
        generation: Optional[int] = None,
    ) -> None:
        return bridge_input_sources.on_voice_key_physicalizer_tracking_lost(
            self,
            physicalizer,
            generation,
        )

    def _on_voice_key_physicalizer_health_failure(
        self,
        physicalizer: voice_key_physicalizer_windows.VoiceKeyPhysicalizer,
        generation: int,
        reason: str,
        snapshot: voice_key_physicalizer_windows.PhysicalizerHealthSnapshot,
    ) -> None:
        return bridge_input_sources.on_voice_key_physicalizer_health_failure(
            self,
            physicalizer,
            generation,
            reason,
            snapshot,
        )

    def _on_hid_tap_status(self, status: str, detail: str) -> None:
        return bridge_input_sources.on_hid_tap_status(self, status, detail)

    def _on_direct_hid_report(self, report_id: int, payload: bytes) -> None:
        return bridge_input_sources.on_direct_hid_report(self, report_id, payload)

    def _record_rc003_direction_edge(
        self,
        usage: int,
        is_pressed: bool,
    ) -> None:
        return bridge_input_sources.record_rc003_direction_edge(self, usage, is_pressed)

    def _stop_input_channels(self) -> None:
        return bridge_input_sources.stop_input_channels(self, _DOUBAO_ATTEMPT_JOIN_TIMEOUT_SECONDS)

    async def _cleanup_once(self) -> None:
        return await bridge_service.cleanup_once(self, _DOUBAO_ATTEMPT_JOIN_TIMEOUT_SECONDS)

    # -- disconnect / error callbacks: hand off to the supervisor ----------

    def _on_disconnected(self, *, _ble_generation: Optional[int] = None) -> None:
        return bridge_service.on_disconnected(self, _ble_generation=_ble_generation)

    def _on_session_error(
        self,
        exc: BaseException,
        *,
        _ble_generation: Optional[int] = None,
    ) -> None:
        return bridge_service.on_session_error(self, exc, _ble_generation=_ble_generation)

    def _on_battery_level(
        self,
        level: int,
        *,
        _ble_generation: Optional[int] = None,
    ) -> None:
        return bridge_devices.on_battery_level(self, level, _ble_generation=_ble_generation)

    def _accepts_ble_callback(self, generation: Optional[int]) -> bool:
        return bridge_devices.accepts_ble_callback(self, generation)

    def _primary_button_action(self, button_id: str) -> key_mapping.ButtonAction:
        return bridge_mapping.primary_button_action(self, button_id)

    def _configured_voice_buttons(self) -> List[str]:
        return bridge_mapping.configured_voice_buttons(self)

    def _voice_mode_for_primary_button(
        self,
        button_id: str,
        action: Optional[key_mapping.ButtonAction] = None,
    ) -> Optional[key_mapping.VoiceTriggerMode]:
        return bridge_mapping.voice_mode_for_primary_button(self, button_id, action)

    def _configured_voice_hotkey_backend(self) -> str:
        return bridge_mapping.configured_voice_hotkey_backend(self)

    def _ensure_voice_key_physicalizer_for_hotkey(
        self,
        tokens: Tuple[str, ...],
        backend: str,
    ) -> bool:
        return bridge_mapping.ensure_voice_key_physicalizer_for_hotkey(self, tokens, backend)

    def _prepare_voice_mapping_locked(
        self,
        button_id: str,
        action: key_mapping.ButtonAction,
        *,
        app_voice_target=None,
    ) -> bool:
        return bridge_mapping.prepare_voice_mapping_locked(
            self,
            button_id,
            action,
            app_voice_target=app_voice_target,
        )

    def _begin_voice_mic_gesture(
        self, source: str, *, physical_down: bool = False
    ) -> bool:
        return bridge_voice.begin_voice_mic_gesture(self, source, physical_down=physical_down)

    def _finish_voice_mic_gesture(self) -> None:
        return bridge_voice.finish_voice_mic_gesture(self)

    def _cancel_voice_hold_watchdog_locked(self) -> None:
        return bridge_voice.cancel_voice_hold_watchdog_locked(self)

    def _arm_voice_hold_watchdog_locked(self) -> bool:
        return bridge_voice.arm_voice_hold_watchdog_locked(self)

    def _force_voice_hold_release_locked(
        self,
        reason: str,
        *,
        reconnect: bool = True,
    ) -> bool:
        return bridge_voice.force_voice_hold_release_locked(self, reason, reconnect=reconnect)

    def _voice_hold_watchdog_expired(self, token: object) -> None:
        return bridge_voice.voice_hold_watchdog_expired(self, token)

    def _rollover_completed_voice_mic_gesture_locked(self, next_source: str) -> bool:
        return bridge_voice.rollover_completed_voice_mic_gesture_locked(self, next_source)

    def _release_hold_voice_on_physical_release_locked(
        self,
        reason: str,
        *,
        normal_release: bool = False,
    ) -> bool:
        return bridge_voice.release_hold_voice_on_physical_release_locked(
            self,
            reason,
            normal_release=normal_release,
        )

    def _active_doubao_attempt_locked(
        self,
    ) -> Optional[rc003_doubao_session.DoubaoAttempt]:
        return bridge_doubao.active_doubao_attempt_locked(self)

    def _request_active_doubao_cleanup_locked(
        self,
        attempt: rc003_doubao_session.DoubaoAttempt,
        *,
        reason: str,
    ) -> bool:
        return bridge_doubao.request_active_doubao_cleanup_locked(self, attempt, reason=reason)

    def _run_active_doubao_cleanup(
        self,
        attempt: rc003_doubao_session.DoubaoAttempt,
        *,
        reason: str,
    ) -> None:
        return bridge_doubao.run_active_doubao_cleanup(self, attempt, reason=reason)

    def _finish_doubao_diagnostic_after_cleanup_locked(
        self,
        *,
        reason: str,
    ) -> None:
        return bridge_diagnostics.finish_doubao_diagnostic_after_cleanup_locked(self, reason=reason)

    def _reset_key_detection_mic_gesture_locked(self) -> None:
        return bridge_mapping.reset_key_detection_mic_gesture_locked(self)

    def _handle_key_detection_mic_event(
        self,
        event_kind: str,
        source: str,
    ) -> Tuple[bool, bool]:
        return bridge_mapping.handle_key_detection_mic_event(self, event_kind, source)

    def _on_raw_button_event(
        self,
        button_id: str,
        is_pressed: bool,
        source: str = "unknown",
        windows_button_id: Optional[str] = None,
        *,
        _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
        _generation: Optional[int] = None,
    ) -> None:
        return bridge_buttons.on_raw_button_event(
            self,
            button_id,
            is_pressed,
            source,
            windows_button_id,
            _listener=_listener,
            _generation=_generation,
        )

    # -- HID button events --------------------------------------------------

    def _voice_settings_idle_locked(self) -> bool:
        return bridge_configuration.voice_settings_idle_locked(self)

    def _ordinary_button_mappings_idle(self) -> bool:
        return bridge_configuration.ordinary_button_mappings_idle(self)

    def _apply_voice_settings_locked(
        self,
        trigger_mode: key_mapping.VoiceTriggerMode,
        voice_hotkey: hotkey.HotkeySpec,
    ) -> None:
        return bridge_configuration.apply_voice_settings_locked(self, trigger_mode, voice_hotkey)

    def _apply_pending_voice_settings_if_idle_locked(self) -> None:
        return bridge_configuration.apply_pending_voice_settings_if_idle_locked(self)

    def _apply_pending_settings_if_idle(self) -> None:
        return bridge_configuration.apply_pending_settings_if_idle(self)

    def _reload_settings_if_changed(self) -> None:
        return bridge_configuration.reload_settings_if_changed(self)

    def request_settings_reload_now(self) -> None:
        """Apply saved settings promptly from the bridge event-loop thread."""

        self._event_loop.call_soon_threadsafe(self._reload_settings_if_changed)

    def _on_button_event(
        self,
        button_id: str,
        is_pressed: bool,
        *,
        event_source: str = "hid",
        raw_windows_button_id: Optional[str] = None,
        hid_usage: Optional[int] = None,
        physical_hold_seconds: Optional[float] = None,
    ) -> None:
        return bridge_buttons.on_button_event(
            self,
            button_id,
            is_pressed,
            event_source=event_source,
            raw_windows_button_id=raw_windows_button_id,
            hid_usage=hid_usage,
            physical_hold_seconds=physical_hold_seconds,
        )

    def _block_input_until_release(self, buttons: set[str]) -> None:
        return bridge_buttons.block_input_until_release(self, buttons)

    def _is_mouse_hold_button(self, button_id: str) -> bool:
        return bridge_buttons.is_mouse_hold_button(self, button_id)

    def _end_button_mouse_hold(self, owner: object) -> None:
        return bridge_buttons.end_button_mouse_hold(self, owner)

    def _is_button_action_configured(
        self, button_id: str, trigger: button_gesture.ButtonTrigger
    ) -> bool:
        return bridge_buttons.is_button_action_configured(self, button_id, trigger)

    def _is_button_repeatable(self, button_id: str) -> bool:
        return bridge_buttons.is_button_repeatable(self, button_id)

    def _button_repeat_interval(self, button_id: str, repeat_count: int) -> float:
        return bridge_buttons.button_repeat_interval(self, button_id, repeat_count)

    def _on_button_gesture_diagnostic(
        self, event: str, button_id: str, **fields: object
    ) -> None:
        return bridge_diagnostics.on_button_gesture_diagnostic(self, event, button_id, **fields)

    def _on_button_trigger(
        self, button_id: str, trigger: button_gesture.ButtonTrigger,
        *, hold_owner: Optional[object] = None,
    ) -> None:
        return bridge_buttons.on_button_trigger(self, button_id, trigger, hold_owner=hold_owner)

    def _apply_button_action(self, action: key_mapping.ButtonAction) -> None:
        return bridge_buttons.apply_button_action(self, action)

    def _apply_button_action_locked(self, action: key_mapping.ButtonAction) -> None:
        return bridge_buttons.apply_button_action_locked(self, open_configured_application, action)

    @staticmethod
    def _button_action_key_tokens(
        action: key_mapping.ButtonAction,
    ) -> Optional[Tuple[str, ...]]:
        return bridge_buttons.button_action_key_tokens(action)

    def _cancel_button_input_release_retry_locked(
        self,
        *,
        reset_delay: bool = True,
    ) -> None:
        return bridge_buttons.cancel_button_input_release_retry_locked(self, reset_delay=reset_delay)

    def _schedule_button_input_release_retry_locked(self) -> None:
        return bridge_buttons.schedule_button_input_release_retry_locked(self)

    def _release_pending_button_keys(self) -> bool:
        return bridge_buttons.release_pending_button_keys(self)

    def _release_pending_button_mouse(self) -> bool:
        return bridge_buttons.release_pending_button_mouse(self)

    def _release_pending_button_inputs(self) -> bool:
        return bridge_buttons.release_pending_button_inputs(self)

    # -- ATVV control-channel events (mic button + audio start/stop) ------

    def _finish_device_mic_capture(self, *, publish: bool) -> None:
        return bridge_devices.finish_device_mic_capture(self, publish=publish)

    def _device_mic_event(self, kind: str) -> bool:
        return bridge_devices.device_mic_event(self, kind)

    def _expire_device_mic_capture(self) -> None:
        return bridge_devices.expire_device_mic_capture(self)

    def _on_control_event(
        self,
        event: object,
        *,
        _ble_generation: Optional[int] = None,
    ) -> None:
        return bridge_voice.on_control_event(self, event, _ble_generation=_ble_generation)

    def _record_device_diagnostic_context(self) -> None:
        return bridge_diagnostics.record_device_diagnostic_context(self)

    def _ensure_voice_diagnostic_attempt(
        self,
        *,
        provider_shortcut_mode: Optional[str] = None,
        effective_hotkey_tokens: Optional[Tuple[str, ...]] = None,
        effective_backend: Optional[str] = None,
    ) -> None:
        return bridge_diagnostics.ensure_voice_diagnostic_attempt(
            self,
            provider_shortcut_mode=provider_shortcut_mode,
            effective_hotkey_tokens=effective_hotkey_tokens,
            effective_backend=effective_backend,
        )

    def _finish_voice_diagnostic_attempt(
        self, result: str, **fields: object
    ) -> None:
        return bridge_diagnostics.finish_voice_diagnostic_attempt(self, result, **fields)

    def _doubao_attempt_target_healthy(
        self,
        attempt: rc003_doubao_session.DoubaoAttempt,
    ) -> bool:
        return bridge_doubao.doubao_attempt_target_healthy(self, attempt)

    def _begin_rc003_doubao_attempt_locked(
        self, *, send_device_open: bool
    ) -> bool:
        return bridge_doubao.begin_rc003_doubao_attempt_locked(
            self,
            send_device_open=send_device_open,
        )

    def _create_private_doubao_playback(
        self, snapshot: rc003_doubao_session.DoubaoAttemptSnapshot
    ):
        return bridge_audio.create_private_doubao_playback(snapshot)

    def _log_keyboard_failure(self, **fields):
        return bridge_diagnostics.log_keyboard_failure(self, **fields)

    def _start_host_for_voice_gesture_locked(
        self, *, send_device_open: bool = True, app_voice_target=None
    ) -> bool:
        return bridge_voice.start_host_for_voice_gesture_locked(
            self,
            send_device_open=send_device_open,
            app_voice_target=app_voice_target,
        )

    def _reject_rc003_voice_start_locked(self) -> None:
        return bridge_voice.reject_rc003_voice_start_locked(self)

    def _handle_mic_button_pressed(
        self,
        *,
        send_device_open: bool = True,
        app_voice_target=None,
    ) -> bool:
        return bridge_voice.handle_mic_button_pressed(
            self,
            send_device_open=send_device_open,
            app_voice_target=app_voice_target,
        )

    def _flush_app_voice_tail(self, reason):
        return bridge_audio.flush_app_voice_tail(self, reason)

    def _await_app_voice_capture(self, startup, send_device_open):
        return bridge_voice.await_app_voice_capture(self, startup, send_device_open)

    def _await_app_recording_release_locked(self, recording):
        return bridge_voice.await_app_recording_release_locked(self, recording)

    def _wait_for_sogou_voice_process(self) -> bool:
        return bridge_voice.wait_for_sogou_voice_process(self)

    def _capture_voice_focus_before(self) -> None:
        return bridge_diagnostics.capture_voice_focus_before(self)

    def _log_voice_submission_observation(self):
        return bridge_diagnostics.log_voice_submission_observation(self)


    def _prepare_doubao_voice_physicalizer(
        self,
        tokens: Tuple[str, ...],
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        return bridge_voice.prepare_doubao_voice_physicalizer(
            self,
            _DOUBAO_PROCESS_READY_TIMEOUT_SECONDS,
            tokens,
            cancel_event=cancel_event,
        )











    def _on_pcm_frame(
        self,
        samples,
        *,
        _ble_generation: Optional[int] = None,
        _arrival_sequence: Optional[int] = None,
    ) -> None:
        return bridge_audio.on_pcm_frame(
            self,
            samples,
            _ble_generation=_ble_generation,
            _arrival_sequence=_arrival_sequence,
        )


async def _run(
    *,
    app_factory=None,
    tray_factory=None,
    settings_launcher=None,
    show_notification_icon: bool = True,
    on_runtime_ready=None,
    on_reconnect_ready=None,
    on_settings_reload_ready=None,
    launch_voice_program_on_start: bool = True,
) -> None:
    tray_factory = tray_factory or bridge_tray_windows.BridgeTray
    settings_launcher = settings_launcher or bridge_launcher.launch_settings
    app = (
        RC003App(launch_voice_program_on_start=launch_voice_program_on_start)
        if app_factory is None
        else app_factory()
    )
    loop = asyncio.get_running_loop()
    tray_exit_requested = threading.Event()
    run_task = asyncio.create_task(app.run_forever())

    def open_settings() -> None:
        result = settings_launcher()
        if result.started:
            app._logger.info("notification area: settings opened; pid=%s", result.pid)
        else:
            app._logger.warning(
                "notification area: settings launch failed: %s",
                result.error or "unknown_error",
            )

    def request_exit() -> None:
        try:
            app._logger.info("bridge cancellation requested: source=app_callback")
        except Exception:
            pass
        tray_exit_requested.set()
        loop.call_soon_threadsafe(run_task.cancel)

    def request_tray_exit() -> None:
        try:
            app._logger.info("bridge exit intent: reason=tray_or_legacy_control")
        except Exception:
            pass
        request_exit()

    if on_runtime_ready is not None:
        on_runtime_ready(request_exit)
    if on_reconnect_ready is not None:
        on_reconnect_ready(app.request_connection_retry_now)
    if on_settings_reload_ready is not None:
        on_settings_reload_ready(app.request_settings_reload_now)

    tray = None
    try:
        if show_notification_icon:
            try:
                tray = tray_factory(
                    on_open_settings=open_settings,
                    on_exit_requested=request_tray_exit,
                    status_handler=lambda message: app._logger.info(
                        "notification area: %s", message
                    ),
                )
                if tray.start():
                    app._logger.info("notification area: bridge control icon started")
                else:
                    app._logger.warning(
                        "notification area unavailable: %s",
                        tray.startup_error or "unknown_error",
                    )
            except Exception:
                app._logger.exception("notification area failed to initialize")

        try:
            await run_task
        except asyncio.CancelledError:
            if not tray_exit_requested.is_set():
                raise
            app._logger.info("notification area: graceful bridge exit requested")
    finally:
        try:
            if tray is not None and not tray.stop():
                app._logger.warning("notification area thread did not stop cleanly")
        except Exception as exc:
            app._logger.warning(
                "notification area stop failed: error_type=%s",
                type(exc).__name__,
            )
        finally:
            try:
                await app.stop()
            finally:
                clear_runtime_status = getattr(app, "clear_runtime_status", None)
                if callable(clear_runtime_status):
                    clear_runtime_status()


def main(
    *,
    show_notification_icon: bool = True,
    on_runtime_ready=None,
    on_reconnect_ready=None,
    on_settings_reload_ready=None,
    launch_voice_program_on_start: bool = True,
) -> None:
    asyncio.run(
        _run(
            show_notification_icon=show_notification_icon,
            on_runtime_ready=on_runtime_ready,
            on_reconnect_ready=on_reconnect_ready,
            on_settings_reload_ready=on_settings_reload_ready,
            launch_voice_program_on_start=launch_voice_program_on_start,
        )
    )


if __name__ == "__main__":
    main()
