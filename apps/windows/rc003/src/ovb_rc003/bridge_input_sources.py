"""Arbitrate direct HID and raw input, hand over sources and release listeners."""

from __future__ import annotations

import sys
import threading
import time
from typing import List, Optional

from . import (
    button_gesture,
    element_navigation_control_windows,
    key_mapping,
    quarbor_input_windows,
    raw_input_windows,
    remote_selection,
    voice_key_physicalizer_windows,
    win32_input,
    win32_keys,
)
from .voice_shortcut_session import _VOICE_HOTKEY_BACKEND_DOUBAO, _VOICE_HOTKEY_BACKEND_MARKED
if getattr(sys, "frozen", False):
    from . import xiaomi_input_reports as frida_compat
else:
    from . import frida_compat
from .bridge_mapping import _VOICE_KEY_PHYSICALIZER_DEGRADED_RETRY_WINDOW_SECONDS
from .bridge_service import CleanupIncompleteError


_RAW_FALLBACK_KEY_TOKENS = {
    "mic": "f5",
    "right": "right",
    "left": "left",
    "down": "down",
    "up": "up",
    "ok": "enter",
    "home": "home",
    "menu": "apps",
    "tv": "backtick",
    "power": "vk_5f",
    "volume_mute": "volume_mute",
    "volume_up": "volume_up",
    "volume_down": "volume_down",
    "back": "browser_back",
}


def initialize(bridge) -> None:
    bridge._hid_report_tap: Optional[quarbor_input_windows.QuarborReceiver] = None
    bridge._direct_hid_usages: set[int] = set()
    bridge._direct_hid_report_seq = 0
    bridge._direct_hid_lock = threading.Lock()
    bridge._input_arbitration_lock = threading.RLock()
    # True only after the injected endpoint confirms it copied and cleared
    # a real RC003 report before Windows could translate that report.
    bridge._direct_hid_interception_ready = False
    # The helper reports ATTACHED_WAITING_IO after the hook and lease are
    # armed but before the first intercepted report proves end-to-end I/O.
    # Suspend Raw Input mapping during that short handover so one physical
    # hold cannot be split between two owners.
    bridge._direct_hid_interception_armed = False
    bridge._direct_hid_handover_waiting_for_neutral = False
    bridge._raw_fallback_buttons_down: set[str] = set()
    bridge._raw_fallback_physical_buttons_down: dict[
        str, tuple[str, Optional[str]]
    ] = {}
    bridge._raw_fallback_release_debts: dict[
        str, tuple[set[str], set[str]]
    ] = {}
    bridge._raw_fallback_tracking_active = False
    bridge._raw_fallback_hold_guards: dict[str, tuple[object, object]] = {}
    bridge._raw_fallback_timer_factory = threading.Timer


def start_hid_report_tap(bridge) -> None:
    """Start the upstream-derived tap for usages Windows drops.

    This is independent of the normal Raw Input listener.  A missing or
    unverified Gadget is a button-only degradation and must not prevent
    BLE voice from starting.
    """

    if getattr(sys, "frozen", False):
        return
    bridge._set_runtime_input_state(hid_tap_state="starting")
    tap = frida_compat.RC003HidReportTap(
        bridge._on_direct_hid_report,
        selected_key=bridge._selected_remote_key,
        status_handler=bridge._on_hid_tap_status,
        diagnostic_trace=bridge._diagnostic_trace,
    )
    try:
        if tap.start():
            bridge._hid_report_tap = tap
            bridge._logger.info(
                "startup: RC003 HID report tap thread started; state=%s",
                tap.status,
            )
        else:
            bridge._set_runtime_input_state(hid_tap_state=tap.status)
            bridge._logger.info(
                "startup: RC003 HID report tap unavailable: %s", tap.status
            )
    except Exception:
        bridge._set_runtime_input_state(
            hid_tap_state=frida_compat.HidTapState.FAILED.value
        )
        bridge._logger.exception("startup: RC003 HID report tap failed to start")
        try:
            tap.stop()
        except Exception:
            bridge._logger.exception("startup: RC003 HID report tap cleanup failed")
            bridge._hid_report_tap = tap
            raise


def direct_buttons_for_usages(usages: set[int]) -> set[str]:
    return {
        button
        for usage in usages
        if (button := frida_compat.TAP_USAGE_TO_BUTTON.get(usage)) is not None
    }


def cancel_input_gestures(
    bridge,
    buttons: set[str],
    *,
    reason: str,
    block_until_release: bool,
) -> None:
    if block_until_release:
        bridge._block_input_until_release(buttons)
    bridge._button_combos.reset()
    bridge._button_gestures.reset()
    bridge._key_detection_suppressed_buttons.clear()
    bridge._key_detection_suppression_deadlines.clear()

    if "mic" in buttons:
        with bridge._ordinary_mic_lock:
            bridge._ordinary_mic_sources_down.clear()
            bridge._ordinary_mic_late_sources_down.clear()
            bridge._ordinary_mic_late_source_deadlines.clear()
            bridge._ordinary_mic_sources_seen.clear()
            bridge._ordinary_mic_gesture_started_at = 0.0
            bridge._ordinary_mic_release_guard_until = 0.0
            bridge._ordinary_mic_gesture_active = False
        with bridge._key_detection_mic_lock:
            bridge._reset_key_detection_mic_gesture_locked()
        with bridge._voice_shortcut.lock:
            bridge._voice_mic_gesture_sources_down.clear()
            bridge._voice_mic_gesture_hid_released = True
            if bridge._local_recording or bridge._voice_shortcut.controller.active:
                bridge._release_hold_voice_on_physical_release_locked(reason)
            elif bridge._doubao_session.busy:
                bridge._doubao_session.cancel_current()
            if (
                bridge._voice_mic_gesture_active
                and not bridge._voice_audio_stream_active
            ):
                bridge._finish_voice_mic_gesture()
            bridge._apply_pending_voice_settings_if_idle_locked()

    if buttons:
        bridge._logger.warning(
            "button input ownership cancelled: reason=%s buttons=%s",
            reason,
            sorted(buttons),
        )


