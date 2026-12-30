"""Dispatch button gestures and combos and release held keyboard and mouse actions."""

from __future__ import annotations

import threading
import time
from typing import List, Optional, Tuple

from . import (
    action_executor,
    app_voice_controls,
    button_combo,
    button_gesture,
    element_navigation_control_windows,
    key_detection_bridge,
    key_mapping,
    quarbor_input_windows,
    raw_input_windows,
    remote_selection,
    win32_input,
    win32_keys,
)
from .bridge_input_sources import _RAW_FALLBACK_KEY_TOKENS


_BUTTON_ACTION_KEY_TOKENS = {
    key_mapping.ActionKind.ESCAPE: ("escape",),
    key_mapping.ActionKind.RETURN: ("enter",),
    key_mapping.ActionKind.ARROW_UP: ("up",),
    key_mapping.ActionKind.ARROW_DOWN: ("down",),
    key_mapping.ActionKind.ARROW_LEFT: ("left",),
    key_mapping.ActionKind.ARROW_RIGHT: ("right",),
    key_mapping.ActionKind.DELETE_BACKWARD: ("backspace",),
    key_mapping.ActionKind.SHOW_DESKTOP: ("win", "m"),
    key_mapping.ActionKind.CONTEXT_MENU: ("apps",),
    key_mapping.ActionKind.APP_SWITCHER: ("ctrl", "alt", "tab"),
    key_mapping.ActionKind.SYSTEM_VOLUME_UP: ("volume_up",),
    key_mapping.ActionKind.SYSTEM_VOLUME_DOWN: ("volume_down",),
    key_mapping.ActionKind.SYSTEM_VOLUME_MUTE: ("volume_mute",),
    key_mapping.ActionKind.PLAY_PAUSE: ("media_play_pause",),
}

_BUTTON_ACTION_MOUSE_BUTTONS = {
    key_mapping.ActionKind.MOUSE_LEFT_CLICK: "left",
    key_mapping.ActionKind.MOUSE_RIGHT_CLICK: "right",
    key_mapping.ActionKind.MOUSE_MIDDLE_CLICK: "middle",
    key_mapping.ActionKind.MOUSE_X1_CLICK: "x1",
    key_mapping.ActionKind.MOUSE_X2_CLICK: "x2",
}

# Keep the first-repeat delay shared, but make ordinary D-pad movement quicker.
_DIRECTION_BUTTON_REPEAT_INTERVAL_SECONDS = 0.065

# Semantic tap mappings only. RC003 physical-edge correlation is separate.
_BUTTON_ACTION_NAVIGATION_VKS = {
    key_mapping.ActionKind.ARROW_UP: 0x26,
    key_mapping.ActionKind.ARROW_DOWN: 0x28,
    key_mapping.ActionKind.ARROW_LEFT: 0x25,
    key_mapping.ActionKind.ARROW_RIGHT: 0x27,
    key_mapping.ActionKind.RETURN: 0x0D,
    key_mapping.ActionKind.ESCAPE: 0x1B,
    key_mapping.ActionKind.CONTEXT_MENU: 0x5D,
    key_mapping.ActionKind.SYSTEM_VOLUME_UP: 0xAF,
    key_mapping.ActionKind.SYSTEM_VOLUME_DOWN: 0xAE,
}

# The remote has no dedicated parent/child actions. A user-mapped, unmodified
# PageUp/PageDown tap keeps those navigation steps available without claiming
# the computer keyboard or changing multi-key shortcut semantics.
_BUTTON_NAVIGATION_SINGLE_KEYS = {
    ("pageup",): 0x21,
    ("page_up",): 0x21,
    ("pagedown",): 0x22,
    ("page_down",): 0x22,
}


_ORDINARY_MIC_RELEASE_GUARD_SECONDS = 0.12
_ORDINARY_MIC_SOURCE_STALE_SECONDS = 2.0
_ORDINARY_MIC_MAX_SECONDS = 10.0
_KEY_DETECTION_SUPPRESSION_MAX_SECONDS = 2.0


_BUTTON_INPUT_RELEASE_RETRY_INITIAL_SECONDS = 0.1
_BUTTON_INPUT_RELEASE_RETRY_MAX_SECONDS = 2.0


_DIRECTION_BUTTON_IDS = frozenset({"up", "down", "left", "right"})

# Cover two typical Chromecast delivery cycles, including time already spent
# waiting for the down edge. No extra polling or separate grace timer.
_CHROMECAST_RELEASE_GRACE_SECONDS = 0.125


def _long_press_grace(bridge, button_id: str) -> float:
    down = bridge._chromecast_button_down
    if down is None or down.button != button_id or bridge._remote_profile != remote_selection.CHROMECAST_PROFILE:
        return 0.0
    elapsed = max(0.0, time.monotonic() - down.time)
    return max(0.0, _CHROMECAST_RELEASE_GRACE_SECONDS - elapsed)


def initialize_gestures(bridge) -> None:
    bridge._button_mapping_lock = threading.RLock()
    bridge._button_gestures = button_gesture.ButtonGestureDispatcher(
        is_action_configured=bridge._is_button_action_configured,
        is_repeatable=bridge._is_button_repeatable,
        on_trigger=bridge._on_button_trigger,
        repeat_interval_for=bridge._button_repeat_interval,
        long_press_grace_for=lambda button: _long_press_grace(bridge, button),
        on_idle=bridge._apply_pending_settings_if_idle,
        on_diagnostic=bridge._on_button_gesture_diagnostic,
        is_sustained=bridge._is_mouse_hold_button,
        on_hold_start=lambda button, token: bridge._on_button_trigger(
            button, button_gesture.ButtonTrigger.LONG_PRESS, hold_owner=token),
        on_hold_end=bridge._end_button_mouse_hold,
    )
    bridge._button_combos = button_combo.ButtonComboRecognizer()


