"""Start and recover input listeners and the voice key physicalizer."""

from __future__ import annotations

import threading
import time
from typing import Optional

from . import voice_route
from . import (
    doubao_voice_keyboard,
    hid_identity,
    quarbor_input_windows,
    raw_input_windows,
    remote_selection,
    voice_key_physicalizer_windows,
    xiaomi_input_recovery_windows,
)
from .voice_shortcut_session import _VOICE_HOTKEY_BACKEND_DOUBAO
from .bridge_mapping import _VOICE_KEY_PHYSICALIZER_DEGRADED_RETRY_WINDOW_SECONDS


_VOICE_KEY_PHYSICALIZER_RETRY_SECONDS = 1.0


_RAW_INPUT_RETRY_INITIAL_SECONDS = 1.0
_RAW_INPUT_RETRY_MAX_SECONDS = 30.0


def initialize(bridge) -> None:
    bridge._hid_listener: Optional[raw_input_windows.RawInputButtonListener] = None
    bridge._raw_input_lifecycle_lock = threading.RLock()
    bridge._raw_input_operation_lock = threading.RLock()
    bridge._raw_input_generation = 0
    bridge._raw_input_lost_generation = -1
    bridge._chromecast_raw_run: Optional[str] = None
    bridge._chromecast_button_down = None
    bridge._raw_input_stopping = False
    bridge._raw_input_retry_timer: Optional[object] = None
    bridge._raw_input_retry_token: Optional[object] = None
    bridge._raw_input_retry_delay = _RAW_INPUT_RETRY_INITIAL_SECONDS
    bridge._raw_input_timer_factory = threading.Timer
    bridge._raw_windows_key_down_query = (
        raw_input_windows.physical_key_is_down_before_injection
    )
    bridge._voice_key_physicalizer: Optional[
        voice_key_physicalizer_windows.VoiceKeyPhysicalizer
    ] = None
    bridge._voice_key_physicalizer_ready = False
    bridge._voice_key_physicalizer_lifecycle_lock = threading.RLock()
    bridge._voice_key_physicalizer_operation_lock = threading.Lock()
    bridge._voice_key_physicalizer_generation = 0
    bridge._voice_key_physicalizer_lost_generation = -1
    bridge._voice_key_physicalizer_stopping = False
    bridge._voice_key_physicalizer_retry_timer: Optional[object] = None
    bridge._voice_key_physicalizer_retry_token: Optional[object] = None
    bridge._voice_key_physicalizer_degraded_retry_deadline = 0.0
    bridge._voice_key_physicalizer_timer_factory = threading.Timer


def cancel_chromecast_mappings(bridge):
    with bridge._input_arbitration_lock:
        bridge._accept_input_events = False
        bridge._chromecast_button_down = None
        bridge._button_combos.reset()
        bridge._button_gestures.reset()


def resume_chromecast_input(bridge, run: str | None = None):
    observer_listener = None
    with bridge._input_arbitration_lock:
        bridge._button_input_release_retry_stopping = False
        bridge._accept_input_events = True
        with bridge._raw_input_lifecycle_lock:
            bridge._chromecast_raw_run = run
            if (bridge._hid_listener is None or not bridge._hid_listener.is_running
                    or bridge._raw_input_lost_generation == bridge._raw_input_generation):
                bridge._schedule_raw_input_recovery_locked()
            else:
                observer_listener = bridge._hid_listener
                observer_listener.start_button_observation(run)
    if observer_listener is not None:
        observer_listener.refresh_button_observation()


def release_chromecast_inputs(bridge):
    with bridge._button_action_lock:
        bridge._button_input_release_retry_stopping = True
        bridge._cancel_button_input_release_retry_locked(reset_delay=False)
        return bridge._release_pending_button_inputs()