def cancel_input_gestures_for_buttons(
    bridge,
    buttons: set[str],
    *,
    reason: str,
    block_until_release: bool,
) -> None:
    """Cancel only input state coupled to the named physical buttons."""

    affected_buttons = set(buttons)
    affected_buttons.update(
        bridge._button_combos.cancel_buttons(affected_buttons)
    )
    if block_until_release:
        bridge._block_input_until_release(affected_buttons)
    bridge._button_gestures.cancel_buttons(affected_buttons)
    bridge._key_detection_suppressed_buttons.difference_update(
        affected_buttons
    )
    for button_id in affected_buttons:
        bridge._key_detection_suppression_deadlines.pop(button_id, None)

    if "mic" in affected_buttons:
        with bridge._ordinary_mic_lock:
            bridge._ordinary_mic_sources_down.clear()
            bridge._ordinary_mic_late_sources_down.clear()
            bridge._ordinary_mic_late_source_deadlines.clear()
            bridge._ordinary_mic_sources_seen.clear()
            bridge._ordinary_mic_gesture_started_at = 0.0
            bridge._ordinary_mic_release_guard_until = 0.0
            bridge._ordinary_mic_gesture_active = False
        with bridge._key_detection_mic_lock:
            bridge._reset_key_detection_mic_gesture_locked()
        with bridge._voice_shortcut.lock:
            bridge._voice_mic_gesture_sources_down.clear()
            bridge._voice_mic_gesture_hid_released = True
            if bridge._local_recording or bridge._voice_shortcut.controller.active:
                bridge._release_hold_voice_on_physical_release_locked(reason)
            elif bridge._doubao_session.busy:
                bridge._doubao_session.cancel_current()
            if (
                bridge._voice_mic_gesture_active
                and not bridge._voice_audio_stream_active
            ):
                bridge._finish_voice_mic_gesture()
            bridge._apply_pending_voice_settings_if_idle_locked()

    if affected_buttons:
        bridge._logger.warning(
            "button input ownership cancelled: reason=%s buttons=%s",
            reason,
            sorted(affected_buttons),
        )


def _active_audio_owns_late_raw_mic(bridge) -> bool:
    """Return whether ATVV audio already owns the current mic press."""

    with bridge._voice_shortcut.lock:
        return (
            bridge._voice_mic_gesture_active
            and bridge._voice_mic_gesture_audio_started
            and bridge._voice_audio_stream_active
            and (
                bridge._voice_shortcut.controller.active
                or bridge._doubao_session.busy
                or bridge._voice_shortcut.pending_tokens is not None
            )
        )


def on_raw_physical_event(
    bridge,
    event: raw_input_windows.RawInputEvent,
    *,
    _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
    _generation: Optional[int] = None,
) -> None:
    """Track the real Windows key independently of a taught button ID."""

    if not bridge._raw_input_callback_is_current(_listener, _generation):
        return
    logical_button = event.button_id
    physical_button = event.windows_button_id
    trace_button = logical_button or physical_button or "unknown"
    trace_source = {
        "keyboard": "raw_keyboard",
        "hid": "raw_hid",
    }.get(event.source, "raw_unknown")
    gesture_id = bridge._diagnostic_trace.begin_gesture(
        trace_button,
        trace_source,
        bool(event.is_pressed),
        vkey=event.vkey if event.vkey is not None else -1,
        scan_code=event.make_code if event.make_code is not None else -1,
        flags=event.flags if event.flags is not None else -1,
    )
    bridge._diagnostic_trace.emit(
        "raw_input_event",
        gesture_id=gesture_id,
        button_id=event.button_id or "",
        windows_button_id=event.windows_button_id or "",
        edge="down" if event.is_pressed else "up",
        vkey=event.vkey if event.vkey is not None else -1,
        make_code=event.make_code if event.make_code is not None else -1,
        flags=event.flags if event.flags is not None else -1,
        raw_source=event.source,
        interception_armed=bool(bridge._direct_hid_interception_armed),
        interception_ready=bool(bridge._direct_hid_interception_ready),
    )
    if bridge._runtime_hid_tap_state == "system_keys":
        return
    signature = raw_input_windows.physical_signature(event)
    with bridge._input_arbitration_lock:
        if not bridge._raw_input_callback_is_current(
            _listener,
            _generation,
        ):
            return
        bridge._raw_fallback_tracking_active = True

        if not event.is_pressed:
            bridge._diagnostic_trace.emit(
                "raw_input_decision",
                gesture_id=gesture_id,
                button_id=trace_button,
                decision="release_tracking",
            )
            tracked = bridge._raw_fallback_physical_buttons_down.pop(
                signature,
                None,
            )
            debt_logical_buttons, debt_physical_buttons = (
                bridge._raw_fallback_release_debts.pop(
                    signature,
                    (set(), set()),
                )
            )
            released_buttons = (
                set(debt_logical_buttons) | set(debt_physical_buttons)
            )
            if tracked is not None:
                released_buttons.add(tracked[0])
                if tracked[1] is not None:
                    released_buttons.add(tracked[1])
            else:
                if logical_button is not None:
                    released_buttons.add(logical_button)
                if physical_button is not None:
                    released_buttons.add(physical_button)
            remaining = [
                {
                    candidate
                    for candidate in tracked_pair
                    if candidate is not None
                }
                for tracked_pair in (
                    bridge._raw_fallback_physical_buttons_down.values()
                )
            ] + [
                set(logical_buttons) | set(physical_buttons)
                for logical_buttons, physical_buttons in (
                    bridge._raw_fallback_release_debts.values()
                )
            ]
            with bridge._direct_hid_lock:
                direct_buttons = bridge._direct_buttons_for_usages(
                    bridge._direct_hid_usages
                )
            for blocked_button in released_buttons:
                if (
                    blocked_button not in direct_buttons
                    and all(
                        blocked_button not in candidate
                        for candidate in remaining
                    )
                ):
                    bridge._input_rearm_blocked_buttons.discard(
                        blocked_button
                    )
            return

        if not bridge._accept_input_events:
            bridge._diagnostic_trace.emit(
                "raw_input_decision",
                gesture_id=gesture_id,
                button_id=trace_button,
                decision="ignored",
                reason="input_not_accepted",
            )
            return
        release_debt = bridge._raw_fallback_release_debts.get(signature)
        if release_debt is not None:
            bridge._diagnostic_trace.emit(
                "raw_input_decision",
                gesture_id=gesture_id,
                button_id=trace_button,
                decision="blocked",
                reason="release_debt",
            )
            debt_logical_buttons, debt_physical_buttons = release_debt
            if logical_button is not None:
                debt_logical_buttons.add(logical_button)
            if physical_button is not None:
                debt_physical_buttons.add(physical_button)
            bridge._block_input_until_release(
                set(debt_logical_buttons) | set(debt_physical_buttons)
            )
            if physical_button in _RAW_FALLBACK_KEY_TOKENS:
                bridge._release_raw_fallback_keyups(
                    {physical_button},
                    reason="raw_release_debt_repeat",
                )
            return
        if logical_button is None:
            bridge._diagnostic_trace.emit(
                "raw_input_decision",
                gesture_id=gesture_id,
                button_id=trace_button,
                decision="ignored",
                reason="unmapped_physical_key",
            )
            return
        was_new = signature not in bridge._raw_fallback_physical_buttons_down
        tracked = bridge._raw_fallback_physical_buttons_down.setdefault(
            signature,
            (logical_button, physical_button),
        )
        tracked_logical, tracked_physical = tracked
        if not (
            bridge._direct_hid_interception_armed
            or bridge._direct_hid_interception_ready
        ):
            bridge._diagnostic_trace.emit(
                "raw_input_decision",
                gesture_id=gesture_id,
                button_id=trace_button,
                decision="windows_original",
                reason="hid_interception_not_armed",
            )
            return

        physical_was_blocked = (
            tracked_physical in bridge._input_rearm_blocked_buttons
        )
        blocked_buttons = {tracked_logical}
        if tracked_physical is not None:
            blocked_buttons.add(tracked_physical)
        with bridge._direct_hid_lock:
            direct_buttons = bridge._direct_buttons_for_usages(
                bridge._direct_hid_usages
            )
        raw_only_buttons = set(blocked_buttons) - direct_buttons
        if (
            "mic" in raw_only_buttons
            and _active_audio_owns_late_raw_mic(bridge)
        ):
            # AudioStarted can beat both the duplicated Windows F5 edge
            # and the direct HID report. The active ATVV gesture remains
            # authoritative until HID-up or AudioStopped closes it.
            raw_only_buttons.discard("mic")
        newly_quarantined = was_new and not physical_was_blocked
        if newly_quarantined:
            # A late Raw Input down is the Windows-side duplicate of a
            # report already owned by direct HID. Quarantine only aliases
            # that direct HID is not currently holding; the real HID up
            # must remain the sole release edge for the active gesture.
            if raw_only_buttons:
                bridge._cancel_input_gestures_for_buttons(
                    raw_only_buttons,
                    reason="late_raw_after_hid_handover",
                    block_until_release=True,
                )
            bridge._diagnostic_trace.emit(
                "raw_input_decision",
                gesture_id=gesture_id,
                button_id=trace_button,
                decision="quarantined",
                reason="late_raw_after_hid_handover",
                late=True,
            )
        else:
            bridge._block_input_until_release(raw_only_buttons)
            bridge._diagnostic_trace.emit(
                "raw_input_decision",
                gesture_id=gesture_id,
                button_id=trace_button,
                decision="blocked",
                reason="already_quarantined",
            )
        if newly_quarantined and tracked_physical in _RAW_FALLBACK_KEY_TOKENS:
            bridge._release_raw_fallback_keyups(
                {tracked_physical},
                reason="late_raw_after_hid_handover",
            )