def initialize_actions(bridge) -> None:
    bridge._button_action_lock = threading.RLock()
    bridge._button_key_release_pending: Optional[Tuple[str, ...]] = None
    bridge._button_mouse_release_pending: Optional[str] = None
    bridge._button_mouse_holds: Dict[str, set[object]] = {}
    bridge._button_hold_release_pending: set[str] = set()
    bridge._button_input_release_retry_timer: Optional[object] = None
    bridge._button_input_release_retry_token: Optional[object] = None
    bridge._button_input_release_retry_delay = (
        _BUTTON_INPUT_RELEASE_RETRY_INITIAL_SECONDS
    )
    bridge._button_input_release_retry_stopping = False
    bridge._button_input_release_timer_factory = threading.Timer


def initialize_microphone_button(bridge) -> None:
    bridge._ordinary_mic_lock = threading.Lock()
    bridge._ordinary_mic_sources_down: set[str] = set()
    bridge._ordinary_mic_late_sources_down: set[str] = set()
    bridge._ordinary_mic_late_source_deadlines: dict[str, float] = {}
    bridge._ordinary_mic_sources_seen: set[str] = set()
    bridge._ordinary_mic_gesture_started_at = 0.0
    bridge._ordinary_mic_release_guard_until = 0.0
    bridge._ordinary_mic_gesture_active = False


def initialize_suppression(bridge) -> None:
    bridge._input_rearm_blocked_buttons: set[str] = set()
    bridge._key_detection_suppressed_buttons: set[str] = set()
    bridge._key_detection_suppression_deadlines: dict[str, float] = {}


def on_raw_button_event(
    bridge,
    button_id: str,
    is_pressed: bool,
    source: str = "unknown",
    windows_button_id: Optional[str] = None,
    *,
    _listener: Optional[raw_input_windows.RawInputButtonListener] = None,
    _generation: Optional[int] = None,
) -> None:
    event_source = {
        "keyboard": "raw_keyboard",
        "hid": "raw_hid",
    }.get(source, "raw_unknown")
    with bridge._input_arbitration_lock:
        if not bridge._raw_input_callback_is_current(_listener, _generation):
            return
        _on_button_event_serialized(bridge,
            button_id,
            is_pressed,
            event_source=event_source,
            raw_windows_button_id=windows_button_id,
        )


def _handle_ordinary_mic_edge(
    bridge, event_source: str, is_pressed: bool
) -> None:
    """Collapse F5/HID duplicates before ordinary mic gesture dispatch."""

    dispatch = False
    cancel_stale_gesture = False
    now = time.monotonic()
    with bridge._ordinary_mic_lock:
        expired_late_sources = {
            source
            for source, deadline in bridge._ordinary_mic_late_source_deadlines.items()
            if now >= deadline
        }
        if expired_late_sources:
            bridge._ordinary_mic_late_sources_down.difference_update(
                expired_late_sources
            )
            for source in expired_late_sources:
                bridge._ordinary_mic_late_source_deadlines.pop(source, None)

        stale_active_gesture = bridge._ordinary_mic_gesture_active and (
            now - bridge._ordinary_mic_gesture_started_at
            >= _ORDINARY_MIC_MAX_SECONDS
            or (
                is_pressed
                and now - bridge._ordinary_mic_gesture_started_at
                >= _ORDINARY_MIC_SOURCE_STALE_SECONDS
            )
        )
        if stale_active_gesture:
            bridge._ordinary_mic_sources_down.clear()
            bridge._ordinary_mic_late_sources_down.clear()
            bridge._ordinary_mic_late_source_deadlines.clear()
            bridge._ordinary_mic_sources_seen.clear()
            bridge._ordinary_mic_gesture_started_at = 0.0
            bridge._ordinary_mic_release_guard_until = 0.0
            bridge._ordinary_mic_gesture_active = False
            cancel_stale_gesture = True

        if is_pressed:
            if (
                event_source in bridge._ordinary_mic_sources_down
                or event_source in bridge._ordinary_mic_late_sources_down
            ):
                return
            if bridge._ordinary_mic_sources_down:
                bridge._ordinary_mic_sources_down.add(event_source)
                bridge._ordinary_mic_sources_seen.add(event_source)
                return
            now = time.monotonic()
            if (
                now < bridge._ordinary_mic_release_guard_until
                and event_source not in bridge._ordinary_mic_sources_seen
            ):
                bridge._ordinary_mic_late_sources_down.add(event_source)
                bridge._ordinary_mic_late_source_deadlines[event_source] = (
                    now + _ORDINARY_MIC_SOURCE_STALE_SECONDS
                )
                bridge._ordinary_mic_sources_seen.add(event_source)
                bridge._logger.info(
                    "ordinary mic late duplicate ignored: source=%s",
                    event_source,
                )
                return
            bridge._ordinary_mic_sources_down.add(event_source)
            bridge._ordinary_mic_sources_seen = {event_source}
            bridge._ordinary_mic_gesture_started_at = now
            bridge._ordinary_mic_release_guard_until = 0.0
            dispatch = True
        else:
            if event_source in bridge._ordinary_mic_late_sources_down:
                bridge._ordinary_mic_late_sources_down.discard(event_source)
                bridge._ordinary_mic_late_source_deadlines.pop(event_source, None)
                return
            if event_source not in bridge._ordinary_mic_sources_down:
                return
            bridge._ordinary_mic_sources_down.discard(event_source)
            dispatch = not bridge._ordinary_mic_sources_down
            if dispatch:
                bridge._ordinary_mic_release_guard_until = (
                    now + _ORDINARY_MIC_RELEASE_GUARD_SECONDS
                )
                bridge._ordinary_mic_gesture_started_at = 0.0
        bridge._ordinary_mic_gesture_active = bool(
            bridge._ordinary_mic_sources_down
        )
    if cancel_stale_gesture:
        bridge._button_gestures.reset()
    if not dispatch:
        return
    with bridge._button_mapping_lock:
        if is_pressed:
            bridge._button_gestures.press("mic")
        else:
            bridge._button_gestures.release("mic")


