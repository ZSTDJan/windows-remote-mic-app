"""Resolve button actions and voice shortcuts, and arbitrate microphone detection."""

from __future__ import annotations

import threading
import time
from typing import List, Optional, Tuple

from . import voice_route
from . import (
    doubao_voice_keyboard,
    hotkey,
    key_detection_bridge,
    key_mapping,
    voice_program_manager,
    win32_input,
    win32_keys,
)
from .voice_shortcut_session import (
    _VOICE_HOTKEY_BACKEND_CHATTERFLY,
    _VOICE_HOTKEY_BACKEND_DOUBAO,
    _VOICE_HOTKEY_BACKEND_MARKED,
    _VOICE_HOTKEY_BACKEND_WETYPE,
)
from .bridge_devices import (
    _KEY_DETECTION_MIC_MAX_SECONDS,
    _KEY_DETECTION_MIC_RELEASE_GRACE_SECONDS,
)


_VOICE_KEY_PHYSICALIZER_DEGRADED_RETRY_WINDOW_SECONDS = 10.0


def initialize_detection(bridge) -> None:
    bridge._key_detection_mic_lock = threading.Lock()
    bridge._key_detection_mic_gesture_active = False
    bridge._key_detection_mic_gesture_started_at = 0.0
    bridge._key_detection_mic_release_deadline: Optional[float] = None
    bridge._key_detection_mic_audio_started = False
    bridge._key_detection_mic_sources_down: set[str] = set()


def primary_button_action(bridge, button_id: str) -> key_mapping.ButtonAction:
    return key_mapping.button_action_for(
        bridge._bindings,
        button_id,
        key_mapping.ButtonTrigger.SINGLE_CLICK,
    )


def configured_voice_buttons(bridge) -> List[str]:
    button_bindings = bridge._bindings.get("bindings", {})
    if not isinstance(button_bindings, dict):
        return []
    result = []
    for button_id in button_bindings:
        action = bridge._primary_button_action(button_id)
        if button_id == "mic" and key_mapping.is_supported_voice_action(action):
            result.append(button_id)
    return result


def voice_mode_for_primary_button(
    bridge,
    button_id: str,
    action: Optional[key_mapping.ButtonAction] = None,
) -> Optional[key_mapping.VoiceTriggerMode]:
    action = action or bridge._primary_button_action(button_id)
    if button_id != "mic" or not key_mapping.is_supported_voice_action(action):
        return None
    return key_mapping.VoiceTriggerMode.HOLD


def _voice_hotkey_text_for_mode(
    bridge, mode: key_mapping.VoiceTriggerMode
) -> str:
    mode_hotkeys = bridge._config.get("voice_hotkeys", {})
    if isinstance(mode_hotkeys, dict):
        candidate = str(mode_hotkeys.get(mode.value, "")).strip()
        if candidate:
            return candidate
    if bridge._config.get("voice_trigger_mode") == mode.value:
        candidate = str(bridge._config.get("voice_hotkey", "")).strip()
        if candidate:
            return candidate
    return key_mapping.voice_hotkey_for_trigger_mode(mode)


def configured_voice_hotkey_backend(bridge) -> str:
    settings = voice_program_manager.normalize_voice_program_settings(
        bridge._config.get("voice_program")
    )
    if settings["provider"] == voice_program_manager.VOICE_PROGRAM_WETYPE:
        return _VOICE_HOTKEY_BACKEND_WETYPE
    if settings["provider"] == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME:
        return _VOICE_HOTKEY_BACKEND_DOUBAO
    if settings["provider"] == voice_program_manager.VOICE_PROGRAM_CHATTERFLY:
        return _VOICE_HOTKEY_BACKEND_CHATTERFLY
    return _VOICE_HOTKEY_BACKEND_MARKED