def take_raw_fallback_physical_buttons_locked(
    bridge,
    logical_buttons: set[str],
) -> set[str]:
    matched_signatures = {
        signature
        for signature, (logical_button, _physical_button) in (
            bridge._raw_fallback_physical_buttons_down.items()
        )
        if logical_button in logical_buttons
    }
    physical_buttons = {
        bridge._raw_fallback_physical_buttons_down[signature][1]
        for signature in matched_signatures
        if bridge._raw_fallback_physical_buttons_down[signature][1]
        in _RAW_FALLBACK_KEY_TOKENS
    }
    for signature in matched_signatures:
        tracked = bridge._raw_fallback_physical_buttons_down.pop(
            signature,
            None,
        )
        if tracked is not None:
            release_debt = bridge._raw_fallback_release_debts.setdefault(
                signature,
                (set(), set()),
            )
            debt_logical_buttons, debt_physical_buttons = release_debt
            debt_logical_buttons.add(tracked[0])
            if tracked[1] is not None:
                debt_physical_buttons.add(tracked[1])

    # Compatibility for injected test owners and old listener fakes that
    # do not expose raw physical events. The real listener always enables
    # tracking before it can emit a logical edge, so production remaps
    # never guess the logical key here.
    if not bridge._raw_fallback_tracking_active:
        physical_buttons.update(
            logical_button
            for logical_button in logical_buttons
            if logical_button in _RAW_FALLBACK_KEY_TOKENS
        )
    return physical_buttons


def raw_fallback_tracked_button_ids_locked(
    bridge,
) -> tuple[set[str], set[str]]:
    logical_buttons = {
        logical_button
        for logical_button, _physical_button in (
            bridge._raw_fallback_physical_buttons_down.values()
        )
    }
    physical_buttons = {
        physical_button
        for _logical_button, physical_button in (
            bridge._raw_fallback_physical_buttons_down.values()
        )
        if physical_button in _RAW_FALLBACK_KEY_TOKENS
    }
    return logical_buttons, physical_buttons


def windows_buttons_down_before_hid_handover(
    bridge,
) -> Optional[set[str]]:
    buttons_down: set[str] = set()
    try:
        for button, token in _RAW_FALLBACK_KEY_TOKENS.items():
            vk_codes = win32_keys.resolve_vk_codes((token,))
            if any(
                bridge._raw_windows_key_down_query(vk_code)
                for vk_code in vk_codes
            ):
                buttons_down.add(button)
    except Exception as exc:  # noqa: BLE001 - unknown state fails closed
        bridge._logger.warning(
            "Windows key state unavailable during HID handover: error_type=%s",
            type(exc).__name__,
        )
        return None
    return buttons_down