def on_button_event(
    bridge,
    button_id: str,
    is_pressed: bool,
    *,
    event_source: str = "hid",
    raw_windows_button_id: Optional[str] = None,
    hid_usage: Optional[int] = None,
    physical_hold_seconds: Optional[float] = None,
) -> None:
    with bridge._input_arbitration_lock:
        _on_button_event_serialized(bridge,
            button_id,
            is_pressed,
            event_source=event_source,
            raw_windows_button_id=raw_windows_button_id,
            hid_usage=hid_usage,
            physical_hold_seconds=physical_hold_seconds,
        )


def _on_button_event_serialized(
    bridge,
    button_id: str,
    is_pressed: bool,
    *,
    event_source: str,
    raw_windows_button_id: Optional[str] = None,
    hid_usage: Optional[int] = None,
    physical_hold_seconds: Optional[float] = None,
) -> None:
    if not bridge._accept_input_events:
        return
    gesture_id = (
        bridge._diagnostic_trace.current_gesture(button_id)
        if event_source.startswith("raw_")
        else None
    )
    if not gesture_id:
        gesture_id = bridge._diagnostic_trace.begin_gesture(
            button_id,
            event_source,
            bool(is_pressed),
            usage=int(hid_usage) if hid_usage is not None else -1,
        )
    bridge._diagnostic_trace.set_current_gesture(gesture_id)
    bridge._diagnostic_trace.emit(
        "logical_button_event",
        gesture_id=gesture_id,
        button_id=str(button_id),
        source=str(event_source),
        edge="down" if is_pressed else "up",
        usage=int(hid_usage) if hid_usage is not None else -1,
    )
    now = time.monotonic()
    with bridge._input_arbitration_lock:
        if button_id in bridge._input_rearm_blocked_buttons:
            if not is_pressed:
                bridge._input_rearm_blocked_buttons.discard(button_id)
            return
    if event_source == "hid_tap":
        with bridge._input_arbitration_lock:
            if not bridge._direct_hid_interception_ready:
                return
    raw_mapping_bypassed = event_source.startswith("raw_")
    if raw_mapping_bypassed and bridge._runtime_hid_tap_state != "system_keys":
        with bridge._input_arbitration_lock:
            if (
                bridge._direct_hid_interception_armed
                or bridge._direct_hid_interception_ready
            ):
                return

            # Raw Input can observe Windows' original key event, but it
            # cannot suppress that event. Until the HID tap owns the
            # report, every custom mapping must therefore fail closed.
            if button_id in bridge._raw_fallback_buttons_down:
                if not is_pressed:
                    bridge._cancel_raw_fallback_hold_guard_locked(button_id)
                    bridge._raw_fallback_buttons_down.discard(button_id)

            else:
                effective_windows_button = raw_windows_button_id
                if (
                    effective_windows_button is None
                    and not bridge._raw_fallback_tracking_active
                ):
                    effective_windows_button = button_id
                preserve_windows_original = (
                    effective_windows_button in _RAW_FALLBACK_KEY_TOKENS
                )
                if preserve_windows_original:
                    if is_pressed:
                        bridge._raw_fallback_buttons_down.add(button_id)
                        if not bridge._arm_raw_fallback_hold_guard_locked(button_id):
                            bridge._raw_fallback_buttons_down.discard(button_id)
                            physical_buttons = (
                                bridge._take_raw_fallback_physical_buttons_locked(
                                    {button_id}
                                )
                            )
                            bridge._block_input_until_release(
                                {button_id} | physical_buttons
                            )
                            bridge._release_raw_fallback_keyups(
                                physical_buttons,
                                reason="raw_fallback_timer_unavailable",
                            )
                        bridge._logger.warning(
                            "RC003 mapping bypassed for non-intercepted input; "
                            "Windows original retained: button=%s source=%s",
                            button_id,
                            event_source,
                        )
                elif is_pressed:
                    bridge._logger.warning(
                        "RC003 mapping bypassed for non-intercepted input; "
                        "no Windows original available: button=%s source=%s",
                        button_id,
                        event_source,
                    )
    bridge._observe_complete_button(button_id, is_pressed, event_source)
    if is_pressed:
        bridge._record_runtime_button(event_source)
    if button_id == "mic":
        if (bridge._remote_profile == remote_selection.RC003_PROFILE
                and bridge._device_mic_event("press" if is_pressed else "release")):
            return
        detection_handled, detection_captured = (
            bridge._handle_key_detection_mic_event(
                "physical_down" if is_pressed else "physical_up",
                event_source,
            )
        )
        if detection_handled:
            if detection_captured:
                bridge._logger.info(
                    "key detection captured button=mic source=%s; "
                    "voice action suppressed",
                    event_source,
                )
            return
    if button_id in bridge._key_detection_suppressed_buttons:
        if not is_pressed:
            bridge._key_detection_suppressed_buttons.discard(button_id)
            bridge._key_detection_suppression_deadlines.pop(button_id, None)
            return
        deadline = bridge._key_detection_suppression_deadlines.get(button_id)
        if deadline is None or now < deadline:
            return
        bridge._key_detection_suppressed_buttons.discard(button_id)
        bridge._key_detection_suppression_deadlines.pop(button_id, None)
    detection_captured = False
    if is_pressed and button_id != "mic":
        try:
            detection_captured = key_detection_bridge.publish_next_button(
                bridge._config_root,
                button_id,
            )
        except OSError as exc:
            bridge._logger.warning("key detection IPC unavailable: %s", exc)
    if detection_captured:
        bridge._key_detection_suppressed_buttons.add(button_id)
        bridge._key_detection_suppression_deadlines[button_id] = (
            now + _KEY_DETECTION_SUPPRESSION_MAX_SECONDS
        )
        bridge._logger.info(
            "key detection captured button=%s; mapped action suppressed",
            button_id,
        )
        return
    if raw_mapping_bypassed:
        return
    if button_id == "mic" and bridge._ordinary_mic_gesture_active:
        _handle_ordinary_mic_edge(bridge, event_source, is_pressed)
        bridge._apply_pending_settings_if_idle()
        return
    bridge._reload_settings_if_changed()

    with bridge._button_mapping_lock:
        removed_voice_binding = button_id in bridge._removed_voice_bindings
        ordinary_mic_handled = False
        if removed_voice_binding:
            if not is_pressed:
                bridge._button_gestures.release(button_id)
            else:
                bridge._logger.warning(
                    "button action suppressed until removed voice mapping is reselected: %s",
                    button_id,
                )
            primary_action = None
            voice_mode = None
        else:
            primary_action = bridge._primary_button_action(button_id)
            voice_mode = bridge._voice_mode_for_primary_button(
                button_id,
                primary_action,
            )
            if (getattr(bridge, "_remote_profile", "") == remote_selection.CHROMECAST_PROFILE
                    and key_mapping.is_voice_action(primary_action)):
                return  # Voice belongs to the next stage, including remapped ordinary buttons.
            if button_id == "mic" and voice_mode is None:
                _handle_ordinary_mic_edge(bridge, event_source, is_pressed)
                ordinary_mic_handled = True
    if removed_voice_binding:
        bridge._apply_pending_settings_if_idle()
        return
    if ordinary_mic_handled:
        bridge._apply_pending_settings_if_idle()
        return

    if button_id == "mic":
        if not is_pressed:
            with bridge._voice_shortcut.lock:
                source_was_down = (
                    bridge._voice_mic_gesture_active
                    and event_source in bridge._voice_mic_gesture_sources_down
                )
                if not source_was_down:
                    bridge._logger.info(
                        "voice physical release ignored without matching down: "
                        "source=%s",
                        event_source,
                    )
                    bridge._apply_pending_voice_settings_if_idle_locked()
                    return

                matched_hid_released = event_source in {"hid", "hid_tap"}
                if matched_hid_released:
                    bridge._voice_mic_gesture_hid_released = True
                bridge._voice_mic_gesture_sources_down.discard(event_source)
                if (
                    bridge._voice_shortcut.controller.trigger_mode
                    == key_mapping.VoiceTriggerMode.HOLD
                    and (
                        matched_hid_released
                        or not bridge._voice_mic_gesture_sources_down
                    )
                ):
                    if (
                        event_source == "hid_tap"
                        and bridge._voice_mic_gesture_sources_down
                    ):
                        bridge._logger.info(
                            "voice hold release accepted from direct HID while "
                            "late duplicate sources remain: %s",
                            sorted(bridge._voice_mic_gesture_sources_down),
                        )
                    bridge._release_hold_voice_on_physical_release_locked(
                        "physical mic release",
                        normal_release=True,
                    )
                if (
                    bridge._voice_mic_gesture_active
                    and not bridge._voice_mic_gesture_sources_down
                    and (
                        bridge._voice_mic_gesture_audio_stopped
                        or (
                            not bridge._voice_mic_gesture_audio_started
                        )
                    )
                ):
                    bridge._finish_voice_mic_gesture()
                bridge._apply_pending_voice_settings_if_idle_locked()
            return
        with bridge._voice_shortcut.lock:
            bridge._rollover_completed_voice_mic_gesture_locked(event_source)
            app_voice_target = app_voice_controls.foreground_target(bridge._config, "hold")
            if not bridge._prepare_voice_mapping_locked(
                button_id,
                primary_action,
                app_voice_target=app_voice_target,
            ):
                return
            if not bridge._begin_voice_mic_gesture(
                event_source,
                physical_down=True,
            ):
                bridge._logger.info(
                    "voice physical trigger ignored: same mic gesture source=%s",
                    event_source,
                )
                return
            if bridge._voice_shortcut.controller.active:
                bridge._logger.info(
                    "voice physical trigger ignored: hold session already active"
                )
                return
            # The physical key is the earliest reliable signal. Send the
            # host shortcut before the device's audio-start event so
            # voice input is already armed when PCM arrives. The matching
            # ATVV event is consumed by this pending latch.
            bridge._voice_raw_input_trigger_pending = True
            bridge._logger.info(
                "voice physical mic trigger received before audio start"
            )
            bridge._start_host_for_voice_gesture_locked(
                send_device_open=False,
                app_voice_target=app_voice_target,
            )
            if not bridge._voice_shortcut.controller.active and not bridge._doubao_session.busy:
                bridge._voice_raw_input_trigger_pending = False
        return

    with bridge._button_mapping_lock:
        modifier = key_mapping.button_combo_modifier(bridge._bindings)
        configured_combo_buttons = frozenset(
            candidate
            for candidate in key_mapping.COMBO_ACTION_BUTTON_IDS
            if key_mapping.button_combo_action_for(
                bridge._bindings, candidate
            ).kind
            != key_mapping.ActionKind.DISABLED
        )
        commands = (
            bridge._button_combos.press(
                button_id,
                modifier=modifier,
                configured_buttons=configured_combo_buttons,
            )
            if is_pressed
            else bridge._button_combos.release(button_id)
        )
        receiver = bridge._hid_report_tap
        if (not is_pressed and event_source == "hid_tap" and hid_usage is not None
                and isinstance(receiver, quarbor_input_windows.QuarborReceiver)):
            physical_hold_seconds = receiver.released_durations.get(hid_usage)
        if (physical_hold_seconds is not None
                and commands == [button_combo.ComboCommand.forward_release(button_id)]):
            bridge._button_gestures.release(button_id, physical_hold_seconds=physical_hold_seconds)
        else:
            _dispatch_button_combo_commands(bridge, commands)
    bridge._apply_pending_settings_if_idle()