def route_chromecast_edge(bridge, edge):
    if edge.action == "cancel":
        with bridge._runtime_status_lock:
            bridge._runtime_button_presses.discard(("chromecast", edge.button))
    with bridge._input_arbitration_lock:
        # The receiver permits one held button. A change of key cancels it.
        down = bridge._chromecast_button_down
        bridge._chromecast_button_down = None
        if edge.action == "cancel":
            bridge._cancel_input_gestures_for_buttons({edge.button}, reason="chromecast_cancel",
                                                   block_until_release=False)
            return
        if not bridge._accept_input_events:
            return
        if edge.action == "down":
            bridge._chromecast_button_down = edge
            bridge._on_button_event(edge.button, True, event_source="chromecast")
            return
        held = None
        if (down is not None and down.entity == edge.entity and down.generation == edge.generation
                and down.button == edge.button and edge.time >= down.time):
            # Subtract capture times, not delivery times. Avoid rounding an
            # exact threshold press down due to floating-point subtraction.
            held = round(edge.time - down.time, 6)
        bridge._on_button_event(edge.button, False, event_source="chromecast", physical_hold_seconds=held)


def start_input_channels(bridge) -> None:
    """Start process-lifetime input resources before any BLE attempt."""

    from . import remote_selection
    if not bridge._selected_remote_key:
        raise remote_selection.SelectionError("请先在设备页选择要使用的遥控器。")

    with bridge._voice_shortcut.lock:
        bridge._accept_input_events = True
    with bridge._voice_key_physicalizer_lifecycle_lock:
        bridge._voice_key_physicalizer_stopping = False
    with bridge._raw_input_lifecycle_lock:
        bridge._raw_input_stopping = False
    if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
        bridge._start_hid_listener()
        return
    if (bridge._remote_profile == remote_selection.RC003_PROFILE
            and not voice_route.uses_local(bridge._config)
            and bridge._configured_voice_hotkey_backend() == _VOICE_HOTKEY_BACKEND_DOUBAO
            and doubao_voice_keyboard.installed_service() is not None):
        try:
            bridge._doubao_keyboard_host.warm_up()
        except OSError as error:
            doubao_voice_keyboard.report_failure(bridge._log_keyboard_failure, "prepare", error=error)
    if (bridge._remote_profile == remote_selection.RC003_PROFILE
            and xiaomi_input_recovery_windows.enhanced_keys_bound(bridge._selected_remote_key)):
        receiver = quarbor_input_windows.QuarborReceiver(
            bridge._selected_remote_key, bridge._on_direct_hid_report, bridge._on_hid_tap_status)
        bridge._hid_report_tap = receiver
        bridge._set_runtime_input_state(raw_input_state="quarbor", hid_tap_state="starting",
                                      voice_key_physicalizer_state="not_required")
        receiver.start()
        bridge._start_hid_listener()
        return
    # With the Windows driver the OS owns the keys. Raw Input can observe
    # the selected device without taking over or replaying its actions.
    bridge._set_runtime_input_state(hid_tap_state="system_keys",
                                  voice_key_physicalizer_state="not_required")
    bridge._start_hid_listener()