def release_raw_fallback_keyups(
    bridge,
    physical_buttons: set[str],
    *,
    reason: str,
) -> None:
    tokens = tuple(
        dict.fromkeys(
            token
            for button in sorted(physical_buttons)
            if (token := _RAW_FALLBACK_KEY_TOKENS.get(button)) is not None
        )
    )
    if not tokens:
        return
    with bridge._button_action_lock:
        pending = bridge._button_key_release_pending or ()
        owed_tokens = tuple(dict.fromkeys((*pending, *tokens)))
        bridge._button_key_release_pending = owed_tokens
        if bridge._release_pending_button_keys():
            bridge._logger.info(
                "raw Windows key-up safety release completed: reason=%s buttons=%s",
                reason,
                sorted(physical_buttons),
            )


def cancel_raw_fallback_hold_guard_locked(bridge, button_id: str) -> None:
    guard = bridge._raw_fallback_hold_guards.pop(button_id, None)
    if guard is None:
        return
    _token, timer = guard
    cancel = getattr(timer, "cancel", None)
    if callable(cancel):
        try:
            cancel()
        except BaseException as exc:  # noqa: BLE001 - token is already invalid
            bridge._logger.warning(
                "raw fallback hold timer cancel failed: button=%s error_type=%s",
                button_id,
                type(exc).__name__,
            )


def cancel_all_raw_fallback_hold_guards_locked(bridge) -> None:
    for button_id in tuple(bridge._raw_fallback_hold_guards):
        bridge._cancel_raw_fallback_hold_guard_locked(button_id)


def arm_raw_fallback_hold_guard_locked(bridge, button_id: str) -> bool:
    bridge._cancel_raw_fallback_hold_guard_locked(button_id)
    token = object()
    try:
        timer = bridge._raw_fallback_timer_factory(
            button_gesture.ButtonGestureDispatcher.MAX_HOLD_SECONDS,
            lambda button_id=button_id, token=token: (
                _raw_fallback_hold_timeout(bridge, button_id, token)
            ),
        )
        if isinstance(timer, threading.Thread):
            timer.daemon = True
        bridge._raw_fallback_hold_guards[button_id] = (token, timer)
        timer.start()
    except BaseException as exc:  # noqa: BLE001 - immediately release the key
        current = bridge._raw_fallback_hold_guards.get(button_id)
        if current is not None and current[0] is token:
            bridge._raw_fallback_hold_guards.pop(button_id, None)
        bridge._logger.error(
            "raw fallback hold timer failed to start: button=%s error_type=%s",
            button_id,
            type(exc).__name__,
        )
        return False
    return True


def _raw_fallback_hold_timeout(bridge, button_id: str, token: object) -> None:
    with bridge._input_arbitration_lock:
        guard = bridge._raw_fallback_hold_guards.get(button_id)
        if guard is None or guard[0] is not token:
            return
        bridge._raw_fallback_hold_guards.pop(button_id, None)
        if button_id not in bridge._raw_fallback_buttons_down:
            return
        bridge._raw_fallback_buttons_down.discard(button_id)
        physical_buttons = bridge._take_raw_fallback_physical_buttons_locked(
            {button_id}
        )
        bridge._block_input_until_release(
            {button_id} | physical_buttons
        )
        bridge._release_raw_fallback_keyups(
            physical_buttons,
            reason="raw_fallback_hold_timeout",
        )
        bridge._logger.warning(
            "raw Windows key held for %.0fs; forced release until physical up: "
            "button=%s",
            button_gesture.ButtonGestureDispatcher.MAX_HOLD_SECONDS,
            button_id,
        )


def on_raw_input_device_removed(
    bridge,
    *,
    _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
    _generation: Optional[int] = None,
) -> None:
    if not bridge._raw_input_callback_is_current(_listener, _generation):
        return
    with bridge._input_arbitration_lock:
        if not bridge._raw_input_callback_is_current(
            _listener,
            _generation,
        ):
            return
        with bridge._raw_input_lifecycle_lock:
            resolved_generation = (
                bridge._raw_input_generation
                if _generation is None
                else int(_generation)
            )
            bridge._raw_input_lost_generation = resolved_generation
        bridge._set_runtime_input_state(raw_input_state="device_removed")
        with bridge._direct_hid_lock:
            direct_buttons = bridge._direct_buttons_for_usages(
                bridge._direct_hid_usages
            )
            bridge._direct_hid_usages.clear()
        tracked_logical_buttons, tracked_physical_buttons = (
            bridge._raw_fallback_tracked_button_ids_locked()
        )
        raw_fallback_buttons = (
            set(bridge._raw_fallback_buttons_down)
            | tracked_logical_buttons
        )
        raw_fallback_physical_buttons = (
            bridge._take_raw_fallback_physical_buttons_locked(
                raw_fallback_buttons
            )
        )
        bridge._cancel_all_raw_fallback_hold_guards_locked()
        lost_buttons = (
            raw_fallback_buttons
            | tracked_physical_buttons
            | direct_buttons
            | set(bridge._input_rearm_blocked_buttons)
        )
        bridge._direct_hid_interception_ready = False
        bridge._direct_hid_interception_armed = False
        bridge._direct_hid_handover_waiting_for_neutral = False
        bridge._raw_fallback_buttons_down.clear()
        bridge._input_rearm_blocked_buttons.clear()
        # The Raw Input collection can be re-enumerated while the
        # separately owned HID tap is still alive. Preserve a guard for
        # direct buttons that were down until a later neutral report or
        # matching release proves the old hold is over.
        bridge._block_input_until_release(lost_buttons)
        bridge._cancel_input_gestures(
            lost_buttons,
            reason="raw_input_device_removed",
            block_until_release=False,
        )
        bridge._release_raw_fallback_keyups(
            raw_fallback_physical_buttons,
            reason="raw_input_device_removed",
        )
    bridge._logger.warning("RC003 Raw Input device removed; requesting reconnect")
    with bridge._raw_input_lifecycle_lock:
        if bridge._raw_input_callback_is_current(_listener, _generation):
            bridge._schedule_raw_input_recovery_locked()
    bridge._supervisor.request_reconnect()