def block_input_until_release(bridge, buttons: set[str]) -> None:
    if not buttons:
        return
    bridge._input_rearm_blocked_buttons.update(buttons)


def _dispatch_button_combo_commands(
    bridge, commands: List[button_combo.ComboCommand]
) -> None:
    for command in commands:
        if command.kind == button_combo.ComboCommandKind.FORWARD_PRESS:
            bridge._button_gestures.press(command.button_id)
        elif command.kind == button_combo.ComboCommandKind.FORWARD_RELEASE:
            bridge._button_gestures.release(command.button_id)
        elif command.kind == button_combo.ComboCommandKind.TRIGGER:
            _on_button_combo_trigger(bridge, command.button_id)


def _on_button_combo_trigger(bridge, button_id: str) -> None:
    action = key_mapping.button_combo_action_for(bridge._bindings, button_id)
    if action.kind == key_mapping.ActionKind.DISABLED:
        return
    bridge._logger.info(
        "button combination triggered: modifier=%s button=%s action=%s",
        key_mapping.button_combo_modifier(bridge._bindings),
        button_id,
        action.kind.value,
    )
    bridge._apply_button_action(action)


def is_mouse_hold_button(bridge, button_id: str) -> bool:
    return key_mapping.button_action_for(
        bridge._bindings, button_id, key_mapping.ButtonTrigger.LONG_PRESS
    ).kind in key_mapping.MOUSE_HOLD_BUTTONS