def ensure_voice_key_physicalizer_for_hotkey(
    bridge,
    tokens: Tuple[str, ...],
    backend: str,
) -> bool:
    """Prepare the keyboard hook only for backends that send key events."""

    if backend not in {
        _VOICE_HOTKEY_BACKEND_MARKED,
        _VOICE_HOTKEY_BACKEND_DOUBAO,
    }:
        return True
    try:
        uses_right_alt = (
            win32_keys.VK_CODES["ralt"]
            in win32_keys.resolve_vk_codes(tokens)
        )
    except win32_keys.UnknownKeyTokenError:
        return False
    if not uses_right_alt:
        return True
    with bridge._voice_key_physicalizer_lifecycle_lock:
        ready = bridge._voice_key_physicalizer_ready
        physicalizer = bridge._voice_key_physicalizer
        accepts_new_down = bool(
            physicalizer is not None
            and getattr(physicalizer, "accepts_new_down", True)
        )
        if ready and not accepts_new_down:
            bridge._voice_key_physicalizer_ready = False
            ready = False
            if not bridge._voice_key_physicalizer_degraded_retry_deadline:
                bridge._voice_key_physicalizer_degraded_retry_deadline = (
                    time.monotonic()
                    + _VOICE_KEY_PHYSICALIZER_DEGRADED_RETRY_WINDOW_SECONDS
                )
            bridge._schedule_voice_key_physicalizer_recovery_locked()
    if not ready:
        bridge._start_voice_key_physicalizer()
    with bridge._voice_key_physicalizer_lifecycle_lock:
        physicalizer = bridge._voice_key_physicalizer
        return bool(
            bridge._voice_key_physicalizer_ready
            and physicalizer is not None
            and getattr(physicalizer, "accepts_new_down", True)
        )


def prepare_voice_mapping_locked(
    bridge,
    button_id: str,
    action: key_mapping.ButtonAction,
    *,
    app_voice_target=None,
) -> bool:
    if not bridge._direct_hid_interception_ready:
        bridge._logger.warning(
            "voice mapping ignored: RC003 HID interception is not ready"
        )
        return False
    if bridge._voice_mode_for_primary_button(button_id, action) is None:
        bridge._logger.warning(
            "voice mapping ignored: only the physical microphone button "
            "supports hold-to-talk; button=%s configured=%s",
            button_id,
            bridge._configured_voice_buttons(),
        )
        return False
    if voice_route.uses_local(bridge._config) or app_voice_target is not None:
        return True
    issue = voice_program_manager.voice_configuration_issue(bridge._config.get("voice_program"))
    if issue:
        bridge._logger.warning("voice mapping ignored: %s", issue)
        return False
    mode = key_mapping.VoiceTriggerMode.HOLD
    backend = bridge._configured_voice_hotkey_backend()
    if backend in {_VOICE_HOTKEY_BACKEND_WETYPE, _VOICE_HOTKEY_BACKEND_CHATTERFLY}:
        return True
    try:
        voice_hotkey = hotkey.HotkeySpec.parse(
            _voice_hotkey_text_for_mode(bridge, mode)
        )
        tokens = tuple(voice_hotkey.modifiers) + (voice_hotkey.key,)
        resolved_vk_codes = win32_keys.resolve_vk_codes(tokens)
    except (hotkey.HotkeyParseError, win32_keys.UnknownKeyTokenError) as exc:
        bridge._logger.warning(
            "voice mapping ignored: invalid %s shortcut: %s",
            mode.value,
            exc,
        )
        return False
    uses_doubao_keyboard = (
        backend == _VOICE_HOTKEY_BACKEND_DOUBAO
        and doubao_voice_keyboard.installed_service() is not None
    )
    # The virtual keyboard checks its own keys. The marked-input checks
    # apply to shortcuts sent through the local keyboard event path.
    if not uses_doubao_keyboard:
        if not win32_input.can_begin_tracked_hold(tokens):
            bridge._logger.warning(
                "voice mapping ignored: physical keyboard tracking is unavailable "
                "for shortcut=%s",
                voice_hotkey.serialize(),
            )
            return False
        if (
            win32_keys.VK_CODES["ralt"] in resolved_vk_codes
            and not bridge._voice_key_physicalizer_ready
            and not bridge._ensure_voice_key_physicalizer_for_hotkey(tokens, backend)
        ):
            bridge._logger.warning(
                "voice mapping ignored: required voice key physicalizer is unavailable"
            )
            return False
    requested = (mode, voice_hotkey.serialize())
    current = (bridge._voice_shortcut.controller.trigger_mode, bridge._voice_shortcut.hotkey.serialize())
    if requested != current:
        if not bridge._voice_settings_idle_locked():
            bridge._logger.info(
                "voice mapping change deferred: active session owns %s/%s",
                current[0].value,
                current[1],
            )
            return False
        bridge._apply_voice_settings_locked(mode, voice_hotkey)
    return True