def on_raw_input_corruption(
    bridge,
    reason: str,
    *,
    _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
    _generation: Optional[int] = None,
) -> None:
    """Cancel Raw Input ownership while preserving the physical release."""

    if not bridge._raw_input_callback_is_current(_listener, _generation):
        return
    with bridge._input_arbitration_lock:
        if not bridge._raw_input_callback_is_current(
            _listener,
            _generation,
        ):
            return
        affected_buttons = bridge._cancel_raw_input_ownership_locked(
            reason=f"raw_input_corruption_{reason}"
        )
        if reason in {
            "raw_input_header_unavailable",
            "raw_input_listener_exited",
        }:
            with bridge._raw_input_lifecycle_lock:
                resolved_generation = (
                    bridge._raw_input_generation
                    if _generation is None
                    else int(_generation)
                )
                bridge._raw_input_lost_generation = resolved_generation
                bridge._schedule_raw_input_recovery_locked()
            bridge._set_runtime_input_state(raw_input_state="recovering")
    bridge._logger.warning(
        "RC003 Raw Input data rejected: reason=%s cancelled_buttons=%s",
        reason,
        sorted(affected_buttons),
    )


def on_physical_keyboard_tracking_lost(
    bridge,
    reason: str,
    *,
    _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
    _generation: Optional[int] = None,
) -> None:
    """End an unsafe ordinary-key HOLD; future downs fail closed."""

    with bridge._input_arbitration_lock:
        if not bridge._raw_input_callback_is_current(
            _listener,
            _generation,
        ):
            return
        with bridge._raw_input_lifecycle_lock:
            resolved_generation = (
                bridge._raw_input_generation
                if _generation is None
                else int(_generation)
            )
            bridge._raw_input_lost_generation = resolved_generation
            bridge._schedule_raw_input_recovery_locked()
        bridge._set_raw_listener_state("unhealthy")
        if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
            host = bridge._chromecast_runtime.voice_host
            if host is not None:
                host.cancel_recording()
        with bridge._voice_shortcut.lock:
            tokens = tuple(bridge._voice_shortcut.hotkey.modifiers) + (
                bridge._voice_shortcut.hotkey.key,
            )
            active_hold = (
                bridge._voice_shortcut.controller.active
                or bridge._voice_shortcut.pending_tokens is not None
            )
            if (bridge._remote_profile != remote_selection.CHROMECAST_PROFILE
                    and active_hold and not win32_input.can_begin_tracked_hold(tokens)):
                bridge._force_voice_hold_release_locked(
                    "physical keyboard tracking lost"
                )
        bridge._release_pending_button_keys()
    bridge._logger.warning(
        "physical keyboard tracking lost: reason=%s; unsafe held shortcuts disabled",
        reason,
    )


def on_voice_key_physicalizer_tracking_lost(
    bridge,
    physicalizer: Optional[
        voice_key_physicalizer_windows.VoiceKeyPhysicalizer
    ] = None,
    generation: Optional[int] = None,
) -> None:
    """Release an active marked right-Alt hold before the hook disappears."""

    with bridge._voice_key_physicalizer_lifecycle_lock:
        current = bridge._voice_key_physicalizer
        current_generation = bridge._voice_key_physicalizer_generation
        resolved_physicalizer = physicalizer or current
        resolved_generation = (
            current_generation if generation is None else int(generation)
        )
        if (
            resolved_physicalizer is None
            or current is not resolved_physicalizer
            or current_generation != resolved_generation
            or bridge._voice_key_physicalizer_stopping
        ):
            return
        bridge._voice_key_physicalizer_lost_generation = resolved_generation
        bridge._voice_key_physicalizer_ready = False
    bridge._set_runtime_input_state(
        voice_key_physicalizer_state="recovering"
    )
    if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
        host = bridge._chromecast_runtime.voice_host
        if host is not None:
            wait_for_release = getattr(
                host,
                "cancel_recording_and_wait",
                None,
            )
            if callable(wait_for_release):
                wait_for_release(2.5)
            else:
                host.cancel_recording()
        with bridge._voice_key_physicalizer_lifecycle_lock:
            if (
                bridge._voice_key_physicalizer is resolved_physicalizer
                and bridge._voice_key_physicalizer_generation
                == resolved_generation
                and not bridge._voice_key_physicalizer_stopping
            ):
                bridge._schedule_voice_key_physicalizer_recovery_locked()
        bridge._logger.warning(
            "voice key physicalizer stopped unexpectedly; "
            "Chromecast voice cancelled and recovery scheduled"
        )
        return
    raw_tracking_available = (
        raw_input_windows.physical_keyboard_tracking_available()
    )
    with bridge._voice_shortcut.lock:
        tokens = tuple(bridge._voice_shortcut.hotkey.modifiers) + (
            bridge._voice_shortcut.hotkey.key,
        )
        try:
            uses_right_alt = (
                win32_keys.VK_CODES["ralt"]
                in win32_keys.resolve_vk_codes(tokens)
            )
        except win32_keys.UnknownKeyTokenError:
            uses_right_alt = False
        active_hold = (
            bridge._voice_shortcut.controller.active
            or bridge._voice_shortcut.pending_tokens is not None
        )
        if (
            active_hold
            and (
                not raw_tracking_available
                or (
                    uses_right_alt
                    and bridge._configured_voice_hotkey_backend()
                    in {
                        _VOICE_HOTKEY_BACKEND_MARKED,
                        _VOICE_HOTKEY_BACKEND_DOUBAO,
                    }
                )
            )
        ):
            bridge._force_voice_hold_release_locked(
                "voice key physicalizer stopped unexpectedly"
            )
    if not raw_tracking_available:
        bridge._release_pending_button_keys()
    with bridge._voice_key_physicalizer_lifecycle_lock:
        if (
            bridge._voice_key_physicalizer is resolved_physicalizer
            and bridge._voice_key_physicalizer_generation
            == resolved_generation
            and not bridge._voice_key_physicalizer_stopping
        ):
            bridge._schedule_voice_key_physicalizer_recovery_locked()
    bridge._logger.warning(
        "voice key physicalizer stopped unexpectedly; recovery scheduled"
    )