def start_voice_key_physicalizer(bridge, *, recovering: bool = False) -> None:
    with bridge._voice_key_physicalizer_operation_lock:
        with bridge._voice_key_physicalizer_lifecycle_lock:
            if (
                bridge._voice_key_physicalizer_stopping
                or not bridge._accept_input_events
            ):
                return
            current = bridge._voice_key_physicalizer
            if (
                current is not None
                and current.is_running
                and bool(getattr(current, "accepts_new_down", True))
            ):
                return
            if current is not None and current.is_running:
                bridge._voice_key_physicalizer_ready = False
                if not bridge._voice_key_physicalizer_degraded_retry_deadline:
                    bridge._voice_key_physicalizer_degraded_retry_deadline = (
                        time.monotonic()
                        + _VOICE_KEY_PHYSICALIZER_DEGRADED_RETRY_WINDOW_SECONDS
                    )
                bridge._schedule_voice_key_physicalizer_recovery_locked()
                return
            # A queued callback belongs to the owner/generation captured
            # when it was scheduled. Retire that work before publishing a
            # replacement so a failed replacement start can own the sole
            # retry slot.
            bridge._cancel_voice_key_physicalizer_retry_locked()
            bridge._voice_key_physicalizer = None
            bridge._voice_key_physicalizer_generation += 1
            generation = bridge._voice_key_physicalizer_generation
            bridge._voice_key_physicalizer_lost_generation = -1
            physicalizer = (
                voice_key_physicalizer_windows.VoiceKeyPhysicalizer()
            )
            bridge._voice_key_physicalizer = physicalizer
            bridge._voice_key_physicalizer_ready = False
            state = "recovering" if recovering else "starting"
        bridge._set_runtime_input_state(
            voice_key_physicalizer_state=state
        )
        set_tracking_lost_callback = getattr(
            physicalizer,
            "set_tracking_lost_callback",
            None,
        )
        if callable(set_tracking_lost_callback):
            set_tracking_lost_callback(
                lambda physicalizer=physicalizer, generation=generation: (
                    bridge._on_voice_key_physicalizer_tracking_lost(
                        physicalizer,
                        generation,
                    )
                )
            )
        set_health_failure_callback = getattr(
            physicalizer,
            "set_health_failure_callback",
            None,
        )
        if callable(set_health_failure_callback):
            set_health_failure_callback(
                lambda reason, snapshot, physicalizer=physicalizer,
                generation=generation: (
                    bridge._on_voice_key_physicalizer_health_failure(
                        physicalizer,
                        generation,
                        reason,
                        snapshot,
                    )
                )
            )
        try:
            physicalizer.start()
        except (
            voice_key_physicalizer_windows.
            VoiceKeyPhysicalizerUnavailableError
        ) as exc:
            with bridge._voice_key_physicalizer_lifecycle_lock:
                if (
                    bridge._voice_key_physicalizer is physicalizer
                    and bridge._voice_key_physicalizer_generation == generation
                ):
                    bridge._voice_key_physicalizer_ready = False
                    if not physicalizer.is_running:
                        bridge._voice_key_physicalizer = None
                    bridge._schedule_voice_key_physicalizer_recovery_locked()
            bridge._set_runtime_input_state(
                voice_key_physicalizer_state="failed"
            )
            if physicalizer.is_running:
                bridge._logger.exception(
                    "startup: voice key physicalizer failed but is still running; "
                    "owner retained for cleanup"
                )
                raise
            bridge._logger.warning(
                "startup: voice key physicalizer unavailable; recovery scheduled: %s",
                exc,
            )
            return

        stop_stale_instance = False
        with bridge._voice_key_physicalizer_lifecycle_lock:
            current_generation = bridge._voice_key_physicalizer_generation
            stale = (
                bridge._voice_key_physicalizer is not physicalizer
                or current_generation != generation
                or bridge._voice_key_physicalizer_stopping
            )
            lost = bridge._voice_key_physicalizer_lost_generation == generation
            if stale:
                stop_stale_instance = physicalizer.is_running
            elif lost or not physicalizer.is_running:
                bridge._voice_key_physicalizer_ready = False
                bridge._schedule_voice_key_physicalizer_recovery_locked()
            else:
                bridge._voice_key_physicalizer_ready = True
                bridge._voice_key_physicalizer_degraded_retry_deadline = 0.0
        if stop_stale_instance:
            try:
                physicalizer.stop()
            except Exception:
                bridge._logger.exception(
                    "cleanup: stale voice key physicalizer did not stop"
                )
            return
        if lost or not physicalizer.is_running:
            bridge._set_runtime_input_state(
                voice_key_physicalizer_state="recovering"
            )
            return
        bridge._set_runtime_input_state(
            voice_key_physicalizer_state="ready"
        )
        bridge._logger.info("startup: marked voice key physicalizer enabled")


def cancel_voice_key_physicalizer_retry_locked(bridge) -> None:
    timer = bridge._voice_key_physicalizer_retry_timer
    bridge._voice_key_physicalizer_retry_timer = None
    bridge._voice_key_physicalizer_retry_token = None
    if timer is None:
        return
    cancel = getattr(timer, "cancel", None)
    if callable(cancel):
        try:
            cancel()
        except BaseException:
            pass