def _begin_button_mouse_hold(bridge, owner: object, action: key_mapping.ButtonAction) -> None:
    button = key_mapping.MOUSE_HOLD_BUTTONS[action.kind]
    with bridge._button_action_lock:
        if not bridge._accept_input_events or not bridge._release_pending_button_inputs():
            return
        owners = bridge._button_mouse_holds.get(button)
        if owners:
            owners.add(owner)
            return
        try:
            win32_input.send_mouse_button_down(button)
        except win32_input.InputCleanupIncompleteError:
            bridge._button_hold_release_pending.add(button)
            bridge._schedule_button_input_release_retry_locked()
            bridge._logger.exception("mouse hold down has pending cleanup: %s", button)
        except (win32_input.MouseButtonInUseError, win32_input.Win32InputUnavailableError, OSError):
            bridge._logger.info("mouse hold down skipped: %s", button, exc_info=True)
        else:
            bridge._button_mouse_holds[button] = {owner}


def end_button_mouse_hold(bridge, owner: object) -> None:
    with bridge._button_action_lock:
        for button, owners in list(bridge._button_mouse_holds.items()):
            owners.discard(owner)
            if not owners:
                del bridge._button_mouse_holds[button]
                bridge._button_hold_release_pending.add(button)
        bridge._release_pending_button_inputs()


def _release_pending_mouse_holds_locked(bridge) -> bool:
    for button in tuple(bridge._button_hold_release_pending):
        try:
            win32_input.send_mouse_button_up(button)
        except (win32_input.InputCleanupIncompleteError, win32_input.Win32InputUnavailableError):
            bridge._logger.warning("mouse hold release remains pending: %s", button)
            continue
        except OSError:
            # Ordinary OSError means the sender confirmed fallback release.
            bridge._logger.info("mouse hold release completed through fallback: %s", button)
        bridge._button_hold_release_pending.remove(button)
    if bridge._button_hold_release_pending:
        bridge._schedule_button_input_release_retry_locked()
        return False
    _finish_button_input_release_if_complete_locked(bridge)
    return True


def _is_button_combo_participant(bridge, button_id: str) -> bool:
    modifier = key_mapping.button_combo_modifier(bridge._bindings)
    if modifier is None:
        return False
    return button_id == modifier or (
        key_mapping.button_combo_action_for(bridge._bindings, button_id).kind
        != key_mapping.ActionKind.DISABLED
    )