def on_voice_key_physicalizer_health_failure(
    bridge,
    physicalizer: voice_key_physicalizer_windows.VoiceKeyPhysicalizer,
    generation: int,
    reason: str,
    snapshot: voice_key_physicalizer_windows.PhysicalizerHealthSnapshot,
) -> None:
    """Close admission immediately and recover only after owned cleanup."""

    with bridge._voice_key_physicalizer_lifecycle_lock:
        if (
            bridge._voice_key_physicalizer is not physicalizer
            or bridge._voice_key_physicalizer_generation != int(generation)
            or bridge._voice_key_physicalizer_stopping
        ):
            return
        bridge._voice_key_physicalizer_ready = False
        bridge._voice_key_physicalizer_degraded_retry_deadline = (
            time.monotonic()
            + _VOICE_KEY_PHYSICALIZER_DEGRADED_RETRY_WINDOW_SECONDS
        )
        bridge._schedule_voice_key_physicalizer_recovery_locked()
    bridge._set_runtime_input_state(
        voice_key_physicalizer_state="recovering"
    )
    try:
        bridge._diagnostic_trace.emit(
            "voice_key_physicalizer_health",
            status="degraded",
            reason=str(reason),
            app_generation=int(generation),
            **snapshot.trace_fields(),
        )
    except BaseException:
        pass
    bridge._logger.warning(
        "voice key physicalizer degraded after required acknowledgement "
        "failure; new voice starts blocked until owned cleanup completes: "
        "generation=%s tracker_generation=%s callback_delta=%s marker_delta=%s",
        generation,
        snapshot.generation,
        snapshot.receipt_callback_entry_delta,
        snapshot.receipt_marker_callback_delta,
    )


def on_hid_tap_status(bridge, status: str, detail: str) -> None:
    bridge._diagnostic_trace.emit(
        "hid_tap_status",
        status=str(status),
        detail=str(detail or ""),
    )
    bridge._set_runtime_input_state(hid_tap_state=status)
    interception_ready = status == frida_compat.HidTapState.READY.value
    interception_armed = status in {
        frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
        frida_compat.HidTapState.READY.value,
    }
    message = "RC003 HID report tap state: %s"
    args = [status]
    if detail:
        message += " detail=%s"
        args.append(detail)
    with bridge._input_arbitration_lock:
        newly_armed = (
            interception_armed
            and not bridge._direct_hid_interception_armed
        )
        if not interception_ready and bridge._direct_hid_interception_ready:
            bridge._logger.warning(message, *args)
            with bridge._direct_hid_lock:
                stale_usages = set(bridge._direct_hid_usages)
                bridge._direct_hid_usages.clear()
            stale_buttons = bridge._direct_buttons_for_usages(stale_usages)
            bridge._cancel_input_gestures(
                stale_buttons,
                reason="hid_tap_ownership_lost",
                block_until_release=True,
            )
        else:
            bridge._logger.info(message, *args)
        if newly_armed:
            # ATTACHED_WAITING_IO is emitted only after the helper has
            # acknowledged the interception lease. Cancel any in-flight
            # Raw Input gesture instead of completing it as a click, then
            # ignore the same physical hold until its real release arrives.
            windows_buttons_down = (
                set()
                if getattr(bridge._hid_report_tap, "native_copy_interception", False) is True
                else bridge._windows_buttons_down_before_hid_handover()
            )
            bridge._direct_hid_handover_waiting_for_neutral = (
                windows_buttons_down is None
            )
            windows_buttons_down = windows_buttons_down or set()
            tracked_logical_buttons, tracked_physical_buttons = (
                bridge._raw_fallback_tracked_button_ids_locked()
            )
            raw_fallback_buttons = (
                set(bridge._raw_fallback_buttons_down)
                | tracked_logical_buttons
            )
            raw_fallback_physical_buttons = (
                bridge._take_raw_fallback_physical_buttons_locked(
                    raw_fallback_buttons
                )
            )
            handover_buttons = (
                raw_fallback_buttons
                | tracked_physical_buttons
                | windows_buttons_down
            )
            bridge._cancel_all_raw_fallback_hold_guards_locked()
            bridge._cancel_input_gestures(
                handover_buttons,
                reason="hid_tap_handover",
                block_until_release=True,
            )
            bridge._release_raw_fallback_keyups(
                raw_fallback_physical_buttons | windows_buttons_down,
                reason="hid_tap_handover",
            )
            bridge._raw_fallback_buttons_down.clear()
        elif not interception_armed:
            bridge._direct_hid_handover_waiting_for_neutral = False
        bridge._direct_hid_interception_armed = interception_armed
        bridge._direct_hid_interception_ready = interception_ready