def schedule_voice_key_physicalizer_recovery_locked(bridge) -> None:
    if (
        bridge._voice_key_physicalizer_stopping
        or not bridge._accept_input_events
        or bridge._voice_key_physicalizer_retry_timer is not None
    ):
        return
    token = object()
    expected_physicalizer = bridge._voice_key_physicalizer
    expected_generation = bridge._voice_key_physicalizer_generation
    try:
        timer = bridge._voice_key_physicalizer_timer_factory(
            _VOICE_KEY_PHYSICALIZER_RETRY_SECONDS,
            lambda token=token,
            expected_physicalizer=expected_physicalizer,
            expected_generation=expected_generation: (
                bridge._recover_voice_key_physicalizer(
                    token,
                    expected_physicalizer,
                    expected_generation,
                )
            ),
        )
        if isinstance(timer, threading.Thread):
            timer.daemon = True
        bridge._voice_key_physicalizer_retry_token = token
        bridge._voice_key_physicalizer_retry_timer = timer
        timer.start()
    except BaseException as exc:
        if bridge._voice_key_physicalizer_retry_token is token:
            bridge._voice_key_physicalizer_retry_token = None
            bridge._voice_key_physicalizer_retry_timer = None
        bridge._logger.error(
            "voice key physicalizer recovery timer failed: error_type=%s",
            type(exc).__name__,
        )


def recover_voice_key_physicalizer(
    bridge,
    token: object,
    expected_physicalizer: Optional[
        voice_key_physicalizer_windows.VoiceKeyPhysicalizer
    ],
    expected_generation: int,
) -> None:
    with bridge._voice_key_physicalizer_lifecycle_lock:
        if bridge._voice_key_physicalizer_retry_token is not token:
            return
        bridge._voice_key_physicalizer_retry_token = None
        bridge._voice_key_physicalizer_retry_timer = None
        if (
            bridge._voice_key_physicalizer_stopping
            or not bridge._accept_input_events
        ):
            return
        if (
            bridge._voice_key_physicalizer is not expected_physicalizer
            or bridge._voice_key_physicalizer_generation
            != expected_generation
        ):
            return
        physicalizer = bridge._voice_key_physicalizer
        generation = bridge._voice_key_physicalizer_generation
        running = bool(physicalizer is not None and physicalizer.is_running)
        accepts_new_down = bool(
            running and getattr(physicalizer, "accepts_new_down", True)
        )
        if running and accepts_new_down:
            if bridge._voice_key_physicalizer_lost_generation == generation:
                bridge._schedule_voice_key_physicalizer_recovery_locked()
                return
            bridge._voice_key_physicalizer_ready = True
            bridge._voice_key_physicalizer_degraded_retry_deadline = 0.0
            return
    if running:
        with bridge._voice_shortcut.lock:
            cleanup_blocks_recovery = bool(
                bridge._voice_shortcut.pending_tokens is not None
                or bridge._voice_shortcut.controller.active
                or bridge._doubao_session.busy
            )
        if cleanup_blocks_recovery:
            with bridge._voice_key_physicalizer_lifecycle_lock:
                if (
                    bridge._voice_key_physicalizer is not physicalizer
                    or bridge._voice_key_physicalizer_generation != generation
                    or bridge._voice_key_physicalizer_stopping
                    or not bridge._accept_input_events
                ):
                    return
                if (
                    bridge._voice_key_physicalizer_degraded_retry_deadline
                    and time.monotonic()
                    < bridge._voice_key_physicalizer_degraded_retry_deadline
                ):
                    bridge._schedule_voice_key_physicalizer_recovery_locked()
                    return
            bridge._set_runtime_input_state(
                voice_key_physicalizer_state="failed"
            )
            bridge._diagnostic_trace.emit(
                "voice_key_physicalizer_health",
                status="blocked",
                reason="owned_cleanup_unresolved",
                app_generation=int(generation),
            )
            bridge._logger.error(
                "voice key physicalizer recovery blocked: owned voice "
                "shortcut cleanup is still unresolved"
            )
            return

        stop_succeeded = False
        with bridge._voice_key_physicalizer_operation_lock:
            with bridge._voice_key_physicalizer_lifecycle_lock:
                if (
                    bridge._voice_key_physicalizer is not physicalizer
                    or bridge._voice_key_physicalizer_generation != generation
                    or bridge._voice_key_physicalizer_stopping
                    or not bridge._accept_input_events
                ):
                    return
            try:
                physicalizer.stop()
            except Exception:
                bridge._logger.exception(
                    "voice key physicalizer recovery could not retire the "
                    "degraded owner; replacement not started"
                )
            else:
                stop_succeeded = True
                with bridge._voice_key_physicalizer_lifecycle_lock:
                    if (
                        bridge._voice_key_physicalizer is physicalizer
                        and bridge._voice_key_physicalizer_generation == generation
                    ):
                        bridge._voice_key_physicalizer = None
                        bridge._voice_key_physicalizer_ready = False
        if not stop_succeeded:
            bridge._set_runtime_input_state(
                voice_key_physicalizer_state="failed"
            )
            return
        bridge._set_runtime_input_state(
            voice_key_physicalizer_state="recovering"
        )
        bridge._start_voice_key_physicalizer(recovering=True)
        return

    with bridge._voice_key_physicalizer_lifecycle_lock:
        if (
            bridge._voice_key_physicalizer is not physicalizer
            or bridge._voice_key_physicalizer_generation != generation
            or bridge._voice_key_physicalizer_stopping
            or not bridge._accept_input_events
        ):
            return
        bridge._voice_key_physicalizer = None
    bridge._set_runtime_input_state(
        voice_key_physicalizer_state="recovering"
    )
    bridge._start_voice_key_physicalizer(recovering=True)