def is_button_action_configured(
    bridge, button_id: str, trigger: button_gesture.ButtonTrigger
) -> bool:
    if button_id in bridge._removed_voice_bindings:
        return False
    action = key_mapping.button_action_for(bridge._bindings, button_id, trigger)
    if action.kind == key_mapping.ActionKind.DISABLED:
        return False
    if key_mapping.is_voice_action(action):
        return (
            trigger.value == key_mapping.ButtonTrigger.SINGLE_CLICK.value
            and bridge._voice_mode_for_primary_button(button_id, action) is not None
        )
    if action.kind == key_mapping.ActionKind.KEY_COMBO:
        try:
            win32_keys.resolve_vk_codes(action.keys)
        except win32_keys.UnknownKeyTokenError:
            return False
    if action_executor.is_application_action(action):
        # The action is intentional even if the app is currently not
        # installed.  Do not scan Start Menu/WindowsApps from the Raw
        # Input callback; dispatch will report the missing executable and
        # the configured mapping still correctly owns this physical key.
        return True
    return True


def is_button_repeatable(bridge, button_id: str) -> bool:
    action = key_mapping.button_action_for(
        bridge._bindings,
        button_id,
        key_mapping.ButtonTrigger.SINGLE_CLICK,
    )
    if button_id not in {
        "up",
        "down",
        "left",
        "right",
        "back",
        "volume_up",
        "volume_down",
    }:
        return False
    return key_mapping.action_allows_repeat(action)


def button_repeat_interval(bridge, button_id: str, repeat_count: int) -> float:
    action = key_mapping.button_action_for(
        bridge._bindings,
        button_id,
        key_mapping.ButtonTrigger.SINGLE_CLICK,
    )
    if button_id in {"up", "down", "left", "right"} and action.kind in {
        key_mapping.ActionKind.ARROW_UP,
        key_mapping.ActionKind.ARROW_DOWN,
        key_mapping.ActionKind.ARROW_LEFT,
        key_mapping.ActionKind.ARROW_RIGHT,
    }:
        return _DIRECTION_BUTTON_REPEAT_INTERVAL_SECONDS
    if button_id == "back":
        return button_gesture.ButtonGestureDispatcher.BACK_REPEAT_INTERVAL_SECONDS
    return button_gesture.ButtonGestureDispatcher.REPEAT_INTERVAL_SECONDS


def on_button_trigger(
    bridge, button_id: str, trigger: button_gesture.ButtonTrigger,
    *, hold_owner: Optional[object] = None,
) -> None:
    # ButtonGestureDispatcher keeps a callback reservation until this
    # function returns, so settings reload cannot replace the mapping we
    # are reading. Avoid taking _button_mapping_lock here: immediate input
    # enters the dispatcher while already holding it, whereas timer
    # callbacks are serialized by the dispatcher's callback gate.
    if button_id in bridge._removed_voice_bindings:
        bridge._logger.warning(
            "delayed button gesture suppressed until removed voice mapping "
            "is reselected: %s",
            button_id,
        )
        return
    action = key_mapping.button_action_for(
        bridge._bindings,
        button_id,
        key_mapping.ButtonTrigger(trigger.value),
    )
    bridge._diagnostic_trace.emit(
        "mapping_trigger",
        gesture_id=bridge._diagnostic_trace.current_gesture(button_id) or "",
        attempt_id=bridge._diagnostic_trace.current_context()["attempt_id"],
        button_id=str(button_id),
        trigger=str(trigger.value),
        action=str(action.kind.value),
    )
    try:
        if action.kind == key_mapping.ActionKind.KEY_COMBO:
            win32_keys.resolve_vk_codes(action.keys)
    except (
        KeyError,
        TypeError,
        ValueError,
        win32_keys.UnknownKeyTokenError,
    ):
        # A hand-edited or partially corrupted bindings file must disable
        # only the affected button, never escape the Raw Input callback
        # and tear down ordinary-button processing for the whole device.
        bridge._logger.warning(
            "invalid button binding ignored: button=%s trigger=%s",
            button_id,
            trigger.value,
        )
        return
    if key_mapping.is_voice_action(action):
        bridge._logger.warning(
            "secondary voice action ignored: button=%s trigger=%s",
            button_id,
            trigger.value,
        )
        return
    if action.kind in key_mapping.MOUSE_HOLD_BUTTONS:
        if hold_owner is not None:
            _begin_button_mouse_hold(bridge, hold_owner, action)
    else:
        bridge._apply_button_action(action)


def apply_button_action(bridge, action: key_mapping.ButtonAction) -> None:
    with bridge._button_action_lock:
        bridge._apply_button_action_locked(action)