def on_direct_hid_report(bridge, report_id: int, payload: bytes) -> None:
    """Translate every RC003 keyboard HID usage into button edges.

    The injected Gadget copies the report and clears its keyboard usages
    before Windows translates them. This callback therefore owns custom
    mapping only after the tap reports verified interception. Raw Keyboard
    remains observation/fallback and never adds a second mapped action.
    """

    observed_ns = time.perf_counter_ns()
    with bridge._input_arbitration_lock:
        bridge._direct_hid_report_seq += 1
        callback_seq = bridge._direct_hid_report_seq

        def record_decision(reason: str, **fields: object) -> None:
            if bridge._diagnostic_trace.enabled:
                bridge._diagnostic_trace.emit(
                    "hid_report_decision",
                    callback_seq=callback_seq,
                    reason=reason,
                    resulting_usages=sorted(bridge._direct_hid_usages),
                    **fields,
                )

        if bridge._diagnostic_trace.enabled:
            bridge._diagnostic_trace.emit(
                "hid_report",
                callback_seq=callback_seq,
                observed_perf_counter_ns=observed_ns,
                report_id=int(report_id),
                report_length=len(payload),
                report_hex=(
                    payload.hex() if report_id == 1 and len(payload) == 6 else ""
                ),
                previous_usages=sorted(bridge._direct_hid_usages),
                accept_input=bridge._accept_input_events,
                interception_armed=bridge._direct_hid_interception_armed,
                interception_ready=bridge._direct_hid_interception_ready,
                waiting_for_neutral=bridge._direct_hid_handover_waiting_for_neutral,
            )
        tap = bridge._hid_report_tap
        tap_reports_ready = (
            tap is not None
            and tap.status == frida_compat.HidTapState.READY.value
        )
        if (
            not bridge._accept_input_events
            or report_id != 1
            or len(payload) != 6
        ):
            record_decision(
                "input_disabled" if not bridge._accept_input_events else "invalid_report"
            )
            return
        if not bridge._direct_hid_interception_ready:
            if not tap_reports_ready:
                record_decision("tap_not_ready")
                return
            # A newly received, validated tap report is stronger evidence
            # than the Raw Input collection-removal notification. Restore
            # local ownership without waiting for a duplicate status event.
            if not bridge._direct_hid_interception_armed:
                windows_buttons_down = (
                    set()
                    if getattr(tap, "native_copy_interception", False) is True
                    else bridge._windows_buttons_down_before_hid_handover()
                )
                bridge._direct_hid_handover_waiting_for_neutral = (
                    windows_buttons_down is None
                )
                if windows_buttons_down:
                    bridge._block_input_until_release(windows_buttons_down)
                    bridge._release_raw_fallback_keyups(
                        windows_buttons_down,
                        reason="hid_tap_report_revalidated",
                    )
            bridge._direct_hid_interception_armed = True
            bridge._direct_hid_interception_ready = True
        elif tap is not None and not tap_reports_ready:
            # The tap updates its own state before invoking the app status
            # callback. Reject a report that raced that callback.
            record_decision("tap_lost_readiness")
            return
        active = {
            int.from_bytes(payload[index : index + 2], "little")
            for index in range(0, len(payload), 2)
        } & set(frida_compat.TAP_USAGE_TO_BUTTON)
        active_buttons = bridge._direct_buttons_for_usages(active)
        with bridge._direct_hid_lock:
            previous = bridge._direct_hid_usages
            previous_buttons = bridge._direct_buttons_for_usages(previous)
            if bridge._direct_hid_handover_waiting_for_neutral:
                if active:
                    bridge._block_input_until_release(
                        active_buttons | previous_buttons
                    )
                    bridge._direct_hid_usages = set(active)
                    record_decision("waiting_for_neutral")
                    return
                bridge._direct_hid_handover_waiting_for_neutral = False
            if not active:
                # A verified neutral tap snapshot proves that every
                # pre-handover Raw physical edge has ended. Drop those
                # records so a later press cannot inherit stale ownership.
                bridge._raw_fallback_physical_buttons_down.clear()
                bridge._raw_fallback_release_debts.clear()
            bridge._input_rearm_blocked_buttons.difference_update(
                bridge._input_rearm_blocked_buttons
                - active_buttons
                - previous_buttons
            )
            if active == previous:
                record_decision("unchanged")
                return
            pressed = active - previous
            released = previous - active
            bridge._direct_hid_usages = set(active)
        record_decision(
            "edges",
            pressed_usages=sorted(pressed),
            released_usages=sorted(released),
        )
        for usage in sorted(released):
            button = frida_compat.TAP_USAGE_TO_BUTTON[usage]
            bridge._logger.info(
                "RC003 direct HID usage up: 0x%04x -> %s",
                usage,
                button,
            )
            bridge._record_rc003_direction_edge(usage, False)
            bridge._on_button_event(
                button,
                False,
                event_source="hid_tap",
                hid_usage=usage,
            )
        with bridge._button_mapping_lock:
            combo_modifier = key_mapping.button_combo_modifier(bridge._bindings)
        for usage in sorted(
            pressed,
            key=lambda candidate: (
                frida_compat.TAP_USAGE_TO_BUTTON[candidate] != combo_modifier,
                candidate,
            ),
        ):
            button = frida_compat.TAP_USAGE_TO_BUTTON[usage]
            bridge._logger.info(
                "RC003 direct HID usage down: 0x%04x -> %s",
                usage,
                button,
            )
            bridge._record_rc003_direction_edge(usage, True)
            bridge._on_button_event(
                button,
                True,
                event_source="hid_tap",
                hid_usage=usage,
            )


def record_rc003_direction_edge(
    bridge,
    usage: int,
    is_pressed: bool,
) -> None:
    # The native report is already neutral before the kernel copy. Arming
    # the old global gate here could consume an unrelated keyboard arrow.
    if getattr(bridge._hid_report_tap, "native_copy_interception", False) is True:
        return
    key = frida_compat.TAP_DIRECTION_USAGE_TO_KEY.get(int(usage))
    if key is None:
        return
    vk, scan_code, extended = key
    with bridge._voice_key_physicalizer_lifecycle_lock:
        physicalizer = bridge._voice_key_physicalizer
        physicalizer_ready = bridge._voice_key_physicalizer_ready
    recorder = getattr(physicalizer, "record_rc003_direction_edge", None)
    if physicalizer_ready and callable(recorder):
        try:
            if recorder(vk, scan_code, extended, is_pressed):
                return
        except Exception:
            bridge._logger.exception(
                "RC003 global direction ownership failed; navigation fallback used"
            )
    element_navigation_control_windows.record_rc003_direction_edge(
        vk,
        scan_code,
        extended,
        is_pressed,
    )