def resume_degraded_voice_key_physicalizer_recovery(bridge) -> None:
    """Resume one blocked recovery after authoritative cleanup succeeds."""

    with bridge._voice_key_physicalizer_lifecycle_lock:
        physicalizer = bridge._voice_key_physicalizer
        if (
            physicalizer is None
            or not physicalizer.is_running
            or bool(getattr(physicalizer, "accepts_new_down", True))
            or bridge._voice_key_physicalizer_stopping
            or not bridge._accept_input_events
        ):
            return
        bridge._voice_key_physicalizer_degraded_retry_deadline = (
            time.monotonic()
            + _VOICE_KEY_PHYSICALIZER_DEGRADED_RETRY_WINDOW_SECONDS
        )
        bridge._schedule_voice_key_physicalizer_recovery_locked()


def cancel_raw_input_retry_locked(bridge) -> None:
    timer = bridge._raw_input_retry_timer
    bridge._raw_input_retry_timer = None
    bridge._raw_input_retry_token = None
    if timer is None:
        return
    cancel = getattr(timer, "cancel", None)
    if callable(cancel):
        try:
            cancel()
        except BaseException:
            pass


def schedule_raw_input_recovery_locked(bridge) -> None:
    if (
        bridge._raw_input_stopping
        or not bridge._accept_input_events
        or bridge._raw_input_retry_timer is not None
    ):
        return
    token = object()
    delay = bridge._raw_input_retry_delay
    bridge._raw_input_retry_delay = min(
        _RAW_INPUT_RETRY_MAX_SECONDS,
        max(_RAW_INPUT_RETRY_INITIAL_SECONDS, delay * 2.0),
    )
    try:
        timer = bridge._raw_input_timer_factory(
            delay,
            lambda token=token: bridge._recover_raw_input_listener(token),
        )
        if isinstance(timer, threading.Thread):
            timer.daemon = True
        bridge._raw_input_retry_token = token
        bridge._raw_input_retry_timer = timer
        timer.start()
    except BaseException as exc:  # noqa: BLE001 - input remains failed closed
        if bridge._raw_input_retry_token is token:
            bridge._raw_input_retry_token = None
            bridge._raw_input_retry_timer = None
        bridge._logger.error(
            "Raw Input recovery timer failed: error_type=%s",
            type(exc).__name__,
        )


def raw_input_callback_is_current(
    bridge,
    listener: Optional[raw_input_windows.RawInputButtonListener],
    generation: Optional[int],
) -> bool:
    if listener is None and generation is None:
        return True
    if listener is None or generation is None:
        return False
    with bridge._raw_input_lifecycle_lock:
        return (
            not bridge._raw_input_stopping
            and bridge._hid_listener is listener
            and bridge._raw_input_generation == int(generation)
        )