def apply_button_action_locked(bridge, open_configured_application, action: key_mapping.ButtonAction) -> None:
    if (
        bridge._button_key_release_pending is not None
        or bridge._button_mouse_release_pending is not None
        or bridge._button_hold_release_pending
    ) and not bridge._release_pending_button_inputs():
        bridge._logger.info(
            "button action suppressed: an earlier input release is still pending"
        )
        return

    action_name = str(action.kind.value)
    action_success = False
    action_error = ""
    action_error_type = ""
    bridge._diagnostic_trace.set_current_action(action_name)
    try:
        if action.kind == key_mapping.ActionKind.DISABLED:
            return
        navigation_vk = _BUTTON_ACTION_NAVIGATION_VKS.get(action.kind)
        if action.kind == key_mapping.ActionKind.KEY_COMBO:
            navigation_vk = _BUTTON_NAVIGATION_SINGLE_KEYS.get(tuple(action.keys))
        if navigation_vk is not None and element_navigation_control_windows.route_mapped_navigation_key(navigation_vk):
            # Accepted commands must not also be injected through SendInput.
            pass
        elif action.kind == key_mapping.ActionKind.KEY_COMBO:
            win32_input.send_key_combo_tap(action.keys)
        elif action.kind in key_mapping.TEXT_INPUT_MODES:
            if not bridge._accept_input_events:
                return
            if action.kind == key_mapping.ActionKind.TYPE_TEXT:
                win32_input.type_text(action.text)
            else:
                win32_input.paste_text(action.text)
        elif action.kind == key_mapping.ActionKind.ESCAPE:
            win32_input.send_escape()
        elif action.kind == key_mapping.ActionKind.RETURN:
            win32_input.send_return()
        elif action.kind == key_mapping.ActionKind.ARROW_UP:
            win32_input.send_arrow_up()
        elif action.kind == key_mapping.ActionKind.ARROW_DOWN:
            win32_input.send_arrow_down()
        elif action.kind == key_mapping.ActionKind.ARROW_LEFT:
            win32_input.send_arrow_left()
        elif action.kind == key_mapping.ActionKind.ARROW_RIGHT:
            win32_input.send_arrow_right()
        elif action.kind == key_mapping.ActionKind.DELETE_BACKWARD:
            win32_input.send_delete_backward()
        elif action.kind == key_mapping.ActionKind.SHOW_DESKTOP:
            win32_input.send_show_desktop()
        elif action.kind == key_mapping.ActionKind.CONTEXT_MENU:
            win32_input.send_context_menu()
        elif action.kind == key_mapping.ActionKind.APP_SWITCHER:
            win32_input.send_app_switcher()
        elif action.kind == key_mapping.ActionKind.SYSTEM_VOLUME_UP:
            win32_input.send_volume_up()
        elif action.kind == key_mapping.ActionKind.SYSTEM_VOLUME_DOWN:
            win32_input.send_volume_down()
        elif action.kind == key_mapping.ActionKind.SYSTEM_VOLUME_MUTE:
            win32_input.send_volume_mute()
        elif action.kind == key_mapping.ActionKind.PLAY_PAUSE:
            win32_input.send_play_pause()
        elif action.kind in _BUTTON_ACTION_MOUSE_BUTTONS:
            if _BUTTON_ACTION_MOUSE_BUTTONS[action.kind] in bridge._button_mouse_holds:
                return
            win32_input.send_mouse_button_click(
                _BUTTON_ACTION_MOUSE_BUTTONS[action.kind]
            )
        elif action.kind == key_mapping.ActionKind.ELEMENT_NAVIGATION_TOGGLE:
            try:
                result = (
                    element_navigation_control_windows.toggle_element_navigation()
                )
            except Exception as exc:
                action_error = "element_navigation_failed"
                action_error_type = type(exc).__name__
                bridge._logger.exception("element navigation toggle failed unexpectedly")
                return
            if (
                result.kind
                == element_navigation_control_windows.ToggleResultKind.FAILED
            ):
                action_error = "element_navigation_failed"
                bridge._logger.warning(
                    "element navigation toggle failed: %s",
                    result.error or "unknown_error",
                )
            bridge._diagnostic_trace.emit(
                "element_navigation_toggle",
                **bridge._diagnostic_trace.current_context(),
                result=str(result.kind.value),
                target_hwnd=int(result.target_hwnd),
            )
        elif action.kind == key_mapping.ActionKind.OPEN_PROGRAM:
            if not bridge._accept_input_events:
                return
            if not action_executor.request_program_launch(action, logger=bridge._logger):
                action_error = "program_launch_busy"
        elif action.kind == key_mapping.ActionKind.QUICKER_URI:
            action_executor.open_quicker_uri(action)
        elif action_executor.is_application_action(action):
            if not open_configured_application(action):
                action_error = "application_unavailable"
                bridge._logger.warning(
                    "application action unavailable: action=%s", action.kind.value
                )
        # Voice actions are edge-driven in _on_button_event and never
        # enter this tap-only ordinary action executor.
        action_success = not action_error
    except win32_input.MouseButtonInUseError:
        action_error = "mouse_button_in_use"
        bridge._logger.info(
            "mouse button action skipped: the physical button is already held"
        )
    except win32_input.Win32InputUnavailableError:
        action_error = "send_input_unavailable"
        bridge._logger.info("button action skipped: SendInput unavailable here")
    except win32_input.InputCleanupIncompleteError:
        action_error = "input_cleanup_incomplete"
        tokens = bridge._button_action_key_tokens(action)
        if tokens is not None:
            bridge._button_key_release_pending = tokens
        mouse_button = _BUTTON_ACTION_MOUSE_BUTTONS.get(action.kind)
        if mouse_button is not None:
            bridge._button_mouse_release_pending = mouse_button
        bridge._schedule_button_input_release_retry_locked()
        bridge._logger.exception(
            "button action failed and safety input-up remains pending"
        )
    except OSError as exc:
        action_error = "delivery_failed"
        action_error_type = type(exc).__name__
        bridge._logger.exception(
            "button action failed to fully deliver: error_type=%s", action_error_type
        )
    finally:
        bridge._diagnostic_trace.emit(
            "action_result",
            **bridge._diagnostic_trace.current_context(),
            success=action_success,
            error=action_error,
            error_type=action_error_type,
        )
        bridge._diagnostic_trace.set_current_action(None)