def stop_input_channels(bridge, doubao_attempt_join_timeout_seconds) -> None:
    """Stop process-lifetime input resources exactly once at worker exit."""

    failures: List[str] = []
    with bridge._voice_key_physicalizer_lifecycle_lock:
        bridge._voice_key_physicalizer_stopping = True
        bridge._voice_key_physicalizer_generation += 1
        bridge._voice_key_physicalizer_degraded_retry_deadline = 0.0
        bridge._cancel_voice_key_physicalizer_retry_locked()
    with bridge._input_arbitration_lock:
        with bridge._raw_input_lifecycle_lock:
            bridge._raw_input_stopping = True
            bridge._chromecast_raw_run = None
            bridge._raw_input_generation += 1
            bridge._cancel_raw_input_retry_locked()
    with bridge._button_action_lock:
        bridge._button_input_release_retry_stopping = True
        bridge._cancel_button_input_release_retry_locked(reset_delay=False)
    with bridge._voice_shortcut.lock:
        bridge._voice_shortcut.retry_stopping = True
        bridge._voice_shortcut.cancel_release_retry(reset_delay=False)
        bridge._doubao_session.cancel_current()

    doubao_attempt_settled = bridge._doubao_session.wait_current(
        doubao_attempt_join_timeout_seconds
    )
    if not doubao_attempt_settled:
        failures.append(
            "Doubao startup attempt did not settle; input owners retained"
        )
    else:
        try:
            bridge._doubao_keyboard_host.close()
        except (OSError, RuntimeError, TimeoutError):
            failures.append("Doubao virtual keyboard did not close; owner retained")

    # Input loss is cancellation, not a click. Clear gesture timers before
    # listener shutdown emits forced releases, and release any Windows key
    # whose original down was deliberately allowed through during fallback.
    bridge._button_combos.reset()
    bridge._button_gestures.reset()
    with bridge._input_arbitration_lock:
        bridge._cancel_all_raw_fallback_hold_guards_locked()
        tracked_logical_buttons, _tracked_physical_buttons = (
            bridge._raw_fallback_tracked_button_ids_locked()
        )
        raw_fallback_physical_buttons = (
            bridge._take_raw_fallback_physical_buttons_locked(
                set(bridge._raw_fallback_buttons_down)
                | tracked_logical_buttons
            )
        )
        bridge._release_raw_fallback_keyups(
            raw_fallback_physical_buttons,
            reason="input_channels_stopping",
        )

    # Keep dispatch enabled until both listeners have emitted their forced
    # release edges. The HID tap is stopped first so its explicit disable
    # handshake restores the Windows path before Raw Input is closed.
    if bridge._hid_report_tap is not None:
        try:
            bridge._hid_report_tap.stop()
            bridge._hid_report_tap = None
            bridge._set_runtime_input_state(hid_tap_state="stopped")
        except Exception:
            bridge._set_runtime_input_state(hid_tap_state="failed_stopping")
            bridge._logger.exception(
                "cleanup: stopping the RC003 HID report tap failed"
            )
            failures.append("RC003 HID report tap did not stop; owner retained")
    else:
        bridge._set_runtime_input_state(hid_tap_state="stopped")

    keyboard_release_complete = True
    if not bridge._release_pending_button_keys():
        keyboard_release_complete = False
        failures.append(
            "ordinary button key safety release did not fully deliver; "
            "keyboard trackers retained"
        )
    if not bridge._release_pending_button_mouse():
        failures.append(
            "ordinary button mouse safety release did not fully deliver; "
            "state retained"
        )

    with bridge._voice_shortcut.lock:
        if bridge._voice_shortcut.pending_tokens is not None:
            if bridge._voice_shortcut.release_pending():
                bridge._voice_shortcut.controller.cancel_pending()
            else:
                keyboard_release_complete = False
                failures.append(
                    "voice hotkey final safety release did not fully deliver; "
                    "keyboard trackers retained"
                )

    if keyboard_release_complete:
        with bridge._raw_input_operation_lock:
            listener = bridge._hid_listener
            if listener is not None:
                try:
                    listener.stop()
                    with bridge._raw_input_lifecycle_lock:
                        if bridge._hid_listener is listener:
                            bridge._hid_listener = None
                            bridge._raw_fallback_tracking_active = False
                    bridge._set_runtime_input_state(raw_input_state="stopped")
                except Exception:
                    bridge._set_runtime_input_state(
                        raw_input_state="failed_stopping"
                    )
                    bridge._logger.exception(
                        "cleanup: stopping the Raw Input listener failed"
                    )
                    failures.append(
                        "Raw Input listener did not stop; owner retained"
                    )
            else:
                bridge._set_runtime_input_state(raw_input_state="stopped")
    else:
        bridge._set_runtime_input_state(raw_input_state="retained_for_cleanup")

    with bridge._voice_shortcut.lock:
        bridge._accept_input_events = False

    with bridge._direct_hid_lock:
        bridge._direct_hid_usages.clear()
    with bridge._input_arbitration_lock:
        bridge._direct_hid_interception_ready = False
        bridge._direct_hid_interception_armed = False
        bridge._direct_hid_handover_waiting_for_neutral = False
        bridge._cancel_all_raw_fallback_hold_guards_locked()
        bridge._raw_fallback_buttons_down.clear()
        bridge._raw_fallback_physical_buttons_down.clear()
        bridge._raw_fallback_release_debts.clear()
        bridge._input_rearm_blocked_buttons.clear()
    bridge._key_detection_suppressed_buttons.clear()
    bridge._key_detection_suppression_deadlines.clear()
    with bridge._ordinary_mic_lock:
        bridge._ordinary_mic_sources_down.clear()
        bridge._ordinary_mic_late_sources_down.clear()
        bridge._ordinary_mic_late_source_deadlines.clear()
        bridge._ordinary_mic_sources_seen.clear()
        bridge._ordinary_mic_gesture_started_at = 0.0
        bridge._ordinary_mic_release_guard_until = 0.0
        bridge._ordinary_mic_gesture_active = False
    with bridge._key_detection_mic_lock:
        bridge._reset_key_detection_mic_gesture_locked()
    bridge._button_combos.reset()
    bridge._button_gestures.reset()

    physicalizer_state = "stopped"
    if (keyboard_release_complete and doubao_attempt_settled
            and bridge._voice_shortcut.doubao_physicalizer is not None):
        try:
            bridge._voice_shortcut.doubao_physicalizer.stop()
        except Exception:
            keyboard_release_complete = False
            physicalizer_state = "failed"
            bridge._logger.exception(
                "cleanup: stopping Doubao voice physicalizer failed"
            )
            failures.append(
                "Doubao voice physicalizer did not stop; owner retained"
            )

    if keyboard_release_complete and doubao_attempt_settled:
        with bridge._voice_key_physicalizer_operation_lock:
            with bridge._voice_key_physicalizer_lifecycle_lock:
                physicalizer = bridge._voice_key_physicalizer
            if physicalizer is not None:
                try:
                    physicalizer.stop()
                except Exception:
                    physicalizer_state = "failed"
                    bridge._logger.exception(
                        "cleanup: stopping voice key physicalizer failed"
                    )
                    failures.append(
                        "voice key physicalizer did not stop; owner retained"
                    )
                else:
                    with bridge._voice_key_physicalizer_lifecycle_lock:
                        if bridge._voice_key_physicalizer is physicalizer:
                            bridge._voice_key_physicalizer = None
    else:
        physicalizer_state = "failed"
    with bridge._voice_key_physicalizer_lifecycle_lock:
        bridge._voice_key_physicalizer_ready = False
    bridge._set_runtime_input_state(
        voice_key_physicalizer_state=physicalizer_state
    )

    if failures:
        raise CleanupIncompleteError(
            "cleanup could not release all owned input resources: "
            + "; ".join(failures)
        )