def reset_key_detection_mic_gesture_locked(bridge) -> None:
    bridge._key_detection_mic_gesture_active = False
    bridge._key_detection_mic_gesture_started_at = 0.0
    bridge._key_detection_mic_release_deadline = None
    bridge._key_detection_mic_audio_started = False
    bridge._key_detection_mic_sources_down.clear()


def _expire_key_detection_mic_gesture_locked(bridge, now: float) -> None:
    if not bridge._key_detection_mic_gesture_active:
        return
    release_deadline = bridge._key_detection_mic_release_deadline
    hard_deadline = (
        bridge._key_detection_mic_gesture_started_at
        + _KEY_DETECTION_MIC_MAX_SECONDS
    )
    if (release_deadline is not None and now >= release_deadline) or (
        now >= hard_deadline
    ):
        bridge._reset_key_detection_mic_gesture_locked()


def handle_key_detection_mic_event(
    bridge,
    event_kind: str,
    source: str,
) -> Tuple[bool, bool]:
    """Capture or suppress one source from a detected physical mic press.

    A single RC003 mic gesture is reported by multiple independent paths.
    The key-detection request disappears as soon as the first path claims
    it, so a short in-process latch must keep later paths from entering the
    normal voice state machine. Returns ``(handled, newly_captured)``.
    """

    now = time.monotonic()
    starts_gesture = event_kind in {
        "physical_down",
        "atvv_press",
        "audio_started",
    }
    with bridge._voice_shortcut.lock:
        # A detection request may appear while a real voice press is still
        # active. Its late HID/F5/audio edges belong to that owned press and
        # must remain available to close the host shortcut. Leave the
        # request pending for the next independent press instead.
        if bridge._voice_mic_gesture_active:
            return False, False
        with bridge._key_detection_mic_lock:
            _expire_key_detection_mic_gesture_locked(bridge, now)
            newly_captured = False
            if not bridge._key_detection_mic_gesture_active:
                if not starts_gesture:
                    return False, False
                try:
                    newly_captured = key_detection_bridge.publish_next_button(
                        bridge._config_root,
                        "mic",
                    )
                except OSError as exc:
                    bridge._logger.warning("key detection IPC unavailable: %s", exc)
                    return False, False
                if not newly_captured:
                    return False, False
                bridge._key_detection_mic_gesture_active = True
                bridge._key_detection_mic_gesture_started_at = now

            if event_kind == "physical_down":
                bridge._key_detection_mic_sources_down.add(source)
                bridge._key_detection_mic_release_deadline = None
            elif event_kind == "physical_up":
                bridge._key_detection_mic_sources_down.discard(source)
                if (
                    not bridge._key_detection_mic_sources_down
                    and not bridge._key_detection_mic_audio_started
                ):
                    bridge._key_detection_mic_release_deadline = (
                        now + _KEY_DETECTION_MIC_RELEASE_GRACE_SECONDS
                    )
            elif event_kind == "audio_started":
                bridge._key_detection_mic_audio_started = True
                bridge._key_detection_mic_release_deadline = None
            elif event_kind == "audio_stopped":
                bridge._key_detection_mic_audio_started = False
                if not bridge._key_detection_mic_sources_down:
                    bridge._key_detection_mic_release_deadline = (
                        now + _KEY_DETECTION_MIC_RELEASE_GRACE_SECONDS
                    )
            elif not bridge._key_detection_mic_sources_down:
                # MicButtonPressed has no matching release opcode. Give the
                # physical/audio paths time to join, then let a future press
                # through even if neither companion event ever arrives.
                bridge._key_detection_mic_release_deadline = (
                    now + _KEY_DETECTION_MIC_RELEASE_GRACE_SECONDS
                )
            return True, newly_captured