def button_action_key_tokens(
    action: key_mapping.ButtonAction,
) -> Optional[Tuple[str, ...]]:
    if action.kind == key_mapping.ActionKind.KEY_COMBO:
        return tuple(action.keys)
    if action.kind == key_mapping.ActionKind.TEXT:
        return ("ctrl", "v")
    return _BUTTON_ACTION_KEY_TOKENS.get(action.kind)


def cancel_button_input_release_retry_locked(
    bridge,
    *,
    reset_delay: bool = True,
) -> None:
    timer = bridge._button_input_release_retry_timer
    bridge._button_input_release_retry_timer = None
    bridge._button_input_release_retry_token = None
    if reset_delay:
        bridge._button_input_release_retry_delay = (
            _BUTTON_INPUT_RELEASE_RETRY_INITIAL_SECONDS
        )
    if timer is None:
        return
    cancel = getattr(timer, "cancel", None)
    if callable(cancel):
        try:
            cancel()
        except BaseException:
            pass


def schedule_button_input_release_retry_locked(bridge) -> None:
    if (
        bridge._button_input_release_retry_stopping
        or not bridge._accept_input_events
        or bridge._button_input_release_retry_timer is not None
        or (
            bridge._button_key_release_pending is None
            and bridge._button_mouse_release_pending is None
            and not bridge._button_hold_release_pending
        )
    ):
        return
    token = object()
    try:
        timer = bridge._button_input_release_timer_factory(
            bridge._button_input_release_retry_delay,
            lambda token=token: _retry_pending_button_inputs(bridge, token),
        )
        if isinstance(timer, threading.Thread):
            timer.daemon = True
        bridge._button_input_release_retry_token = token
        bridge._button_input_release_retry_timer = timer
        timer.start()
    except BaseException as exc:
        if bridge._button_input_release_retry_token is token:
            bridge._button_input_release_retry_token = None
            bridge._button_input_release_retry_timer = None
        bridge._logger.error(
            "button input safety-release timer failed: error_type=%s",
            type(exc).__name__,
        )


def _retry_pending_button_inputs(bridge, token: object) -> None:
    with bridge._button_action_lock:
        if bridge._button_input_release_retry_token is not token:
            return
        bridge._button_input_release_retry_token = None
        bridge._button_input_release_retry_timer = None
        if (
            bridge._button_input_release_retry_stopping
            or not bridge._accept_input_events
        ):
            return
        bridge._button_input_release_retry_delay = min(
            _BUTTON_INPUT_RELEASE_RETRY_MAX_SECONDS,
            max(
                _BUTTON_INPUT_RELEASE_RETRY_INITIAL_SECONDS,
                bridge._button_input_release_retry_delay * 2.0,
            ),
        )
        bridge._release_pending_button_inputs()


def _finish_button_input_release_if_complete_locked(bridge) -> None:
    if (
        bridge._button_key_release_pending is None
        and bridge._button_mouse_release_pending is None
        and not bridge._button_hold_release_pending
    ):
        bridge._cancel_button_input_release_retry_locked()


def release_pending_button_keys(bridge) -> bool:
    with bridge._button_action_lock:
        tokens = bridge._button_key_release_pending
        if tokens is None:
            _finish_button_input_release_if_complete_locked(bridge)
            return True
        try:
            win32_input.send_key_combo_up(tokens)
        except win32_input.InputCleanupIncompleteError:
            bridge._logger.exception("button key safety release remains incomplete")
            bridge._schedule_button_input_release_retry_locked()
            return False
        except win32_input.Win32InputUnavailableError:
            bridge._logger.info("button key safety release unavailable")
            bridge._schedule_button_input_release_retry_locked()
            return False
        except OSError:
            # send_key_combo_up raises ordinary OSError only after its own
            # per-key fallback confirmed every requested key-up.
            bridge._logger.exception(
                "button key safety release needed fallback but completed"
            )
        else:
            bridge._logger.info("button key safety release completed")
        bridge._button_key_release_pending = None
        _finish_button_input_release_if_complete_locked(bridge)
        return True


def release_pending_button_mouse(bridge) -> bool:
    with bridge._button_action_lock:
        button = bridge._button_mouse_release_pending
        if button is None:
            _finish_button_input_release_if_complete_locked(bridge)
            return True
        try:
            win32_input.send_mouse_button_up(button)
        except win32_input.InputCleanupIncompleteError:
            bridge._logger.exception("button mouse safety release remains incomplete")
            bridge._schedule_button_input_release_retry_locked()
            return False
        except win32_input.Win32InputUnavailableError:
            bridge._logger.info("button mouse safety release unavailable")
            bridge._schedule_button_input_release_retry_locked()
            return False
        except OSError:
            bridge._logger.exception(
                "button mouse safety release needed fallback but completed"
            )
        else:
            bridge._logger.info("button mouse safety release completed")
        bridge._button_mouse_release_pending = None
        _finish_button_input_release_if_complete_locked(bridge)
        return True


def release_pending_button_inputs(bridge) -> bool:
    with bridge._button_action_lock:
        key_complete = bridge._release_pending_button_keys()
        mouse_complete = bridge._release_pending_button_mouse()
        hold_complete = _release_pending_mouse_holds_locked(bridge)
        return key_complete and mouse_complete and hold_complete