def cancel_raw_input_ownership_locked(bridge, *, reason: str) -> set[str]:
    """Cancel every Raw-owned edge while the input lock is held."""

    tracked_logical_buttons, tracked_physical_buttons = (
        bridge._raw_fallback_tracked_button_ids_locked()
    )
    raw_fallback_buttons = (
        set(bridge._raw_fallback_buttons_down) | tracked_logical_buttons
    )
    raw_fallback_physical_buttons = (
        bridge._take_raw_fallback_physical_buttons_locked(
            raw_fallback_buttons
        )
    )
    affected_buttons = raw_fallback_buttons | tracked_physical_buttons
    bridge._cancel_all_raw_fallback_hold_guards_locked()
    bridge._raw_fallback_buttons_down.clear()
    if affected_buttons:
        bridge._cancel_input_gestures(
            affected_buttons,
            reason=reason,
            block_until_release=True,
        )
        bridge._release_raw_fallback_keyups(
            raw_fallback_physical_buttons,
            reason=reason,
        )
    return affected_buttons


def recover_raw_input_listener(bridge, token: object) -> None:
    with bridge._raw_input_operation_lock:
        with bridge._input_arbitration_lock:
            with bridge._raw_input_lifecycle_lock:
                if bridge._raw_input_retry_token is not token:
                    return
                bridge._raw_input_retry_token = None
                bridge._raw_input_retry_timer = None
                if bridge._raw_input_stopping or not bridge._accept_input_events:
                    return
                if (bridge._remote_profile == remote_selection.CHROMECAST_PROFILE
                        and bridge._chromecast_runtime.voice_host is not None
                        and not bridge._chromecast_runtime.voice_host.closed):
                    # Preserve physical ownership until the voice owner has
                    # released its keys. A tracker restart clears snapshots.
                    bridge._chromecast_runtime.voice_host.cancel_recording()
                    bridge._schedule_raw_input_recovery_locked()
                    return
                if (bridge._remote_profile == remote_selection.CHROMECAST_PROFILE
                        and not bridge._release_pending_button_keys()):
                    bridge._schedule_raw_input_recovery_locked()
                    return
                listener = bridge._hid_listener
                if listener is not None:
                    # Invalidate every callback before stop() can emit
                    # forced releases. The arbitration lock also lets an
                    # already-running callback finish before its resulting
                    # state is cancelled below.
                    bridge._raw_input_generation += 1
            if listener is not None:
                bridge._cancel_raw_input_ownership_locked(
                    reason="raw_input_recovery"
                )

        if listener is not None:
            try:
                listener.stop()
            except Exception:
                bridge._set_raw_listener_state("failed_stopping")
                bridge._logger.exception(
                    "Raw Input recovery could not stop the old listener"
                )
                with bridge._raw_input_lifecycle_lock:
                    bridge._schedule_raw_input_recovery_locked()
                return
            with bridge._raw_input_lifecycle_lock:
                if bridge._hid_listener is listener:
                    bridge._hid_listener = None
                    bridge._raw_fallback_tracking_active = False

        try:
            bridge._start_hid_listener_owned(recovering=True)
        except raw_input_windows.RawInputUnavailableError:
            bridge._logger.exception(
                "Raw Input recovery retained a listener that did not start cleanly"
            )
            with bridge._raw_input_lifecycle_lock:
                bridge._schedule_raw_input_recovery_locked()


def start_hid_listener(bridge, *, recovering: bool = False) -> None:
    with bridge._raw_input_operation_lock:
        bridge._start_hid_listener_owned(recovering=recovering)


def _raw_listener_is_keyboard_only(bridge) -> bool:
    return (bridge._remote_profile == remote_selection.CHROMECAST_PROFILE
            or bridge._runtime_raw_input_state == "quarbor")


def set_raw_listener_state(bridge, state: str) -> None:
    # The auxiliary tracker does not report the remote receiver's state.
    if _raw_listener_is_keyboard_only(bridge):
        bridge._logger.info("keyboard safety tracking state=%s", state)
    else:
        bridge._set_runtime_input_state(raw_input_state=state)


def start_hid_listener_owned(bridge, *, recovering: bool = False) -> None:
    """Best-effort: buttons fail closed independently of BLE/voice.

    Multiple matching HID device paths -> fail closed for buttons only
    (log and leave the listener unstarted); this must not tear down the
    BLE/voice path, which does not depend on HID at all.

    XRBM-019 review round 1 P1 #3: a failed ``start()`` call does not
    necessarily mean the listener never came alive - it may have left a
    thread/window behind that its own bounded failed-start cleanup could
    not stop (see raw_input_windows.py's ``_abandon_failed_start()``,
    which keeps ``is_running`` honest for exactly this reason). Clearing
    ``bridge._hid_listener`` to ``None`` unconditionally here would lose
    that owner reference and let a later ``_connect_once()`` generation
    start a second listener over the still-live one. Only clear it once
    the listener itself confirms it is not running; otherwise retain and
    re-raise so this propagates up through ``_connect_once()`` into
    ``ConnectionSupervisor.run_forever()``'s except handler, which still
    falls through to ``_cleanup_once()`` - giving cleanup a chance to
    retry stopping it, exactly like any other retained-owner failure.
    """

    with bridge._input_arbitration_lock:
        with bridge._raw_input_lifecycle_lock:
            if bridge._raw_input_stopping or not bridge._accept_input_events:
                return
            current = bridge._hid_listener
            if current is not None and bool(
                getattr(current, "is_running", False)
            ):
                return
            bridge._hid_listener = None
            bridge._raw_fallback_tracking_active = False
            bridge._raw_input_generation += 1
            generation = bridge._raw_input_generation
            bridge._raw_input_lost_generation = -1

    bridge._set_raw_listener_state("recovering" if recovering else "starting")
    keyboard_only = _raw_listener_is_keyboard_only(bridge)
    enumeration, selection = {}, {}
    lookup_outcome = "lookup_interrupted"
    try:
        device_path = None
        if not keyboard_only:
            paths = raw_input_windows.enumerate_matching_device_paths(diagnostic=enumeration)
            device_path = remote_selection.selected_raw_path(
                paths, bridge._selected_remote_key, diagnostic=selection)
            lookup_outcome = "path_selected"
    except raw_input_windows.RawInputUnavailableError as exc:
        lookup_outcome = "unavailable"
        bridge._set_runtime_input_state(raw_input_state="unavailable")
        bridge._logger.info("startup: Raw Input unavailable; buttons disabled: %s", exc)
        with bridge._raw_input_lifecycle_lock:
            if bridge._raw_input_generation == generation:
                bridge._schedule_raw_input_recovery_locked()
        return
    except hid_identity.NoDevicePathFoundError:
        lookup_outcome = "no_device"
        bridge._set_runtime_input_state(raw_input_state="no_device")
        bridge._logger.info("startup: no RC003 HID device path found; buttons unavailable")
        with bridge._raw_input_lifecycle_lock:
            if bridge._raw_input_generation == generation:
                bridge._schedule_raw_input_recovery_locked()
        return
    except hid_identity.AmbiguousDevicePathError as exc:
        lookup_outcome = "ambiguous"
        bridge._set_runtime_input_state(raw_input_state="ambiguous")
        bridge._logger.info(
            "startup: buttons failing closed, ambiguous HID device paths: %s", exc
        )
        with bridge._raw_input_lifecycle_lock:
            if bridge._raw_input_generation == generation:
                bridge._schedule_raw_input_recovery_locked()
        return
    finally:
        if not keyboard_only:
            bridge._record_raw_input_lookup(generation, lookup_outcome, enumeration, selection)

    listener = raw_input_windows.RawInputButtonListener(
        bridge._on_raw_button_event
    )
    if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
        from .chromecast_raw_observation import ChromecastRawInputObserver
        listener.set_button_observer(ChromecastRawInputObserver(
            bridge._selected_remote_key, bridge._logger, generation,
            on_private_report=bridge._chromecast_runtime.raw_button_report
            if bridge._chromecast_runtime._allow_raw else None))
    with bridge._raw_input_lifecycle_lock:
        if (
            bridge._raw_input_stopping
            or not bridge._accept_input_events
            or bridge._raw_input_generation != generation
        ):
            return
        if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
            listener.start_button_observation(bridge._chromecast_raw_run)
        bridge._hid_listener = listener
    if not keyboard_only:
        bridge._sync_physical_bindings_to_listener()
    set_sourced_button_event_callback = getattr(
        listener,
        "set_sourced_button_event_callback",
        None,
    )
    if not keyboard_only and callable(set_sourced_button_event_callback):
        set_sourced_button_event_callback(
            lambda button_id, is_pressed, source, windows_button_id: (
                bridge._on_raw_button_event(
                button_id,
                is_pressed,
                source,
                windows_button_id,
                _listener=listener,
                _generation=generation,
            )
            )
        )
    set_raw_event_callback = getattr(
        listener,
        "set_raw_event_callback",
        None,
    )
    if not keyboard_only and callable(set_raw_event_callback):
        set_raw_event_callback(
            lambda event: bridge._on_raw_physical_event(
                event,
                _listener=listener,
                _generation=generation,
            )
        )
        with bridge._raw_input_lifecycle_lock:
            if (
                bridge._hid_listener is listener
                and bridge._raw_input_generation == generation
                and bridge._runtime_hid_tap_state != "system_keys"
            ):
                bridge._raw_fallback_tracking_active = True
    set_device_removed_callback = getattr(
        listener,
        "set_device_removed_callback",
        None,
    )
    if not keyboard_only and callable(set_device_removed_callback):
        set_device_removed_callback(
            lambda: bridge._on_raw_input_device_removed(
                _listener=listener,
                _generation=generation,
            )
        )
    set_input_corruption_callback = getattr(
        listener,
        "set_input_corruption_callback",
        None,
    )
    if not keyboard_only and callable(set_input_corruption_callback):
        set_input_corruption_callback(
            lambda reason: bridge._on_raw_input_corruption(
                reason,
                _listener=listener,
                _generation=generation,
            )
        )
    set_physical_keyboard_tracking_lost_callback = getattr(
        listener,
        "set_physical_keyboard_tracking_lost_callback",
        None,
    )
    if callable(set_physical_keyboard_tracking_lost_callback):
        set_physical_keyboard_tracking_lost_callback(
            lambda reason: bridge._on_physical_keyboard_tracking_lost(
                reason,
                _listener=listener,
                _generation=generation,
            )
        )
    try:
        listener.start(device_path)
    except raw_input_windows.RawInputUnavailableError as exc:
        if bridge._remote_profile == remote_selection.CHROMECAST_PROFILE:
            listener.report_button_observation("listener_start_failed")
        if listener.is_running:
            bridge._set_raw_listener_state("failed_running")
            bridge._logger.exception(
                "startup: Raw Input listener failed to start but is still running; "
                "owner retained for cleanup to retry"
            )
            raise
        bridge._logger.info("startup: Raw Input listener failed to start: %s", exc)
        with bridge._raw_input_lifecycle_lock:
            if (
                bridge._hid_listener is listener
                and bridge._raw_input_generation == generation
            ):
                bridge._hid_listener = None
                bridge._raw_fallback_tracking_active = False
                bridge._schedule_raw_input_recovery_locked()
        bridge._set_raw_listener_state("failed")
        return
    with bridge._input_arbitration_lock:
        with bridge._raw_input_lifecycle_lock:
            stale = (
                bridge._raw_input_stopping
                or not bridge._accept_input_events
                or bridge._hid_listener is not listener
                or bridge._raw_input_generation != generation
            )
            lost = bridge._raw_input_lost_generation == generation
            running = listener.is_running
            if not stale and (lost or not running):
                bridge._schedule_raw_input_recovery_locked()
            elif not stale:
                bridge._raw_input_retry_delay = (
                    _RAW_INPUT_RETRY_INITIAL_SECONDS
                )
        if not stale:
            bridge._set_raw_listener_state("recovering" if lost or not running else "ready")
    if stale:
        if listener.is_running:
            try:
                listener.stop()
            except Exception:
                bridge._logger.exception(
                    "cleanup: stale Raw Input listener did not stop"
                )
        return
    if lost or not running:
        return
