"""App-wiring/thread-safety tests for app.py's RC003App (XRBM-018 DoD 4).

``RC003App.__init__`` is safe to construct off Windows: config/hotkey/
voice-controller/supervisor setup is pure Python, and the real Win32/WinRT
calls only happen inside ``_connect_once()``/the HID listener, which these
tests never call. Constructing a real ``RC003App`` and substituting its
BLE-session/playback collaborators with lightweight recorders lets these
tests exercise the actual wiring DECISIONS app.py makes - host hotkey
failure suppresses MIC_OPEN, playback write failure fails closed and
requests a reconnect, and that request happens correctly from a real
worker thread - without any Windows API, matching this project's existing
"test contracts, not implementation-mirroring fakes" approach.

The host-hotkey-unavailable case doesn't even need mocking: off Windows,
win32_input.py's ``_require_windows()`` genuinely raises
``Win32InputUnavailableError`` on every call, so it exercises the exact
"hotkey failed to deliver" branch app.py must fail closed on - not a stand-
in for it.
"""

import asyncio
from contextlib import ExitStack
import json
from dataclasses import replace
import logging
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from ovb_rc003 import app as app_module
from ovb_rc003 import (
    bridge_runtime_status,
    config,
    frida_compat,
    identity,
    key_detection_bridge,
    key_mapping,
    logging_setup,
    raw_input_windows,
    settings_ui,
    voice_program_manager,
    win32_input,
    win32_keys,
)
from ovb_rc003.atvv_session import AudioStarted, AudioStopped, MicButtonPressed

DEFAULT_VOICE_TOKENS = ("ralt",)
WETYPE_VOICE_TOKENS = ("lctrl", "lshift", "f9")


def _run(coro):
    # Explicitly closing the loop (XRBM-018 review round 2 evidence: a
    # ResourceWarning for an unclosed test event loop) rather than letting
    # it be garbage-collected.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeBleSession:
    def __init__(self, close_raises=False):
        self.mic_open_calls = 0
        self.mic_close_calls = 0
        self.close_raises = close_raises
        self.close_calls = 0
        self.audio_arrival_watermark = -1

    def send_mic_open_threadsafe(self):
        self.mic_open_calls += 1

    def send_mic_close_threadsafe(self):
        self.mic_close_calls += 1

    async def close(self):
        self.close_calls += 1
        if self.close_raises:
            raise RuntimeError("simulated BLE worker thread that did not stop")


class _FakeHidListener:
    def __init__(self, stop_raises=False):
        self.stop_raises = stop_raises
        self.stop_calls = 0

    def stop(self):
        self.stop_calls += 1
        if self.stop_raises:
            raise RuntimeError("simulated Raw Input listener thread that did not stop")


class _FakeInputOwner:
    def __init__(self, stop_raises=False):
        self.stop_raises = stop_raises
        self.stop_calls = 0

    def stop(self):
        self.stop_calls += 1
        if self.stop_raises:
            raise RuntimeError("simulated input owner that did not stop")


class _FakeVoicePhysicalizer:
    def __init__(
        self,
        *,
        start_error=None,
        immediate_exit=False,
        accepts_new_down=True,
        stop_error=None,
    ):
        self.start_error = start_error
        self.immediate_exit = immediate_exit
        self.is_running = False
        self.accepts_new_down = accepts_new_down
        self.stop_error = stop_error
        self.start_calls = 0
        self.stop_calls = 0
        self.callback = None
        self.health_callback = None
        self.tracker_generation = 1
        self.installation_epoch = 1

    def set_tracking_lost_callback(self, callback):
        self.callback = callback

    def set_health_failure_callback(self, callback):
        self.health_callback = callback

    def start(self):
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        self.is_running = not self.immediate_exit
        self.accepts_new_down = self.is_running

    def stop(self):
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error
        self.is_running = False
        self.accepts_new_down = False

    def emit_loss(self):
        if self.callback is not None:
            self.callback()


class _ManualTimer:
    def __init__(self, callback):
        self.callback = callback
        self.cancelled = False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.callback()


class _FakePlaybackSink:
    def __init__(self, fail_write=False, close_raises=False):
        self.fail_write = fail_write
        self.close_raises = close_raises
        self.write_calls = []
        self.closed = False
        self.close_calls = 0

    def write(self, samples):
        self.write_calls.append(samples)
        if self.fail_write:
            raise OSError("simulated PortAudio write failure")

    def close(self):
        self.close_calls += 1
        if self.close_raises:
            raise RuntimeError("simulated PortAudio stream that did not close")
        self.closed = True


class _FakeHidListenerForFailedStart:
    """XRBM-019 review round 1 P1 #3: a fake standing in for
    RawInputButtonListener itself (not just its ``start()`` outcome), so
    ``_start_hid_listener()`` can be exercised end-to-end off Windows -
    ``is_running`` is the source of truth a failed ``start()`` must consult
    before deciding whether to keep or discard the owner reference.
    """

    def __init__(self, is_running_after_failed_start):
        self._is_running_after_failed_start = is_running_after_failed_start
        self.start_calls = 0

    @property
    def is_running(self):
        return self._is_running_after_failed_start

    def start(self, device_path):
        self.start_calls += 1
        raise app_module.raw_input_windows.RawInputUnavailableError("simulated failed start")

    def stop(self):
        pass


class _FakeRecoveringRawListener:
    def __init__(
        self,
        *,
        start_error=None,
        running_after_start=True,
        running_after_error=False,
        stop_error=None,
    ):
        self.start_error = start_error
        self.running_after_start = running_after_start
        self.running_after_error = running_after_error
        self.stop_error = stop_error
        self.is_running = False
        self.start_calls = 0
        self.stop_calls = 0
        self.sourced_callback = None
        self.raw_callback = None
        self.removed_callback = None
        self.corruption_callback = None
        self.tracking_lost_callback = None
        self.physical_bindings = None

    def set_sourced_button_event_callback(self, callback):
        self.sourced_callback = callback

    def set_raw_event_callback(self, callback):
        self.raw_callback = callback

    def set_device_removed_callback(self, callback):
        self.removed_callback = callback

    def set_input_corruption_callback(self, callback):
        self.corruption_callback = callback

    def set_physical_keyboard_tracking_lost_callback(self, callback):
        self.tracking_lost_callback = callback

    def set_physical_bindings(self, bindings):
        self.physical_bindings = dict(bindings)

    def start(self, _device_path):
        self.start_calls += 1
        if self.start_error is not None:
            self.is_running = self.running_after_error
            raise self.start_error
        self.is_running = self.running_after_start

    def stop(self):
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error
        self.is_running = False


def _build_app(tmp_root: Path) -> "app_module.RC003App":
    # Redirect config_root (and therefore logging_setup's log directory) at
    # a throwaway temp directory instead of the real machine's config/log
    # location - RC003App.__init__ always calls config.config_root()/
    # logging_setup.get_logger(), neither of which touch any Windows API.
    original = config.config_root
    config.config_root = lambda: tmp_root
    try:
        return app_module.RC003App()
    finally:
        config.config_root = original


def _build_app_with_owned_loop(tmp_root: Path):
    """Like _build_app(), but explicitly creates a fresh event loop and sets
    it as this thread's current loop before constructing the app (XRBM-026).

    RC003App.__init__ builds a ConnectionSupervisor, whose __init__ captures
    ``loop or asyncio.get_event_loop()`` (connection_supervisor.py) - called
    here synchronously, off any running loop. Without an owned loop already
    set, that would silently create-and-cache this thread's implicit default
    loop the first time any test builds an RC003App - a loop nothing then
    ever closes (see EventLoopOwnershipRegressionTests for the exact red
    evidence this reproduces and fixes). Returns ``(app, loop)``; the caller
    owns ``loop`` and must ``asyncio.set_event_loop(None)`` then
    ``loop.close()`` it when done - exactly mirroring the real app's own
    ``asyncio.run(_run())`` construction, which owns and closes its loop too.
    """

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = _build_app(tmp_root)
    return app, loop


class _AppWiringTestCase(unittest.TestCase):
    def setUp(self):
        # Most cases exercise legacy dispatch. The native cases opt in explicitly.
        native_service = mock.patch.object(app_module.doubao_voice_keyboard, "installed_service", return_value=None)
        native_service.start()
        self.addCleanup(native_service.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # XRBM-026 red evidence (real Windows run 29644660267): 425 tests
        # passed, then the process printed an ignored "unclosed event loop"
        # ResourceWarning for a ProactorEventLoop plus two unclosed self-pipe
        # sockets - AFTER unittest's own summary, so -W error::ResourceWarning
        # never sees it and the step still exits 0 (a ResourceWarning-turned-
        # exception raised inside a __del__/finalizer is unraisable; Python
        # can only print it via sys.unraisablehook, never let it change an
        # already-computed exit code - see EventLoopOwnershipRegressionTests
        # below for a deterministic, isolated-subprocess reproduction).
        # _build_app_with_owned_loop() above threads a per-test owned loop
        # into ConnectionSupervisor instead - never the ambient, never-closed
        # default the old bare _build_app() call left behind.
        self.app, self._loop = _build_app_with_owned_loop(Path(self._tmp.name))
        self.addCleanup(self.app._diagnostic_trace.close)
        # Voice wiring tests need an explicitly configured provider, not the
        # retired none mode. This empty fixture is never launched.
        voice_exe = Path(self._tmp.name) / "test-voice.exe"
        voice_exe.touch()
        self.app._config["voice_program"] = voice_program_manager.normalize_voice_program_settings(
            {"provider": "custom", "custom_executable": str(voice_exe),
             "launch_on_bridge_start": False})
        # This wiring harness represents an explicitly selected device. PnP
        # identity isolation is tested separately in test_remote_selection.
        self.app._selected_remote_key = "a" * 64
        self.app._remote_profile = app_module.remote_selection.RC003_PROFILE
        selection_patch = mock.patch(
            "ovb_rc003.remote_selection.selected_raw_path",
            side_effect=lambda paths, _key, **_kwargs: app_module.hid_identity.select_single_device_path(paths),
        )
        selection_patch.start()
        self.addCleanup(selection_patch.stop)
        self.app._voice_audio.sink = _FakePlaybackSink()
        self.app._ble_session = _FakeBleSession()
        self.app._accept_ble_events = True
        # Most wiring tests exercise the product's mapped-button path. That
        # path is available only after the privileged HID endpoint confirms
        # that it intercepted a real report before Windows saw it.
        self.app._direct_hid_interception_ready = True
        # The real application starts both physical-input trackers before it
        # accepts mapped button events. These unit tests construct RC003App
        # directly, so establish the same ready state explicitly.
        raw_input_windows._set_physical_keyboard_tracker_active(True)
        self.app._voice_key_physicalizer_ready = True
        self.app._voice_shortcut.doubao_physicalizer = mock.Mock()
        self.app._voice_shortcut.doubao_physicalizer.start.return_value = True
        self.app._voice_shortcut.doubao_physicalizer.status = "active"
        self.app._voice_shortcut.doubao_physicalizer.error = None
        self.app._voice_shortcut.doubao_physicalizer.generation = 1
        self.app._voice_shortcut.doubao_physicalizer.target_pid = 123
        self.app._voice_shortcut.doubao_physicalizer.is_active_generation.return_value = True
        class ReadyDoubaoCapture:
            identity = None
            status = "waiting"

            def begin(inner_self):
                return None

            def poll(inner_self, _now):
                inner_self.identity = "test-capture"
                inner_self.status = "tracking"
                return False

        self.production_doubao_capture_watch_factory = self.app._doubao_capture_watch_factory
        self.app._doubao_capture_watch_factory = ReadyDoubaoCapture
        self.app._raw_windows_key_down_query = lambda _vk_code: False
        self._button_input_release_timers = []

        def button_input_release_timer_factory(delay, callback):
            timer = _ManualTimer(callback)
            timer.delay = delay
            self._button_input_release_timers.append(timer)
            return timer

        self.app._button_input_release_timer_factory = (
            button_input_release_timer_factory
        )
        self._voice_hotkey_release_timers = []

        def voice_hotkey_release_timer_factory(delay, callback):
            timer = _ManualTimer(callback)
            timer.delay = delay
            self._voice_hotkey_release_timers.append(timer)
            return timer

        self.app._voice_shortcut.timer_factory = (
            voice_hotkey_release_timer_factory
        )

    def tearDown(self):
        self.app._doubao_session.cancel_current()
        self.app._doubao_session.wait_current(1.0)
        with self.app._button_action_lock:
            self.app._button_input_release_retry_stopping = True
            self.app._cancel_button_input_release_retry_locked(reset_delay=False)
        with self.app._voice_shortcut.lock:
            self.app._cancel_voice_hold_watchdog_locked()
            self.app._voice_shortcut.retry_stopping = True
            self.app._voice_shortcut.cancel_release_retry(reset_delay=False)
        with self.app._voice_key_physicalizer_lifecycle_lock:
            self.app._voice_key_physicalizer_stopping = True
            self.app._cancel_voice_key_physicalizer_retry_locked()
        with self.app._raw_input_lifecycle_lock:
            self.app._raw_input_stopping = True
            self.app._cancel_raw_input_retry_locked()
        app_module.voice_key_physicalizer_windows._set_physical_tracker_active(
            False
        )
        raw_input_windows._set_physical_keyboard_tracker_active(False)
        playback_writer = self.app._voice_audio.writer
        if playback_writer is not None:
            playback_writer.flush(1.0)
            playback_writer.stop(1.0)
            self.app._voice_audio.writer = None
        # XRBM-023: logging_setup.get_logger() configures its FileHandler
        # exactly once per process (module-global ``_configured``) and never
        # closes it - correct for a real long-running app, but in this suite
        # it leaves an open handle inside THIS test's temp directory. Windows
        # (unlike POSIX, where you can unlink a file while a handle is still
        # open on it) refuses to delete a directory containing an open file
        # handle, so ``self._tmp.cleanup()`` below would raise on Windows
        # once any prior test in this class had already configured the
        # logger. Close/remove the handler and reset the one-time-config
        # flag first so every test starts and ends with no logging state
        # leaked into the next one.
        logger = logging.getLogger(logging_setup.LOGGER_NAME)
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
        logging_setup._configured = False
        # XRBM-026: close the loop this test owns (see setUp()) and detach
        # it as the thread's current loop, so its own eventual __del__ finds
        # is_closed() already True and stays silent - and so the NEXT test's
        # setUp() cannot mistake this now-closed loop for a live ambient one.
        asyncio.set_event_loop(None)
        self._loop.close()

    def _drain_event_loop(self):
        self._loop.run_until_complete(asyncio.sleep(0))

    def _wait_for_doubao_attempt(self):
        attempt = self.app._doubao_session.current
        self.assertIsNotNone(attempt)
        self.assertTrue(
            attempt.worker_done.wait(1.0),
            (
                f"outcome={attempt.outcome} phase={attempt.phase} "
                f"debts={sorted(attempt.cleanup_debt_snapshot())}"
            ),
        )
        return attempt

    def _flush_playback(self):
        writer = self.app._voice_audio.writer
        self.assertIsNotNone(writer)
        return writer.flush(1.0)

    def _save_voice_settings(self, *, mode: str, hotkey_text: str) -> None:
        refreshed = config.load_config(self.app._config_path)
        refreshed["voice_program"] = dict(self.app._config["voice_program"])
        refreshed["voice_trigger_mode"] = mode
        refreshed["voice_hotkey"] = hotkey_text
        config.save_config(self.app._config_path, refreshed)

    def _set_voice_mapping(
        self,
        button_id: str,
        mode: key_mapping.VoiceTriggerMode,
    ) -> None:
        bindings = self.app._bindings["bindings"]
        for existing_button, raw_action in list(bindings.items()):
            try:
                action = key_mapping.ButtonAction.from_dict(raw_action)
            except (KeyError, TypeError, ValueError):
                continue
            if key_mapping.is_voice_action(action):
                bindings[existing_button] = key_mapping.ButtonAction(
                    key_mapping.ActionKind.DISABLED
                ).to_dict()
        bindings[button_id] = key_mapping.voice_action_for_trigger_mode(mode).to_dict()


class StartupIdentityLoggingTests(unittest.TestCase):
    def test_frozen_startup_logs_version_runtime_and_package_directory(self):
        logger = mock.Mock(spec=logging.Logger)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                package_dir = Path(tmp) / "RemoteMicRC003-localtest"
                executable = package_dir / "RemoteMicRC003.exe"
                with mock.patch.object(
                    logging_setup, "get_logger", return_value=logger
                ), mock.patch.object(
                    app_module.sys, "frozen", True, create=True
                ), mock.patch.object(
                    app_module.sys, "executable", str(executable)
                ):
                    bridge = _build_app(Path(tmp))
                    bridge._diagnostic_trace.close()
        finally:
            asyncio.set_event_loop(None)
            loop.close()

        logger.info.assert_any_call(
            "startup: app identity: version=%s runtime=%s package=%s",
            app_module.__version__,
            "frozen",
            package_dir.name,
        )


class LiveSettingsReloadTests(_AppWiringTestCase):
    def test_fresh_bridge_starts_tracing_and_honors_saved_switch_changes(self):
        trace = self.app._diagnostic_trace
        self.assertTrue(trace.enabled)
        for enabled in (False, True):
            settings = config.load_config(self.app._config_path)
            settings["diagnostic_trace_enabled"] = enabled
            config.save_config(self.app._config_path, settings)
            self.app._reload_settings_if_changed()
            self.assertIs(trace.enabled, enabled)

    def test_chromecast_attempt_claim_defers_provider_and_hotkey_reload(self):
        host = mock.Mock(_settings_claimed=True)
        self.app._chromecast_runtime.voice_host = host
        refreshed = config.load_config(self.app._config_path)
        refreshed["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_DOUBAO_IME}
            )
        )
        config.set_voice_hotkey_for_provider(
            refreshed,
            voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
            "ralt+space",
        )
        config.save_config(self.app._config_path, refreshed)

        worker = threading.Thread(target=self.app._reload_settings_if_changed)
        worker.start()
        worker.join(1.0)

        self.assertFalse(worker.is_alive())
        self.assertNotEqual(
            self.app._config["voice_program"]["provider"],
            voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
        )
        self.assertIsNotNone(self.app._pending_config)

        host._settings_claimed = False
        with self.app._voice_shortcut.lock:
            self.app._apply_pending_voice_settings_if_idle_locked()

        self.assertEqual(
            self.app._config["voice_program"]["provider"],
            voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
        )
        self.assertEqual(self.app._voice_shortcut.hotkey.serialize(), "ralt+space")

    def test_reload_never_applies_another_entity_settings(self):
        from ovb_rc003 import remote_selection
        original = {"schema": 1, "active": "a" * 64, "devices": [
            {"key": "a" * 64, "profile": "xiaomi-rc003"},
            {"key": "b" * 64, "profile": "chromecast-remote"}]}
        self.app._config[remote_selection.KEY] = original
        incoming = dict(self.app._config)
        incoming[remote_selection.KEY] = dict(original, active="b" * 64)
        config.save_config(self.app._config_path, incoming)
        old_mapping = self.app._bindings
        self.app._reload_settings_if_changed()
        self.assertEqual(remote_selection.active_key(self.app._config), "a" * 64)
        self.assertIs(self.app._bindings, old_mapping)
        self.assertIsNone(self.app._pending_config)

    def _use_manual_gesture_timers(self):
        timers = []

        def timer_factory(_delay, callback):
            timer = _ManualTimer(callback)
            timers.append(timer)
            return timer

        self.app._button_gestures._timer_factory = timer_factory
        return timers

    def _save_button_bindings(self, bindings):
        config.save_key_bindings(self.app._bindings_path, bindings)
        self.app._reload_settings_if_changed()

    def test_zero_voice_blank_shortcuts_construct_without_crashing(self):
        stored_config = config.default_config()
        stored_config["voice_hotkey"] = ""
        stored_config["voice_hotkeys"] = {"toggle": "", "hold": ""}
        config.save_config(self.app._config_path, stored_config)
        stored_bindings = config.default_key_bindings()
        stored_bindings["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ESCAPE
        ).to_dict()
        config.save_key_bindings(self.app._bindings_path, stored_bindings)

        reconstructed = _build_app(self.app._config_root)
        self.addCleanup(reconstructed._diagnostic_trace.close)

        self.assertEqual(reconstructed._config["voice_hotkey"], "ralt")
        self.assertEqual(reconstructed._configured_voice_buttons(), [])
        self.assertEqual(reconstructed._voice_shortcut.hotkey.serialize(), "ralt")

    def test_voice_mode_and_hotkey_reload_while_idle(self):
        self._save_voice_settings(mode="hold", hotkey_text="ctrl+l")

        self.app._reload_settings_if_changed()

        self.assertEqual(self.app._voice_shortcut.controller.trigger_mode, key_mapping.VoiceTriggerMode.HOLD)
        self.assertEqual(self.app._voice_shortcut.hotkey.serialize(), "ctrl+l")
        self.assertIsNone(self.app._pending_voice_settings)

    def test_doubao_provider_refresh_is_used_by_the_next_voice_action(self):
        refreshed = config.load_config(self.app._config_path)
        refreshed["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_DOUBAO_IME}
            )
        )
        config.set_voice_hotkey_for_provider(refreshed, "doubao_ime", "ralt")
        config.save_config(self.app._config_path, refreshed)
        control = mock.Mock()
        control.start.return_value = True
        control.prepare.return_value = object()
        control.dispatch_prepared.return_value = True
        control.stop.return_value = True
        self.app._voice_shortcut.doubao_control = control

        self.app._reload_settings_if_changed()
        delivered = self.app._voice_shortcut.apply(
            app_module.voice_controller.VoiceHostAction.KEY_DOWN
        )

        self.assertTrue(delivered)
        self.assertEqual(
            self.app._configured_voice_hotkey_backend(),
            app_module._VOICE_HOTKEY_BACKEND_DOUBAO,
        )
        control.start.assert_called_once_with(("ralt",))
        self.app._voice_shortcut.doubao_physicalizer.start.assert_called_once_with((0xA5,))
        self.assertTrue(
            self.app._voice_shortcut.apply(
                app_module.voice_controller.VoiceHostAction.KEY_UP
            )
        )
        self.app._voice_shortcut.doubao_physicalizer.expect_markers.assert_has_calls(
            [mock.call("down", 1), mock.call("up", 1)]
        )

    def test_physical_bindings_reload_updates_the_live_raw_input_listener(self):
        listener = mock.Mock()
        self.app._hid_listener = listener
        refreshed = config.load_key_bindings(self.app._bindings_path)
        refreshed["physical_bindings"] = {"keyboard:00ff:0070:0002": "back"}
        config.save_key_bindings(self.app._bindings_path, refreshed)

        self.app._reload_settings_if_changed()

        listener.set_physical_bindings.assert_called_once_with(
            {"keyboard:00ff:0070:0002": "back"}
        )

    def test_listener_start_cannot_overwrite_newer_physical_bindings(self):
        first_sync_started = threading.Event()
        allow_first_sync = threading.Event()
        second_sync_started = threading.Event()
        calls = []
        calls_lock = threading.Lock()

        class BlockingBindingsListener(_FakeRecoveringRawListener):
            def set_physical_bindings(self, bindings):
                payload = dict(bindings)
                with calls_lock:
                    call_index = len(calls)
                    calls.append(payload)
                if call_index == 0:
                    first_sync_started.set()
                    allow_first_sync.wait(1.0)
                else:
                    second_sync_started.set()
                self.physical_bindings = payload

        listener = BlockingBindingsListener()
        self.app._bindings["physical_bindings"] = {"hid:race": "up"}
        refreshed = config.load_key_bindings(self.app._bindings_path)
        refreshed["physical_bindings"] = {"hid:race": "down"}
        config.save_key_bindings(self.app._bindings_path, refreshed)
        errors = []

        def start_listener():
            try:
                self.app._start_hid_listener()
            except BaseException as exc:  # noqa: BLE001 - surfaced by assertion
                errors.append(exc)

        def reload_settings():
            try:
                self.app._reload_settings_if_changed()
            except BaseException as exc:  # noqa: BLE001 - surfaced by assertion
                errors.append(exc)

        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=["fake-path"],
        ), mock.patch.object(
            app_module.hid_identity,
            "select_single_device_path",
            return_value="fake-path",
        ), mock.patch.object(
            app_module.raw_input_windows,
            "RawInputButtonListener",
            return_value=listener,
        ):
            start_worker = threading.Thread(target=start_listener)
            start_worker.start()
            self.assertTrue(first_sync_started.wait(1.0))

            reload_worker = threading.Thread(target=reload_settings)
            reload_worker.start()
            second_sync_started.wait(0.1)
            allow_first_sync.set()
            start_worker.join(1.0)
            reload_worker.join(1.0)

        self.assertFalse(start_worker.is_alive())
        self.assertFalse(reload_worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(
            self.app._bindings["physical_bindings"],
            {"hid:race": "down"},
        )
        self.assertEqual(listener.physical_bindings, {"hid:race": "down"})
        self.assertEqual(calls[-1], {"hid:race": "down"})

    def test_deferred_physical_bindings_update_when_voice_becomes_idle(self):
        listener = mock.Mock()
        self.app._hid_listener = listener
        self.app._voice_shortcut.controller.on_mic_button_pressed()
        refreshed = config.load_key_bindings(self.app._bindings_path)
        refreshed["physical_bindings"] = {"hid:1234": "up"}
        config.save_key_bindings(self.app._bindings_path, refreshed)

        self.app._reload_settings_if_changed()
        listener.set_physical_bindings.assert_not_called()
        self.app._voice_shortcut.controller.on_mic_button_released()
        with self.app._voice_shortcut.lock:
            self.app._apply_pending_voice_settings_if_idle_locked()

        listener.set_physical_bindings.assert_called_once_with({"hid:1234": "up"})

    def test_audio_only_trigger_reloads_voice_settings_before_dispatch(self):
        self._set_voice_mapping("mic", key_mapping.VoiceTriggerMode.HOLD)
        self._save_voice_settings(mode="hold", hotkey_text="ctrl+l")
        delivered = []

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: delivered.append(tokens),
        ):
            self.app._on_control_event(AudioStarted(session_id=1))

        self.assertEqual(self.app._voice_shortcut.controller.trigger_mode, key_mapping.VoiceTriggerMode.HOLD)
        self.assertEqual(self.app._voice_shortcut.hotkey.serialize(), "ctrl+l")
        self.assertEqual(delivered, [("ctrl", "l")])

    def test_voice_settings_reload_is_deferred_until_active_hold_releases(self):
        self.app._voice_shortcut.controller.on_mic_button_pressed()
        self._save_voice_settings(mode="hold", hotkey_text="ctrl+l")

        self.app._reload_settings_if_changed()

        self.assertEqual(self.app._voice_shortcut.controller.trigger_mode, key_mapping.VoiceTriggerMode.HOLD)
        self.assertEqual(self.app._voice_shortcut.hotkey.serialize(), "ralt")
        self.assertIsNotNone(self.app._pending_voice_settings)

        self.app._voice_shortcut.controller.on_mic_button_released()
        with self.app._voice_shortcut.lock:
            self.app._apply_pending_voice_settings_if_idle_locked()

        self.assertEqual(self.app._voice_shortcut.controller.trigger_mode, key_mapping.VoiceTriggerMode.HOLD)
        self.assertEqual(self.app._voice_shortcut.hotkey.serialize(), "ctrl+l")
        self.assertIsNone(self.app._pending_voice_settings)

    def test_invalid_voice_settings_keep_the_last_valid_runtime_values(self):
        refreshed = config.load_config(self.app._config_path)
        refreshed["voice_hotkey"] = "ctrl"
        config.save_config(self.app._config_path, refreshed)

        self.app._reload_settings_if_changed()

        self.assertEqual(self.app._voice_shortcut.controller.trigger_mode, key_mapping.VoiceTriggerMode.HOLD)
        self.assertEqual(self.app._voice_shortcut.hotkey.serialize(), "ralt")
        self.assertIsNone(self.app._pending_voice_settings)

    def test_delayed_single_click_keeps_the_mapping_owned_at_first_press(self):
        timers = self._use_manual_gesture_timers()
        original = config.default_key_bindings()
        original["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ESCAPE
        ).to_dict()
        original["secondary_bindings"]["up"] = {
            "double_click": key_mapping.ButtonAction(
                key_mapping.ActionKind.RETURN
            ).to_dict()
        }
        self._save_button_bindings(original)

        self.app._on_button_event("up", True, event_source="hid")
        self.app._on_button_event("up", False, event_source="hid")
        changed = config.load_key_bindings(self.app._bindings_path)
        changed["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.MOUSE_LEFT_CLICK
        ).to_dict()
        self._save_button_bindings(changed)
        self.assertIsNotNone(self.app._pending_bindings)

        with mock.patch.object(win32_input, "send_escape") as old_action, mock.patch.object(
            win32_input, "send_mouse_button_click"
        ) as new_action:
            timers[0].fire()

        old_action.assert_called_once_with()
        new_action.assert_not_called()
        self.assertIsNone(self.app._pending_bindings)
        self.assertEqual(
            self.app._bindings["bindings"]["up"]["kind"],
            key_mapping.ActionKind.MOUSE_LEFT_CLICK.value,
        )

    def test_delayed_callback_reservation_blocks_a_concurrent_mapping_swap(self):
        timers = self._use_manual_gesture_timers()
        original = config.default_key_bindings()
        original["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ESCAPE
        ).to_dict()
        original["secondary_bindings"]["up"] = {
            "double_click": key_mapping.ButtonAction(
                key_mapping.ActionKind.RETURN
            ).to_dict()
        }
        self._save_button_bindings(original)
        self.app._on_button_event("up", True, event_source="hid")
        self.app._on_button_event("up", False, event_source="hid")

        changed = config.load_key_bindings(self.app._bindings_path)
        changed["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.MOUSE_LEFT_CLICK
        ).to_dict()
        config.save_key_bindings(self.app._bindings_path, changed)

        entered = threading.Event()
        release = threading.Event()
        original_trigger = self.app._button_gestures._on_trigger

        def blocking_trigger(button_id, trigger):
            entered.set()
            release.wait(1.0)
            original_trigger(button_id, trigger)

        self.app._button_gestures._on_trigger = blocking_trigger
        with mock.patch.object(win32_input, "send_escape") as old_action, mock.patch.object(
            win32_input, "send_mouse_button_click"
        ) as new_action:
            worker = threading.Thread(target=timers[0].fire)
            worker.start()
            self.assertTrue(entered.wait(1.0))

            self.app._reload_settings_if_changed()
            self.assertIsNotNone(self.app._pending_bindings)
            release.set()
            worker.join(1.0)

        self.assertFalse(worker.is_alive())
        old_action.assert_called_once_with()
        new_action.assert_not_called()
        self.assertIsNone(self.app._pending_bindings)

    def test_mapping_swap_serializes_with_a_new_physical_gesture(self):
        timers = self._use_manual_gesture_timers()
        original = config.default_key_bindings()
        original["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ESCAPE
        ).to_dict()
        original["secondary_bindings"]["up"] = {
            "double_click": key_mapping.ButtonAction(
                key_mapping.ActionKind.RETURN
            ).to_dict()
        }
        self._save_button_bindings(original)

        changed = config.load_key_bindings(self.app._bindings_path)
        changed["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.MOUSE_LEFT_CLICK
        ).to_dict()
        config.save_key_bindings(self.app._bindings_path, changed)

        original_reload = self.app._reload_settings_if_changed
        input_passed_reload = threading.Event()
        allow_input_dispatch = threading.Event()
        input_dispatching = threading.Event()
        reload_checked_idle = threading.Event()
        allow_mapping_swap = threading.Event()

        def routed_reload():
            if threading.current_thread().name == "mapping-input":
                input_passed_reload.set()
                allow_input_dispatch.wait(1.0)
                input_dispatching.set()
                return
            original_reload()

        original_idle = self.app._ordinary_button_mappings_idle

        def pause_after_idle_check():
            result = original_idle()
            reload_checked_idle.set()
            allow_mapping_swap.wait(1.0)
            return result

        with mock.patch.object(
            self.app, "_reload_settings_if_changed", side_effect=routed_reload
        ), mock.patch.object(
            self.app,
            "_ordinary_button_mappings_idle",
            side_effect=pause_after_idle_check,
        ):
            input_worker = threading.Thread(
                target=self.app._on_button_event,
                args=("up", True),
                kwargs={"event_source": "hid"},
                name="mapping-input",
            )
            input_worker.start()
            self.assertTrue(input_passed_reload.wait(1.0))

            reload_worker = threading.Thread(target=original_reload)
            reload_worker.start()
            self.assertTrue(reload_checked_idle.wait(1.0))
            allow_input_dispatch.set()
            self.assertTrue(input_dispatching.wait(1.0))
            self.assertTrue(input_worker.is_alive())

            allow_mapping_swap.set()
            reload_worker.join(1.0)
            input_worker.join(1.0)

        self.assertFalse(reload_worker.is_alive())
        self.assertFalse(input_worker.is_alive())
        self.app._on_button_event("up", False, event_source="hid")
        with mock.patch.object(win32_input, "send_mouse_button_click") as new_action:
            timers[0].fire()
        new_action.assert_called_once_with("left")

    def test_long_press_keeps_old_mapping_until_physical_release(self):
        timers = self._use_manual_gesture_timers()
        original = config.default_key_bindings()
        original["secondary_bindings"]["ok"] = {
            "long_press": key_mapping.ButtonAction(
                key_mapping.ActionKind.ESCAPE
            ).to_dict()
        }
        self._save_button_bindings(original)

        self.app._on_button_event("ok", True, event_source="hid")
        changed = config.load_key_bindings(self.app._bindings_path)
        changed["secondary_bindings"]["ok"]["long_press"] = (
            key_mapping.ButtonAction(
                key_mapping.ActionKind.MOUSE_LEFT_CLICK
            ).to_dict()
        )
        self._save_button_bindings(changed)

        with mock.patch.object(win32_input, "send_escape") as old_action, mock.patch.object(
            win32_input, "send_mouse_button_click"
        ) as new_action:
            timers[0].fire()
            self.assertIsNotNone(self.app._pending_bindings)
            self.app._on_button_event("ok", False, event_source="hid")

        old_action.assert_called_once_with()
        new_action.assert_not_called()
        self.assertIsNone(self.app._pending_bindings)

    def test_repeat_keeps_old_mapping_for_the_whole_hold(self):
        timers = self._use_manual_gesture_timers()
        original = config.default_key_bindings()
        self._save_button_bindings(original)

        with mock.patch.object(win32_input, "send_arrow_up") as old_action, mock.patch.object(
            win32_input, "send_key_combo_tap"
        ) as new_action:
            self.app._on_button_event("up", True, event_source="hid")
            changed = config.load_key_bindings(self.app._bindings_path)
            changed["bindings"]["up"] = {"kind": "mouse_wheel_up", "keys": []}
            self._save_button_bindings(changed)
            timers[0].fire()
            self.app._on_button_event("up", False, event_source="hid")

        self.assertEqual(old_action.call_count, 2)
        new_action.assert_not_called()
        self.assertIsNone(self.app._pending_bindings)

    def test_legacy_combo_change_never_creates_an_active_combo(self):
        original = config.default_key_bindings()
        original["combo_bindings"] = {
            "modifier": "tv",
            "bindings": {
                "up": key_mapping.ButtonAction(
                    key_mapping.ActionKind.ESCAPE
                ).to_dict()
            },
            "display_notes": {},
        }
        self._save_button_bindings(original)

        self.app._on_button_event("tv", True, event_source="hid")
        self.assertFalse(self.app._button_combos.has_active_combo())
        changed = config.load_key_bindings(self.app._bindings_path)
        changed["combo_bindings"]["bindings"]["up"] = (
            key_mapping.ButtonAction(
                key_mapping.ActionKind.MOUSE_LEFT_CLICK
            ).to_dict()
        )
        self._save_button_bindings(changed)

        with mock.patch.object(win32_input, "send_mouse_button_click") as combo_action:
            self.app._on_button_event("up", True, event_source="hid")
            self.app._on_button_event("up", False, event_source="hid")
            self.app._on_button_event("tv", False, event_source="hid")

        combo_action.assert_not_called()
        self.assertFalse(self.app._button_combos.has_active_combo())
        self.assertIsNone(self.app._pending_bindings)


class CandidateResolutionWiringTests(_AppWiringTestCase):
    def test_selected_duplicate_records_reach_session_only_after_unique_probe(self):
        selected_key = self.app._selected_remote_key
        records = [identity.RC003Candidate("MI RC", False, object(), selected_key)
                   for _ in range(2)]
        other = identity.RC003Candidate("MI RC", False, object(), "b" * 64)
        transport = app_module.ble_transport_winrt
        for outcomes, error in (((False, True), None),
                                ((False, False), transport.NoReachableCandidateError),
                                ((True, True), identity.AmbiguousCandidateError)):
            with self.subTest(outcomes=outcomes):
                session = mock.Mock(connect=mock.AsyncMock(), close=mock.AsyncMock())
                self.app._ble_session = None
                with mock.patch.object(transport, "discover_candidates",
                                       return_value=[other, *records]), mock.patch.object(
                    transport, "_candidate_has_voice_service_with_hard_timeout",
                    side_effect=outcomes,
                ) as probe, mock.patch.object(
                    transport, "RC003BleSession", return_value=session,
                ) as factory:
                    if error is None:
                        self._loop.run_until_complete(self.app._connect_once())
                        session.connect.assert_awaited_once_with(records[1])
                        factory.assert_called_once()
                        expected_state = bridge_runtime_status.BridgeConnectionState.CONNECTED
                    else:
                        with self.assertRaises(error):
                            self._loop.run_until_complete(self.app._connect_once())
                        factory.assert_not_called()
                        expected_state = bridge_runtime_status.BridgeConnectionState.RETRY_WAIT
                self.assertEqual([call.args[0] for call in probe.await_args_list], records)
                status = bridge_runtime_status.read_status(self.app._config_root)
                self.assertEqual(status.state, expected_state)

    def test_runtime_status_identifies_build_channels_recent_button_and_voice(self):
        self.app._runtime_raw_input_state = "ready"
        self.app._runtime_hid_tap_state = frida_compat.HidTapState.READY.value
        self.app._runtime_voice_key_physicalizer_state = "ready"
        with mock.patch.object(app_module.time, "time", return_value=123.0), mock.patch.object(
            app_module.time,
            "monotonic",
            return_value=10.0,
        ):
            self.app._record_runtime_button("hid")
        self.app._set_runtime_voice_active(True)
        self.app._publish_runtime_status(
            bridge_runtime_status.BridgeConnectionState.CONNECTED
        )

        status = bridge_runtime_status.read_status(self.app._config_root)

        self.assertEqual(status.app_version, app_module.__version__)
        self.assertTrue(status.runtime_id)
        self.assertEqual(status.raw_input_state, "ready")
        self.assertEqual(status.hid_tap_state, frida_compat.HidTapState.READY.value)
        self.assertEqual(status.voice_key_physicalizer_state, "ready")
        self.assertEqual(status.last_button_at, 123.0)
        self.assertEqual(status.last_button_source, "hid")
        self.assertTrue(status.voice_active)

    def test_runtime_status_cleanup_only_removes_the_current_process_file(self):
        other_pid = app_module.os.getpid() + 1
        bridge_runtime_status.publish_status(
            self.app._config_root,
            bridge_runtime_status.BridgeConnectionState.CONNECTED,
            pid=other_pid,
        )

        self.app.clear_runtime_status()

        self.assertEqual(
            bridge_runtime_status.read_status(self.app._config_root).pid,
            other_pid,
        )
        bridge_runtime_status.publish_status(
            self.app._config_root,
            bridge_runtime_status.BridgeConnectionState.CONNECTED,
            pid=app_module.os.getpid(),
        )
        self.app.clear_runtime_status()
        self.assertIsNone(bridge_runtime_status.read_status(self.app._config_root))

    def test_connect_once_uses_connectable_candidate_resolver(self):
        candidates = [object(), object()]
        chosen = object()
        resolver_calls = []
        connected = []

        async def discover(*, with_device_keys):
            self.assertTrue(with_device_keys)
            return candidates

        async def resolve(received, *, selected_key):
            self.assertEqual(selected_key, self.app._selected_remote_key)
            resolver_calls.append(received)
            return chosen

        class Session:
            def __init__(self, **_kwargs):
                pass

            async def connect(self, candidate):
                connected.append(candidate)

            async def close(self):
                pass

        with mock.patch.object(
            app_module.ble_transport_winrt, "discover_candidates", discover
        ), mock.patch.object(
            app_module.ble_transport_winrt,
            "select_connectable_candidate",
            resolve,
        ), mock.patch.object(
            app_module.ble_transport_winrt, "RC003BleSession", Session
        ), mock.patch.object(
            self.app, "_publish_runtime_status"
        ) as publish_status:
            self._loop.run_until_complete(self.app._connect_once())

        self.assertEqual(resolver_calls, [candidates])
        self.assertEqual(connected, [chosen])
        self.assertTrue(self.app._accept_ble_events)
        self.assertEqual(
            publish_status.call_args_list,
            [
                mock.call(
                    bridge_runtime_status.BridgeConnectionState.CONNECTING
                ),
                mock.call(bridge_runtime_status.BridgeConnectionState.CONNECTED),
            ],
        )

    def test_connect_once_logs_the_exact_safe_failure_stage(self):
        expected_stages = (
            "discover_candidates",
            "select_connectable_candidate",
            "create_ble_session",
            "connect_gatt",
        )
        for failed_stage in expected_stages:
            with self.subTest(failed_stage=failed_stage):
                logger = mock.Mock()
                self.app._logger = logger
                candidate = object()

                async def discover(*, with_device_keys):
                    if failed_stage == "discover_candidates":
                        raise ConnectionError("private device detail")
                    return [candidate]

                async def select(candidates, *, selected_key):
                    if failed_stage == "select_connectable_candidate":
                        raise ConnectionError("private device detail")
                    return candidates[0]

                class Session:
                    def __init__(inner_self, **_callbacks):
                        if failed_stage == "create_ble_session":
                            raise ConnectionError("private device detail")

                    async def connect(inner_self, _candidate):
                        if failed_stage == "connect_gatt":
                            raise ConnectionError("private device detail")

                with mock.patch.object(
                    app_module.ble_transport_winrt,
                    "discover_candidates",
                    discover,
                ), mock.patch.object(
                    app_module.ble_transport_winrt,
                    "select_connectable_candidate",
                    select,
                ), mock.patch.object(
                    app_module.ble_transport_winrt,
                    "RC003BleSession",
                    Session,
                ), mock.patch.object(
                    self.app,
                    "_publish_runtime_status",
                ) as publish_status, self.assertRaises(ConnectionError):
                    self._loop.run_until_complete(self.app._connect_once())

                logger.error.assert_called_once_with(
                    "startup: RC003 connection failed: stage=%s error_type=%s",
                    failed_stage,
                    "ConnectionError",
                )
                self.assertNotIn(
                    "private device detail",
                    " ".join(str(value) for value in logger.error.call_args.args),
                )
                self.assertEqual(
                    publish_status.call_args_list,
                    [
                        mock.call(
                            bridge_runtime_status.BridgeConnectionState.CONNECTING
                        ),
                        mock.call(
                            bridge_runtime_status.BridgeConnectionState.RETRY_WAIT
                        ),
                    ],
                )

    def test_optional_battery_setup_failure_does_not_fail_core_connection(self):
        candidate = object()

        async def discover(*, with_device_keys):
            self.assertTrue(with_device_keys)
            return [candidate]

        async def resolve(candidates, *, selected_key):
            return candidates[0]

        class Session:
            def __init__(inner_self, **_callbacks):
                pass

            async def connect(inner_self, selected):
                self.assertIs(selected, candidate)

            def start_battery_monitor(inner_self):
                raise OSError("private optional detail")

        logger = mock.Mock()
        self.app._logger = logger
        with mock.patch.object(
            app_module.ble_transport_winrt, "discover_candidates", discover
        ), mock.patch.object(
            app_module.ble_transport_winrt,
            "select_connectable_candidate",
            resolve,
        ), mock.patch.object(
            app_module.ble_transport_winrt, "RC003BleSession", Session
        ), mock.patch.object(
            self.app, "_publish_runtime_status"
        ) as publish_status:
            self._loop.run_until_complete(self.app._connect_once())

        self.assertEqual(
            publish_status.call_args_list[-1],
            mock.call(bridge_runtime_status.BridgeConnectionState.CONNECTED),
        )
        logger.warning.assert_called_once_with(
            "optional RC003 battery monitor start failed: error_type=%s",
            "OSError",
        )

    def test_disconnect_waits_for_device_but_protocol_error_waits_to_retry(self):
        reconnects = []
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)
        with mock.patch.object(self.app, "_publish_runtime_status") as publish_status:
            self.app._on_disconnected()
            self.app._on_session_error(RuntimeError("simulated protocol error"))

        waiting = bridge_runtime_status.BridgeConnectionState.WAITING_FOR_DEVICE
        retry_wait = bridge_runtime_status.BridgeConnectionState.RETRY_WAIT
        self.assertEqual(
            publish_status.call_args_list,
            [mock.call(waiting), mock.call(retry_wait)],
        )
        self.assertEqual(reconnects, [True, True])

    def test_late_battery_is_rejected_after_disconnect_or_session_error(self):
        states = bridge_runtime_status.BridgeConnectionState
        self.app._supervisor.request_reconnect = mock.Mock()
        self.app._accept_ble_events = True
        for callback in (
            self.app._on_disconnected,
            lambda: self.app._on_session_error(RuntimeError("test")),
        ):
            self.app._publish_runtime_status(states.CONNECTED)
            self.app._on_battery_level(59)
            self.assertEqual(self.app._runtime_battery_level, 59)
            callback()
            self.app._on_battery_level(58)
            self.assertIsNone(self.app._runtime_battery_level)
            self.assertIsNone(
                bridge_runtime_status.read_status(self.app._config_root).battery_level
            )

    def test_previous_ble_session_callbacks_are_rejected_after_reconnect(self):
        sessions = []

        async def discover(*, with_device_keys):
            return [object()]

        async def resolve(candidates, *, selected_key):
            return candidates[0]

        class Session:
            def __init__(self, **callbacks):
                self.callbacks = callbacks
                sessions.append(self)

            async def connect(self, _candidate):
                pass

            async def close(self):
                pass

        with mock.patch.object(
            app_module.ble_transport_winrt, "discover_candidates", discover
        ), mock.patch.object(
            app_module.ble_transport_winrt,
            "select_connectable_candidate",
            resolve,
        ), mock.patch.object(
            app_module.ble_transport_winrt, "RC003BleSession", Session
        ):
            self._loop.run_until_complete(self.app._connect_once())
            self.app._accept_ble_events = False
            self._loop.run_until_complete(self.app._connect_once())

        reconnects = []
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)
        self.app._voice_pcm_forwarding_enabled = True
        with mock.patch.object(
            self.app, "_handle_mic_button_pressed"
        ) as pressed, mock.patch.object(
            self.app._voice_audio, "ensure_writer", return_value=False
        ) as ensure_writer:
            sessions[0].callbacks["on_disconnected"]()
            sessions[0].callbacks["on_error"](RuntimeError("stale"))
            sessions[0].callbacks["on_control_event"](MicButtonPressed())
            sessions[0].callbacks["on_pcm_frame"]([1, 2, 3])
            sessions[0].callbacks["on_battery_level"](91)

        self.assertEqual(reconnects, [])
        pressed.assert_not_called()
        ensure_writer.assert_not_called()
        self.assertIsNone(self.app._runtime_battery_level)

        sessions[1].callbacks["on_battery_level"](47)
        self.assertEqual(self.app._runtime_battery_level, 47)
        sessions[1].callbacks["on_disconnected"]()
        self.assertEqual(reconnects, [True])
        self.assertIsNone(self.app._runtime_battery_level)


class DiagnosticVoiceWiringTests(_AppWiringTestCase):
    def setUp(self):
        super().setUp()
        self.app._diagnostic_trace.set_enabled(True)
        self.app._supervisor.request_reconnect = mock.Mock()
        focus = mock.patch.object(
            app_module.voice_interaction_diagnostics_windows,
            "capture_focus_snapshot",
            return_value=app_module.voice_interaction_diagnostics_windows.FocusSnapshot(
                supported=False
            ),
        )
        focus.start()
        self.addCleanup(focus.stop)

    def tearDown(self):
        self.app._diagnostic_trace.close()
        super().tearDown()

    def _read_trace(self):
        trace = self.app._diagnostic_trace
        trace.close()
        return [
            json.loads(line)
            for line in trace.path.read_text(encoding="utf-8").splitlines()
        ]

    def _configure_provider(self, provider, tokens):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": provider}
            )
        )
        self.app._voice_shortcut.hotkey = app_module.hotkey.HotkeySpec.parse("+".join(tokens))
        control = mock.Mock(
            current_generation=1, cleanup_pending=False, completion_pending=False
        )
        control.start.return_value = True
        control.prepare.return_value = object()
        control.dispatch_prepared.return_value = True
        control.stop.return_value = True
        if provider == "wetype":
            self.app._voice_shortcut.wetype_control = control
        else:
            self.app._voice_shortcut.doubao_control = control
        return control

    def _assert_provider_roundtrip(self, provider, tokens):
        control = self._configure_provider(provider, tokens)
        self.app._on_control_event(AudioStarted(session_id=87))
        attempt = None
        if provider == "doubao_ime":
            attempt = self._wait_for_doubao_attempt()
        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.app._on_control_event(AudioStopped())

        if provider == "doubao_ime":
            self.assertTrue(attempt.settled.wait(1.0))
            control.prepare.assert_called_once_with(
                tokens,
                cancelled=mock.ANY,
                cancel_event=mock.ANY,
            )
            control.dispatch_prepared.assert_called_once_with(
                control.prepare.return_value,
                cancelled=mock.ANY,
            )
            control.start.assert_not_called()
        else:
            control.start.assert_called_once_with(tokens)
        control.stop.assert_called_once_with()
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertIsNone(self.app._voice_shortcut.pending_tokens)
        self.app._supervisor.request_reconnect.assert_not_called()
        records = self._read_trace()
        started = next(r for r in records if r["event"] == "attempt_started")
        finished = next(r for r in records if r["event"] == "attempt_finished")
        self.assertEqual(started["attempt_id"], finished["attempt_id"])
        for event in ("voice_hotkey_requested", "voice_hotkey_result"):
            edges = [r for r in records if r["event"] == event]
            self.assertEqual([r["action"] for r in edges], ["key_down", "key_up"])
            self.assertEqual(
                {r["attempt_id"] for r in edges}, {started["attempt_id"]}
            )
        results = [r for r in records if r["event"] == "voice_hotkey_result"]
        self.assertTrue(all(r["delivered"] for r in results))
        self.assertEqual(sum(r["event"] == "hotkey_sent" for r in records), 1)

    def test_enabled_trace_preserves_wetype_start_and_stop(self):
        self._assert_provider_roundtrip("wetype", WETYPE_VOICE_TOKENS)

    def test_enabled_trace_preserves_doubao_start_and_stop(self):
        self._assert_provider_roundtrip("doubao_ime", DEFAULT_VOICE_TOKENS)

    def test_enabled_trace_preserves_failed_delivery_handling(self):
        for provider in ("wetype", "doubao_ime"):
            with self.subTest(provider=provider):
                control = self._configure_provider(provider, DEFAULT_VOICE_TOKENS)
                control.start.return_value = False
                control.dispatch_prepared.return_value = False
                if provider == "doubao_ime":
                    with self.app._voice_shortcut.lock:
                        self.assertTrue(
                            self.app._begin_voice_mic_gesture(
                                "test", physical_down=True
                            )
                        )
                accepted = self.app._handle_mic_button_pressed()
                if provider == "doubao_ime":
                    self.assertTrue(accepted)
                    self._wait_for_doubao_attempt()
                    control.prepare.assert_called_once_with(
                        DEFAULT_VOICE_TOKENS,
                        cancelled=mock.ANY,
                        cancel_event=mock.ANY,
                    )
                    control.dispatch_prepared.assert_called_once_with(
                        control.prepare.return_value,
                        cancelled=mock.ANY,
                    )
                    control.start.assert_not_called()
                else:
                    self.assertFalse(accepted)
                    control.start.assert_called_once_with(DEFAULT_VOICE_TOKENS)
                control.stop.assert_not_called()
                self.assertFalse(self.app._voice_shortcut.controller.active)
                self.assertIsNone(self.app._voice_attempt_id)
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        records = self._read_trace()
        self.assertFalse(any(r["event"] == "hotkey_sent" for r in records))
        results = [r for r in records if r["event"] == "voice_hotkey_result"]
        self.assertEqual([r["delivered"] for r in results], [False, False])
        self.assertEqual(sum(r["event"] == "attempt_finished" for r in records), 2)

    def test_enabled_trace_preserves_marked_hotkey_start_and_stop(self):
        with mock.patch.object(
            win32_input, "send_voice_key_combo_down"
        ) as down, mock.patch.object(win32_input, "send_voice_key_combo_up") as up:
            self.app._on_control_event(AudioStarted(session_id=1))
            self.app._on_control_event(AudioStopped())
        down.assert_called_once_with(DEFAULT_VOICE_TOKENS)
        up.assert_called_once_with(DEFAULT_VOICE_TOKENS)
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.app._supervisor.request_reconnect.assert_not_called()

    def test_control_events_keep_trace_session_and_atvv_session_separate(self):
        trace_session = self.app._diagnostic_trace.session_id
        with mock.patch.object(
            self.app, "_handle_key_detection_mic_event", return_value=(True, False)
        ):
            for session_id in (0, 87, None):
                self.app._on_control_event(AudioStarted(session_id=session_id, reason=0))
            self.app._on_control_event(AudioStopped(reason=0))
        records = self._read_trace()
        self.assertEqual({r["session_id"] for r in records}, {trace_session})
        for event, expected in (
            ("voice_control_event", [0, 87, -1, -1]),
            ("audio_started", [0, 87, -1]),
        ):
            events = [r for r in records if r["event"] == event]
            self.assertEqual([r["atvv_session_id"] for r in events], expected)
            self.assertEqual({r["reason"] for r in events}, {0})


class DoubaoAsyncStartupTests(_AppWiringTestCase):
    def test_production_capture_watch_checks_promptly_and_keeps_verified_pid(self):
        from ovb_rc003.voice_playback_session_windows import CaptureSession
        reader_path = "ovb_rc003.chromecast_host_activity.read_doubao_capture_for_pid"
        with mock.patch(reader_path, side_effect=[(), (), (CaptureSession("endpoint", "capture", 123, 1),)]) as reader:
            watch = self.production_doubao_capture_watch_factory(123)
            watch.begin()
            watch.poll(1)
            self.assertIsNone(watch.identity)
            watch.poll(1.06)
            self.assertEqual(watch.status, "tracking")
            self.assertEqual(reader.call_args_list, [mock.call(123)] * 3)

    def _cold_process(self):
        physicalizer = self.app._voice_shortcut.doubao_physicalizer
        physicalizer.status = "unavailable"
        physicalizer.error = "ImeService.exe is not running"
        return physicalizer

    def test_cold_process_appearing_later_dispatches_once_in_same_attempt(self):
        physicalizer = self._cold_process()
        physicalizer.start.side_effect = [False, False, True]

        attempt, control = self._start_ready_attempt()

        self.assertEqual(physicalizer.start.call_count, 3)
        control.prepare.assert_called_once()
        control.dispatch_prepared.assert_called_once()
        self.assertEqual(attempt.outcome, "active")

    def test_release_during_process_wait_never_dispatches_late(self):
        self._configure_doubao()
        first_check = threading.Event()
        physicalizer = self._cold_process()
        physicalizer.start.side_effect = lambda *_: first_check.set() or False
        control = mock.Mock(current_generation=1, cleanup_pending=False)
        control.prepare.return_value = object()
        self.app._voice_shortcut.doubao_control = control
        self._begin_gesture()
        self.assertTrue(first_check.wait(1.0))

        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.app._release_hold_voice_on_physical_release_locked(
                "test release while process is starting"
            )
        attempt = self._wait_for_doubao_attempt()

        self.assertEqual(attempt.outcome, "cancelled_before_dispatch")
        control.dispatch_prepared.assert_not_called()
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_missing_process_stops_at_deadline_without_dispatch(self):
        self._configure_doubao()
        physicalizer = self._cold_process()
        physicalizer.start.return_value = False
        control = mock.Mock(current_generation=1, cleanup_pending=False)
        control.prepare.return_value = object()
        self.app._voice_shortcut.doubao_control = control
        with mock.patch.object(app_module, "_DOUBAO_PROCESS_READY_TIMEOUT_SECONDS", .08):
            self._begin_gesture()
            attempt = self._wait_for_doubao_attempt()

        self.assertEqual(attempt.outcome, "physicalizer_failed")
        self.assertGreaterEqual(physicalizer.start.call_count, 1)
        control.dispatch_prepared.assert_not_called()
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)

    def test_non_process_failures_are_not_retried(self):
        physicalizer = self.app._voice_shortcut.doubao_physicalizer
        physicalizer.start.return_value = False
        for status, error in (("unsupported_version", "unsupported"),
                              ("unavailable", "Python frida package is not installed"),
                              ("cleanup_required", "retained resources")):
            with self.subTest(status=status, error=error):
                physicalizer.start.reset_mock()
                physicalizer.status, physicalizer.error = status, error
                self.assertFalse(self.app._prepare_doubao_voice_physicalizer(
                    ("ralt",), cancel_event=threading.Event()
                ))
                physicalizer.start.assert_called_once()

    def test_synchronous_caller_does_not_wait_for_missing_process(self):
        physicalizer = self._cold_process()
        physicalizer.start.return_value = False
        self.assertFalse(self.app._prepare_doubao_voice_physicalizer(("ralt",)))
        physicalizer.start.assert_called_once()

    def _configure_doubao(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_DOUBAO_IME}
            )
        )
        self.app._voice_shortcut.hotkey = app_module.hotkey.HotkeySpec.parse("ralt")

    def _begin_gesture(self):
        with self.app._voice_shortcut.lock:
            self.assertTrue(
                self.app._begin_voice_mic_gesture("hid_tap", physical_down=True)
            )
            self.assertTrue(
                self.app._handle_mic_button_pressed(send_device_open=False)
            )

    def _start_ready_attempt(self, control=None):
        self._configure_doubao()
        control = control or mock.Mock(current_generation=1, cleanup_pending=False)
        control.prepare.return_value = object()
        control.dispatch_prepared.return_value = True
        control.stop.return_value = True
        self.app._voice_shortcut.doubao_control = control
        self._begin_gesture()
        attempt = self._wait_for_doubao_attempt()
        self.assertEqual(attempt.outcome, "active")
        return attempt, control

    def test_native_doubao_keyboard_starts_and_releases_without_legacy_dispatch(self):
        self._configure_doubao()
        target = object()
        press_keys, release_keys = mock.Mock(), mock.Mock()
        control = app_module.wetype_control_windows.DoubaoVoiceControl(
            press_keys=press_keys, release_keys=release_keys,
        )

        def prepare_profile(_activate, *, cancel_event):
            operation = app_module.wetype_control_windows._StaOperation(cancel_event)
            operation.input_target = target
            operation.set_result(True, False)
            operation.mark_settled()
            return operation

        self.app._voice_shortcut.doubao_control = control
        keyboard = mock.Mock(
            sent=True, identity=("endpoint", "capture", 1), start_deadline=time.monotonic() + 8,
        )
        keyboard.confirm.return_value = True
        keyboard.healthy.return_value = True
        finishing, allow_finish = threading.Event(), threading.Event()
        def finish():
            finishing.set()
            return allow_finish.wait(2)
        keyboard.finish.side_effect = finish
        keyboard.keys_released.return_value = True
        native = app_module.doubao_voice_keyboard
        with mock.patch.object(native, "installed_service", return_value="ImeService.exe"), \
             mock.patch.object(native.focus, "current_target", return_value=target), \
             mock.patch.object(control, "_doubao_start_sta", side_effect=prepare_profile), \
             mock.patch.object(native, "Session", return_value=keyboard) as start:
            for audio_stop_first in (False, True):
                allow_finish.clear()
                finishing.clear()
                self._begin_gesture()
                attempt = self._wait_for_doubao_attempt()
                self.assertEqual(attempt.outcome, "active")
                self.assertFalse(attempt.cancelled())
                self.assertFalse(control.cleanup_pending)
                self.assertTrue(self.app._voice_pcm_forwarding_enabled)
                self.app._voice_audio_stream_active = True
                try:
                    if audio_stop_first:
                        self.app._on_control_event(AudioStopped())
                    else:
                        with self.app._voice_shortcut.lock:
                            self.assertTrue(self.app._release_hold_voice_on_physical_release_locked("test"))
                    self.assertTrue(finishing.wait(1))
                    self.assertEqual(self.app._current_voice_runtime_state(), "finishing")
                finally:
                    allow_finish.set()
                self.assertTrue(attempt.settled.wait(2))
                self.assertIsNone(attempt.resource("keyboard"))
                self.assertEqual(self.app._current_voice_runtime_state(), "audio_empty")
                if not audio_stop_first:
                    self.app._on_control_event(AudioStopped())
                self.app._finish_voice_mic_gesture()
        self.assertEqual(
            start.call_args_list,
            [mock.call(target, "hold", host=self.app._doubao_keyboard_host)] * 2,
        )
        self.assertEqual(keyboard.finish.call_count, 2)
        press_keys.assert_not_called()
        release_keys.assert_not_called()
        self.app._voice_shortcut.doubao_physicalizer.start.assert_not_called()

    def test_release_during_prepare_cancels_without_dispatch_or_mic_open(self):
        self._configure_doubao()
        prepare_started = threading.Event()
        release_prepare = threading.Event()
        control = mock.Mock(current_generation=1, cleanup_pending=False)

        def prepare(_tokens, *, cancelled, cancel_event=None):
            prepare_started.set()
            release_prepare.wait(1.0)
            return None if cancelled() else object()

        control.prepare.side_effect = prepare
        control.stop.return_value = True
        self.app._voice_shortcut.doubao_control = control

        self._begin_gesture()
        self.assertTrue(prepare_started.wait(1.0))
        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test release during prepare"
                )
            )
        release_prepare.set()
        attempt = self._wait_for_doubao_attempt()

        self.assertEqual(attempt.outcome, "cancelled_before_dispatch")
        control.dispatch_prepared.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)

    def test_only_pcm_arriving_after_host_ready_is_forwarded(self):
        self._configure_doubao()
        host_ready = threading.Event()
        dispatched = threading.Event()
        prepared = object()
        control = mock.Mock(current_generation=9, cleanup_pending=False)
        control.prepare.return_value = prepared
        control.dispatch_prepared.side_effect = lambda *_args, **_kwargs: (
            dispatched.set() or True
        )
        control.stop.return_value = True
        self.app._voice_shortcut.doubao_control = control

        class ControlledCapture:
            identity = None
            status = "waiting"

            def begin(inner_self):
                return None

            def poll(inner_self, _now):
                if host_ready.is_set():
                    inner_self.identity = "attempt-capture"
                    inner_self.status = "tracking"
                return False

        self.app._doubao_capture_watch_factory = ControlledCapture
        self._begin_gesture()
        self.assertTrue(dispatched.wait(1.0))

        self.app._ble_session.audio_arrival_watermark = 7
        self.app._on_pcm_frame([5], _arrival_sequence=5)
        host_ready.set()
        attempt = self._wait_for_doubao_attempt()
        self.assertEqual(attempt.outcome, "active")
        self.assertTrue(self.app._voice_shortcut.controller.active)

        self.app._on_pcm_frame([6], _arrival_sequence=6)
        self.app._on_pcm_frame([8], _arrival_sequence=8)
        self.assertTrue(self._flush_playback().completed)
        self.assertEqual(self.app._voice_audio.sink.write_calls, [(8,)])

        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test release after ready"
                )
            )

    def test_release_while_waiting_for_host_stops_without_publishing_audio(self):
        self._configure_doubao()
        dispatched = threading.Event()
        control = mock.Mock(current_generation=4, cleanup_pending=True)
        control.prepare.return_value = object()
        control.dispatch_prepared.side_effect = lambda *_args, **_kwargs: (
            dispatched.set() or True
        )
        control.stop.return_value = True
        self.app._voice_shortcut.doubao_control = control

        class WaitingCapture:
            identity = None
            status = "waiting"

            def begin(inner_self):
                return None

            def poll(inner_self, _now):
                return False

        self.app._doubao_capture_watch_factory = WaitingCapture
        self._begin_gesture()
        self.assertTrue(dispatched.wait(1.0))

        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test release waiting for host"
                )
            )
        attempt = self._wait_for_doubao_attempt()

        self.assertEqual(attempt.outcome, "cancelled_waiting_host")
        control.stop.assert_called_once_with()

    def test_audio_stop_first_reaches_terminal_runtime_and_diagnostic_state(self):
        attempt, control = self._start_ready_attempt()
        self.app._voice_audio_stream_active = True

        self.app._on_control_event(AudioStopped())

        self.assertTrue(attempt.settled.wait(1.0))
        with self.app._runtime_status_lock:
            state = self.app._runtime_voice_state
        self.assertEqual(state, bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY)
        self.assertIsNone(self.app._voice_attempt_id)
        control.stop.assert_called_once_with()

    def test_physical_release_first_reaches_terminal_runtime_state(self):
        attempt, control = self._start_ready_attempt()

        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test physical release first"
                )
            )

        self.assertTrue(attempt.settled.wait(1.0))
        with self.app._runtime_status_lock:
            state = self.app._runtime_voice_state
        self.assertEqual(state, bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY)
        self.assertIsNone(self.app._voice_attempt_id)
        control.stop.assert_called_once_with()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)

    def test_target_detach_after_ready_discards_pcm_and_releases_once(self):
        attempt, control = self._start_ready_attempt()
        self.app._voice_shortcut.doubao_physicalizer.is_active_generation.return_value = False

        self.app._on_pcm_frame([9], _arrival_sequence=1)

        self.assertTrue(attempt.settled.wait(1.0))
        self.assertEqual(self.app._voice_audio.sink.write_calls, [])
        self.assertFalse(self.app._voice_shortcut.controller.active)
        control.stop.assert_called_once_with()
        control.dispatch_prepared.assert_called_once()

    def test_physical_release_returns_while_flush_runs_in_cleanup_worker(self):
        attempt, control = self._start_ready_attempt()
        old_writer = self.app._voice_audio.writer
        self.assertIsNotNone(old_writer)
        self.assertTrue(old_writer.flush(1.0).completed)
        self.assertTrue(old_writer.stop(1.0))

        flush_entered = threading.Event()
        allow_flush = threading.Event()

        class BlockingWriter:
            def flush(inner_self, *_args):
                flush_entered.set()
                allow_flush.wait(1.0)
                return app_module.audio_playback_worker.PlaybackFlushResult(True)

            def stop(inner_self, *_args):
                return True

        self.app._voice_audio.writer = BlockingWriter()
        callback_done = threading.Event()

        def release_callback():
            with self.app._voice_shortcut.lock:
                self.app._voice_mic_gesture_hid_released = True
                self.assertTrue(
                    self.app._release_hold_voice_on_physical_release_locked(
                        "test nonblocking release"
                    )
                )
            callback_done.set()

        callback = threading.Thread(target=release_callback)
        callback.start()
        self.assertTrue(flush_entered.wait(1.0))
        self.assertTrue(callback_done.wait(0.2))
        allow_flush.set()
        callback.join(1.0)

        self.assertTrue(attempt.settled.wait(1.0))
        control.stop.assert_called_once_with()

    def test_connection_cleanup_does_not_compete_with_async_doubao_owner(self):
        attempt, control = self._start_ready_attempt()
        old_writer = self.app._voice_audio.writer
        self.assertIsNotNone(old_writer)
        self.assertTrue(old_writer.flush(1.0).completed)
        self.assertTrue(old_writer.stop(1.0))

        flush_entered = threading.Event()
        allow_flush = threading.Event()
        writer_stop_calls = []

        class BlockingWriter:
            def flush(inner_self, *_args):
                flush_entered.set()
                allow_flush.wait(1.0)
                return app_module.audio_playback_worker.PlaybackFlushResult(True)

            def stop(inner_self, *_args):
                writer_stop_calls.append(True)
                return True

        self.app._voice_audio.writer = BlockingWriter()
        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test cleanup owner race"
                )
            )
        self.assertTrue(flush_entered.wait(1.0))

        with mock.patch.object(
            app_module,
            "_DOUBAO_ATTEMPT_JOIN_TIMEOUT_SECONDS",
            0.01,
        ):
            with self.assertRaises(app_module.CleanupIncompleteError):
                _run(self.app._cleanup_once())

        self.assertEqual(control.stop.call_count, 0)
        self.assertEqual(writer_stop_calls, [])
        allow_flush.set()
        self.assertTrue(attempt.settled.wait(1.0))
        control.stop.assert_called_once_with()

        _run(self.app._cleanup_once())
        self.assertEqual(control.stop.call_count, 1)
        self.assertEqual(writer_stop_calls, [True])

    def test_watchdog_and_connection_cleanup_share_one_doubao_release_owner(self):
        stop_entered = threading.Event()
        allow_stop = threading.Event()
        control = mock.Mock(current_generation=11, cleanup_pending=True)

        def stop():
            stop_entered.set()
            allow_stop.wait(1.0)
            return True

        control.stop.side_effect = stop
        attempt, control = self._start_ready_attempt(control)
        token = object()
        self.app._voice_hold_watchdog_token = token
        self.app._voice_hold_watchdog_timer = mock.Mock()

        callback_done = threading.Event()
        callback = threading.Thread(
            target=lambda: (
                self.app._voice_hold_watchdog_expired(token),
                callback_done.set(),
            )
        )
        callback.start()
        self.assertTrue(stop_entered.wait(1.0))
        self.assertTrue(callback_done.wait(0.2))

        with mock.patch.object(
            app_module,
            "_DOUBAO_ATTEMPT_JOIN_TIMEOUT_SECONDS",
            0.01,
        ):
            with self.assertRaises(app_module.CleanupIncompleteError):
                _run(self.app._cleanup_once())

        self.assertEqual(control.stop.call_count, 1)
        allow_stop.set()
        callback.join(1.0)
        self.assertTrue(attempt.settled.wait(1.0))
        self.assertEqual(control.stop.call_count, 1)

    def test_flush_exception_still_releases_owned_doubao_hotkey(self):
        attempt, control = self._start_ready_attempt()
        old_writer = self.app._voice_audio.writer
        self.assertIsNotNone(old_writer)
        self.assertTrue(old_writer.flush(1.0).completed)
        self.assertTrue(old_writer.stop(1.0))

        class RaisingWriter:
            def flush(inner_self, *_args):
                raise RuntimeError("test flush failure")

        self.app._voice_audio.writer = RaisingWriter()
        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test independent cleanup"
                )
            )

        deadline = time.monotonic() + 1.0
        while attempt.cleanup_worker_running:
            if time.monotonic() >= deadline:
                self.fail("Doubao cleanup worker did not finish")
            time.sleep(0.01)
        control.stop.assert_called_once_with()
        self.assertEqual(attempt.cleanup_debt_snapshot(), frozenset({"playback"}))
        self.app._voice_audio.writer = None
        self.assertTrue(attempt.resolve_cleanup_debt("playback"))
        self.assertTrue(attempt.settled.is_set())

    def test_failed_key_up_retries_without_a_second_key_down(self):
        control = mock.Mock(current_generation=1, cleanup_pending=False)
        control.stop.side_effect = [False, True]
        attempt, control = self._start_ready_attempt(control)
        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test retry release"
                )
            )

        # The worker publishes the failure and timer before releasing cleanup ownership.
        deadline = time.monotonic() + 1.0
        while attempt.cleanup_worker_running:
            if time.monotonic() >= deadline:
                self.fail("first Doubao cleanup worker did not finish")
            time.sleep(0.01)
        self.assertFalse(attempt.settled.is_set())
        control.stop.assert_called_once_with()
        with self.app._runtime_status_lock:
            self.assertEqual(self.app._runtime_voice_state, bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED)
        self.assertEqual(len(self._voice_hotkey_release_timers), 1)
        self._voice_hotkey_release_timers[0].fire()

        self.assertTrue(attempt.settled.wait(1.0))
        with self.app._runtime_status_lock:
            state = self.app._runtime_voice_state
        self.assertEqual(state, bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY)
        self.assertIsNone(self.app._voice_attempt_id)
        self.assertEqual(control.stop.call_count, 2)
        control.dispatch_prepared.assert_called_once()

    def test_failed_private_endpoint_close_is_recovered_by_connection_cleanup(self):
        self._configure_doubao()
        self.app._voice_audio.sink = None

        class FailingOpenSink:
            def __init__(inner_self):
                inner_self.close_calls = 0
                inner_self.owned_before_open = False

            def open(inner_self):
                attempt = self.app._doubao_session.current
                inner_self.owned_before_open = (
                    attempt is not None
                    and attempt.resource("endpoint") is inner_self
                )
                raise app_module.audio_output.AudioOutputUnavailableError(
                    "test open failure"
                )

            def close(inner_self):
                inner_self.close_calls += 1
                if inner_self.close_calls == 1:
                    raise RuntimeError("test close failure")

        sink = FailingOpenSink()
        self.app._create_private_doubao_playback = mock.Mock(return_value=sink)
        self._begin_gesture()
        attempt = self._wait_for_doubao_attempt()

        self.assertTrue(sink.owned_before_open)
        self.assertEqual(attempt.cleanup_debt_snapshot(), frozenset({"endpoint"}))
        self.assertIs(self.app._voice_audio.sink, sink)
        with mock.patch.object(
            app_module,
            "_DOUBAO_ATTEMPT_JOIN_TIMEOUT_SECONDS",
            0.01,
        ):
            _run(self.app._cleanup_once())

        self.assertTrue(attempt.settled.is_set())
        self.assertEqual(sink.close_calls, 2)
        self.assertIsNone(self.app._voice_audio.sink)

    def test_writer_start_failure_retains_endpoint_until_close_recovers(self):
        self._configure_doubao()
        self.app._voice_audio.sink = None
        control = mock.Mock(current_generation=4, cleanup_pending=False)
        control.prepare.return_value = object()
        control.dispatch_prepared.return_value = True
        control.stop.return_value = True
        self.app._voice_shortcut.doubao_control = control

        class WriterFailureSink:
            def __init__(inner_self):
                inner_self.close_calls = 0
                inner_self.ready = True

            def open(inner_self):
                return None

            def close(inner_self):
                inner_self.close_calls += 1
                if inner_self.close_calls == 1:
                    raise RuntimeError("test close failure")

        sink = WriterFailureSink()
        self.app._create_private_doubao_playback = mock.Mock(return_value=sink)
        self.app._voice_audio.ensure_writer = mock.Mock(return_value=False)
        self._begin_gesture()
        attempt = self._wait_for_doubao_attempt()

        self.assertEqual(attempt.outcome, "playback_writer_failed")
        self.assertIs(attempt.resource("endpoint"), sink)
        self.assertTrue(attempt.has_cleanup_debt("endpoint"))
        self.assertIs(self.app._voice_audio.sink, sink)

        _run(self.app._cleanup_once())

        self.assertTrue(attempt.settled.is_set())
        self.assertEqual(sink.close_calls, 2)
        self.assertIsNone(self.app._voice_audio.sink)

    def test_retry_can_resolve_hotkey_before_delayed_endpoint_finalization(self):
        self._configure_doubao()
        self.app._voice_audio.sink = None
        dispatched = threading.Event()
        close_entered = threading.Event()
        allow_close = threading.Event()
        stop_count = 0
        control = mock.Mock(current_generation=3, cleanup_pending=True)
        control.prepare.return_value = object()
        control.dispatch_prepared.side_effect = lambda *_args, **_kwargs: (
            dispatched.set() or True
        )

        def stop():
            nonlocal stop_count
            stop_count += 1
            return stop_count > 1

        control.stop.side_effect = stop
        self.app._voice_shortcut.doubao_control = control

        class DelayedCloseSink:
            ready = True

            def open(inner_self):
                return None

            def close(inner_self):
                close_entered.set()
                allow_close.wait(1.0)

        sink = DelayedCloseSink()
        self.app._create_private_doubao_playback = mock.Mock(return_value=sink)

        class WaitingCapture:
            identity = None
            status = "waiting"

            def begin(inner_self):
                return None

            def poll(inner_self, _now):
                return False

        self.app._doubao_capture_watch_factory = WaitingCapture
        self._begin_gesture()
        self.assertTrue(dispatched.wait(1.0))
        with self.app._voice_shortcut.lock:
            self.app._voice_mic_gesture_hid_released = True
            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test cancel before host ready"
                )
            )

        self.assertTrue(close_entered.wait(1.0))
        deadline = time.monotonic() + 1.0
        while not self._voice_hotkey_release_timers:
            if time.monotonic() >= deadline:
                self.fail("key-up retry was not scheduled")
            time.sleep(0.01)
        attempt = self.app._doubao_session.current
        self.assertTrue(attempt.has_cleanup_debt("hotkey"))
        self._voice_hotkey_release_timers[-1].fire()
        self.assertEqual(stop_count, 2)
        self.assertFalse(attempt.has_cleanup_debt("hotkey"))
        self.assertFalse(attempt.worker_done.is_set())

        allow_close.set()
        self.assertTrue(attempt.settled.wait(1.0))
        self.assertTrue(attempt.cleanup_complete)
        control.dispatch_prepared.assert_called_once()
class HostHotkeyFailureSuppressesMicOpenTests(_AppWiringTestCase):
    def test_empty_managed_xiaomi_shortcut_does_not_open_audio_or_invent_a_key(self):
        for provider in ("wetype", "sogou"):
            with self.subTest(provider=provider), mock.patch.object(self.app._voice_audio, "open") as output:
                self.app._config["voice_program"] = {"provider": provider}
                config.set_voice_hotkey_for_provider(self.app._config, provider, "")
                self.assertFalse(self.app._handle_mic_button_pressed())
                output.assert_not_called()
                self.assertFalse(self.app._voice_shortcut.controller.active)
                self.assertEqual(self.app._runtime_voice_state, "shortcut_missing")
                self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_failed_voice_start_has_one_complete_diagnostic_attempt(self):
        trace = mock.Mock()
        trace.current_gesture.return_value = "gesture-1"
        trace.current_context.return_value = {
            "gesture_id": "gesture-1",
            "attempt_id": "attempt-1",
        }
        trace.begin_attempt.return_value = "attempt-1"
        self.app._diagnostic_trace = trace
        self.app._accept_input_events = False

        self.assertFalse(self.app._handle_mic_button_pressed())

        trace.begin_attempt.assert_called_once()
        trace.end_attempt.assert_called_once_with(
            "attempt-1",
            "failed_before_send",
            host_ui="unknown",
            text_state="unknown",
            reason="input_unavailable",
        )
        self.assertIsNone(self.app._voice_attempt_id)

    def test_focus_trace_keeps_unconfirmed_voice_ui_explicitly_unknown(self):
        trace = mock.Mock()
        trace.current_context.return_value = {
            "gesture_id": "gesture-2",
            "attempt_id": "attempt-2",
        }
        self.app._diagnostic_trace = trace
        before = app_module.voice_interaction_diagnostics_windows.FocusSnapshot(
            supported=True,
            foreground_pid=100,
            foreground_class="ChatWnd",
            focus_handle=200,
            focus_class="Edit",
            text_length=3,
        )
        after = replace(before, text_length=8)
        with mock.patch.object(
            app_module.voice_interaction_diagnostics_windows,
            "capture_focus_snapshot",
            side_effect=[before, after],
        ):
            self.app._capture_voice_focus_before()
            observation = self.app._log_voice_submission_observation()

        self.assertEqual(observation.text_delta, 5)
        focus_events = [
            call
            for call in trace.emit.call_args_list
            if call.args[0]
            in {"voice_focus_snapshot", "voice_submission_observation"}
        ]
        self.assertEqual(len(focus_events), 2)
        self.assertEqual(focus_events[0].kwargs["voice_ui"], "unknown")
        self.assertEqual(focus_events[1].kwargs["voice_ui"], "unknown")
        self.assertEqual(focus_events[1].kwargs["text_delta"], 5)

    """Hold-to-talk must fail closed and never leave a host key held."""

    @unittest.skipIf(
        sys.platform == "win32",
        "only exercises the off-Windows input-backend gate",
    )
    def test_hotkey_unavailable_off_windows_suppresses_mic_open(self):
        self.app._handle_mic_button_pressed()

        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)

    def test_hotkey_partial_delivery_suppresses_mic_open(self):
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=OSError("simulated partial SendInput delivery"),
        ):
            self.app._handle_mic_button_pressed()

        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)

    def test_incomplete_hotkey_rollback_is_retained_for_a_later_safety_release(self):
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=win32_input.InputCleanupIncompleteError(
                "simulated stuck modifier"
            ),
        ):
            self.app._handle_mic_button_pressed()

        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertEqual(self.app._voice_shortcut.pending_tokens, DEFAULT_VOICE_TOKENS)

    def test_voice_hotkey_release_debt_keeps_only_one_retry_timer(self):
        self.app._voice_shortcut.pending_tokens = DEFAULT_VOICE_TOKENS

        with self.app._voice_shortcut.lock:
            self.app._voice_shortcut.schedule_release_retry()
            self.app._voice_shortcut.schedule_release_retry()

        self.assertEqual(len(self._voice_hotkey_release_timers), 1)
        self.assertIs(
            self.app._voice_shortcut.retry_timer,
            self._voice_hotkey_release_timers[0],
        )

    def test_voice_hotkey_release_retry_uses_bounded_backoff(self):
        self.app._voice_shortcut.pending_tokens = DEFAULT_VOICE_TOKENS
        self.app._voice_shortcut.pending_backend = (
            app_module._VOICE_HOTKEY_BACKEND_MARKED
        )

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=OSError("simulated key-up failure"),
        ) as send_up:
            with self.app._voice_shortcut.lock:
                self.app._voice_shortcut.schedule_release_retry()
            self._voice_hotkey_release_timers[0].fire()
            self._voice_hotkey_release_timers[1].fire()

        initial = app_module._VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS
        self.assertEqual(
            [timer.delay for timer in self._voice_hotkey_release_timers],
            [initial, initial * 2.0, initial * 4.0],
        )
        self.assertEqual(send_up.call_count, 2)
        self.assertEqual(self.app._voice_shortcut.pending_tokens, DEFAULT_VOICE_TOKENS)

    def test_successful_voice_hotkey_release_retry_clears_all_debt(self):
        self.app._voice_shortcut.pending_tokens = DEFAULT_VOICE_TOKENS
        self.app._voice_shortcut.pending_backend = (
            app_module._VOICE_HOTKEY_BACKEND_MARKED
        )
        with self.app._voice_shortcut.lock:
            self.app._voice_shortcut.schedule_release_retry()

        with mock.patch.object(win32_input, "send_voice_key_combo_up") as send_up:
            self._voice_hotkey_release_timers[0].fire()

        send_up.assert_called_once_with(DEFAULT_VOICE_TOKENS)
        self.assertIsNone(self.app._voice_shortcut.pending_tokens)
        self.assertIsNone(self.app._voice_shortcut.pending_backend)
        self.assertIsNone(self.app._voice_shortcut.retry_timer)
        self.assertEqual(
            self.app._voice_shortcut.retry_delay,
            app_module._VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS,
        )

    def test_new_voice_session_releases_previous_hotkey_debt_first(self):
        previous_tokens = ("lctrl",)
        self.app._voice_shortcut.pending_tokens = previous_tokens
        self.app._voice_shortcut.pending_backend = (
            app_module._VOICE_HOTKEY_BACKEND_MARKED
        )
        calls = []

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ):
            self.assertTrue(self.app._handle_mic_button_pressed())

        self.assertEqual(
            calls,
            [("up", previous_tokens), ("down", DEFAULT_VOICE_TOKENS)],
        )
        self.assertEqual(self.app._ble_session.mic_open_calls, 1)

    def test_safety_release_uses_the_original_shortcut_after_settings_change(self):
        self.app._voice_shortcut.pending_tokens = ("ralt",)
        self.app._voice_shortcut.hotkey = app_module.hotkey.HotkeySpec.parse("lctrl+l")
        calls = []

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(tokens),
        ):
            self.assertTrue(self.app._voice_shortcut.release_pending())

        self.assertEqual(calls, [("ralt",)])

    def test_playback_mute_guard_is_wetype_only_and_uses_open_sink_identity(self):
        self.assertEqual(
            self.app._voice_shortcut.wetype_control._prepare_playback_mute_guard,
            self.app._prepare_wetype_playback_mute_guard,
        )
        self.assertIsNone(self.app._voice_shortcut.doubao_control._prepare_playback_mute_guard)
        with mock.patch.object(
            app_module.voice_playback_session_windows, "prepare_playback_mute_guard"
        ) as prepare:
            self.app._voice_audio.sink = None
            self.assertIsNone(self.app._prepare_wetype_playback_mute_guard())
            self.app._voice_audio.sink = mock.Mock(ready=False, endpoint_name="not-open")
            self.assertIsNone(self.app._prepare_wetype_playback_mute_guard())
            prepare.assert_not_called()
            self.app._voice_audio.sink = mock.Mock(ready=True, endpoint_name="opened-endpoint")
            self.app._config["output_endpoint_name"] = "different-config"
            self.assertIs(self.app._prepare_wetype_playback_mute_guard(), prepare.return_value)
            prepare.assert_called_once_with("opened-endpoint")

    def test_wetype_provider_uses_configured_control_for_start_and_stop(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        self.app._voice_shortcut.hotkey = app_module.hotkey.HotkeySpec.parse(
            "+".join(WETYPE_VOICE_TOKENS)
        )
        wetype_control = mock.Mock()
        wetype_control.start.return_value = True
        wetype_control.stop.return_value = True
        self.app._voice_shortcut.wetype_control = wetype_control
        with mock.patch.object(
            win32_input, "send_voice_key_combo_down"
        ) as marked_down, mock.patch.object(
            win32_input, "send_voice_key_combo_up"
        ) as marked_up:
            self.assertTrue(
                self.app._voice_shortcut.apply(
                    app_module.voice_controller.VoiceHostAction.KEY_DOWN
                )
            )
            self.assertTrue(
                self.app._voice_shortcut.apply(
                    app_module.voice_controller.VoiceHostAction.KEY_UP
                )
            )

        wetype_control.start.assert_called_once_with(WETYPE_VOICE_TOKENS)
        wetype_control.stop.assert_called_once_with()
        marked_down.assert_not_called()
        marked_up.assert_not_called()
        self.assertIsNone(self.app._voice_shortcut.pending_tokens)

    def test_wetype_fast_confirmation_uses_registered_generation(self):
        from ovb_rc003.voice_playback_session_windows import CaptureSession
        self.app._config["voice_program"] = voice_program_manager.normalize_voice_program_settings(
            {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE})
        control = self.app._voice_shortcut.wetype_control
        workers = []
        def spawn(**kwargs):
            worker = threading.Thread(**kwargs)
            workers.append(worker)
            return worker
        schedule = control._schedule_confirmation
        def confirm_before_return(observation):
            schedule(observation)
            for worker in workers:
                worker.join(1)
                self.assertFalse(worker.is_alive())
        with (
            mock.patch.object(control, "_activate_profile", return_value=True),
            mock.patch.object(control, "_run_sta", side_effect=lambda callback: callback()),
            mock.patch.object(control, "_press_keys"),
            mock.patch.object(control, "_release_keys"),
            mock.patch.object(control, "_prepare_playback_mute_guard", None),
            mock.patch.object(control, "_capture_reader", side_effect=[(), (CaptureSession("mic", "new", 42, 1),)]),
            mock.patch.object(control, "_wait_for_cancel", return_value=False),
            mock.patch.object(control, "_thread_factory", spawn),
            mock.patch.object(control, "_schedule_confirmation", side_effect=confirm_before_return),
        ):
            self.assertTrue(self.app._voice_shortcut.apply(app_module.voice_controller.VoiceHostAction.KEY_DOWN))
            self.assertTrue(self.app._voice_shortcut.runtime_mic_confirmed)
            self.assertEqual(self.app._voice_shortcut.runtime_generation, control.current_generation)
            self.assertTrue(self.app._voice_shortcut.apply(app_module.voice_controller.VoiceHostAction.KEY_UP))
            self.assertFalse(control.cleanup_pending)

    def test_doubao_provider_activates_its_profile_control_for_start_and_stop(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_DOUBAO_IME}
            )
        )
        doubao_control = mock.Mock()
        doubao_control.start.return_value = True
        doubao_control.stop.return_value = True
        self.app._voice_shortcut.doubao_control = doubao_control
        with mock.patch.object(
            win32_input, "send_voice_key_combo_down"
        ) as direct_down, mock.patch.object(
            win32_input, "send_voice_key_combo_up"
        ) as direct_up, mock.patch.object(
            self.app._voice_shortcut.wetype_control, "start"
        ) as wetype_start:
            self.assertTrue(
                self.app._voice_shortcut.apply(
                    app_module.voice_controller.VoiceHostAction.KEY_DOWN
                )
            )
            self.assertTrue(
                self.app._voice_shortcut.apply(
                    app_module.voice_controller.VoiceHostAction.KEY_UP
                )
            )

        doubao_control.start.assert_called_once_with(DEFAULT_VOICE_TOKENS)
        doubao_control.stop.assert_called_once_with()
        self.app._voice_shortcut.doubao_physicalizer.start.assert_called_once_with((0xA5,))
        wetype_start.assert_not_called()
        direct_down.assert_not_called()
        direct_up.assert_not_called()
        self.assertIsNone(self.app._voice_shortcut.pending_tokens)

    def test_doubao_physicalizer_failure_suppresses_shortcut_and_mic_open(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_DOUBAO_IME}
            )
        )
        doubao_control = mock.Mock()
        self.app._voice_shortcut.doubao_control = doubao_control
        self.app._voice_shortcut.doubao_physicalizer.start.return_value = False
        self.app._voice_shortcut.doubao_physicalizer.status = "unsupported_version"
        self.app._voice_shortcut.doubao_physicalizer.error = "unsupported"

        self.assertTrue(self.app._handle_mic_button_pressed())
        attempt = self._wait_for_doubao_attempt()
        self.assertEqual(attempt.outcome, "physicalizer_failed")

        doubao_control.start.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)
        self.assertIsNone(self.app._voice_shortcut.pending_tokens)
        self.assertIsNone(self.app._voice_shortcut.active_backend)

    def test_doubao_right_alt_mapping_still_requires_the_physicalizer(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_DOUBAO_IME}
            )
        )
        self.app._voice_key_physicalizer_ready = False
        action = self.app._primary_button_action("mic")

        self.assertFalse(self.app._prepare_voice_mapping_locked("mic", action))

    def test_wetype_shortcut_start_failure_suppresses_mic_open(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        self.app._voice_shortcut.wetype_control = mock.Mock()
        self.app._voice_shortcut.wetype_control.start.return_value = False

        self.app._handle_mic_button_pressed()

        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)
        status = bridge_runtime_status.read_status(self.app._config_root)
        self.assertIsNotNone(status)
        self.assertEqual(
            status.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED,
        )
        self.assertEqual(status.voice_runtime_provider, "wetype")
        self.assertFalse(status.voice_active)

    def test_wetype_incomplete_start_tracks_the_configured_cleanup_keys(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        self.app._voice_shortcut.hotkey = app_module.hotkey.HotkeySpec.parse(
            "+".join(WETYPE_VOICE_TOKENS)
        )
        wetype_control = mock.Mock()
        wetype_control.start.return_value = False
        wetype_control.current_generation = 4
        wetype_control.cleanup_pending = True
        self.app._voice_shortcut.wetype_control = wetype_control

        self.app._handle_mic_button_pressed()

        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertEqual(
            self.app._voice_shortcut.pending_tokens,
            WETYPE_VOICE_TOKENS,
        )
        self.assertEqual(
            self.app._voice_shortcut.pending_backend,
            app_module._VOICE_HOTKEY_BACKEND_WETYPE,
        )

    def test_wetype_success_records_nonzero_pcm_and_clean_stop(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        wetype_control = mock.Mock()
        wetype_control.start.return_value = True
        wetype_control.stop.return_value = True
        wetype_control.current_generation = 7
        wetype_control.cleanup_pending = False
        wetype_control.completion_pending = False
        self.app._voice_shortcut.wetype_control = wetype_control

        self.app._handle_mic_button_pressed()
        active = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            active.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
        )
        self.assertTrue(active.voice_active)

        self.app._voice_shortcut.on_confirmation(7, True)
        confirmed = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            confirmed.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_MIC_CONFIRMED,
        )

        self.app._voice_audio.stats.add([100, -100])
        self.app._voice_audio_stream_active = True
        self.app._on_control_event(AudioStopped())

        finished = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            finished.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_SUCCESS,
        )
        self.assertEqual(finished.voice_runtime_provider, "wetype")
        self.assertFalse(finished.voice_active)

    def test_wetype_confirmation_failure_preserves_audio_and_hold_until_release(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        wetype_control = mock.Mock()
        wetype_control.start.return_value = True
        wetype_control.stop.return_value = True
        wetype_control.current_generation = 7
        wetype_control.cleanup_pending = False
        wetype_control.completion_pending = False
        self.app._voice_shortcut.wetype_control = wetype_control
        self.app._supervisor.request_reconnect = mock.Mock()

        self.assertTrue(self.app._handle_mic_button_pressed())
        self.app._voice_shortcut.on_confirmation(7, False)

        failed = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            failed.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
        )
        self.assertTrue(failed.voice_active)
        self.assertTrue(self.app._voice_pcm_forwarding_enabled)
        self.assertEqual(self.app._ble_session.mic_close_calls, 0)
        wetype_control.stop.assert_not_called()
        self.app._supervisor.request_reconnect.assert_not_called()

    def test_wetype_unknown_capture_exports_truthful_status_without_retry_or_failure(self):
        import json
        import zipfile
        from ovb_rc003 import log_export, diagnostic_trace
        self.app._config["voice_program"] = voice_program_manager.normalize_voice_program_settings(
            {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE})
        trace = self.app._diagnostic_trace
        from contextlib import closing
        with closing(trace):
            self.assertTrue(trace.enabled)
            control = self.app._voice_shortcut.wetype_control
            workers = []
            polled = threading.Event()
            reads = 0
            def read_capture():
                nonlocal reads
                reads += 1
                if reads > 1:
                    polled.set()
                return ()
            def spawn(**kwargs):
                thread = threading.Thread(**kwargs)
                workers.append(thread)
                return thread
            with (
                mock.patch.object(control, "_run_sta", return_value=True),
                mock.patch.object(control, "_press_keys") as down,
                mock.patch.object(control, "_release_keys") as up,
                mock.patch.object(control, "_capture_reader", side_effect=read_capture),
                mock.patch.object(control, "_prepare_playback_mute_guard", None),
                mock.patch.object(control, "_thread_factory", spawn),
            ):
                self.assertTrue(self.app._handle_mic_button_pressed())
                self.assertTrue(polled.wait(1))
                self.assertTrue(workers[0].is_alive())
                down.assert_called_once()
                up.assert_not_called()
                self.app._voice_audio.stats.add([100, -100])
                self.app._voice_audio_stream_active = True
                self.app._on_control_event(AudioStopped())
                up.assert_called_once()
                for worker in workers:
                    worker.join(1)
                    self.assertFalse(worker.is_alive())
            state = bridge_runtime_status.read_status(self.app._config_root)
            self.assertEqual(state.voice_runtime_state, bridge_runtime_status.VOICE_RUNTIME_HOST_UNCONFIRMED)
            self.assertFalse(state.voice_active)
            trace.flush()
            destination = self.app._config_root / "hold-observation.zip"
            result = log_export.export_logs(destination, root=self.app._config_root)
            self.assertFalse(result.incomplete)
            with zipfile.ZipFile(destination) as archive:
                self.assertIsNone(archive.testzip())
                records = [json.loads(line) for line in archive.read("diagnostic-trace.jsonl").decode("utf-8").splitlines()]
                self.assertIn("Voice runtime unconfirmed:", archive.read("app.log").decode("utf-8"))
            observed = [r for r in records if r["event"] == "voice_host_confirmation"]
            self.assertEqual(observed, [])
            unknown = [r for r in records if r.get("state") == "host_unconfirmed"]
            self.assertTrue(unknown)
            self.assertFalse(any(diagnostic_trace._FaultReport.failed(r) for r in unknown))
            self.assertFalse(any(r["event"] in {"voice_hotkey_retry", "voice_host_recovery"} for r in records))

    def test_wetype_async_cleanup_failure_is_written_back_and_retried(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        wetype_control = mock.Mock()
        wetype_control.start.return_value = True
        wetype_control.stop.return_value = True
        wetype_control.current_generation = 9
        wetype_control.cleanup_pending = False
        wetype_control.completion_pending = True
        self.app._voice_shortcut.wetype_control = wetype_control
        self.app._supervisor.request_reconnect = mock.Mock()

        self.app._handle_mic_button_pressed()
        self.app._voice_audio.stats.add([100, -100])
        self.app._voice_audio_stream_active = True
        self.app._on_control_event(AudioStopped())
        self.app._voice_shortcut.on_cleanup(9, False)

        failed = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            failed.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED,
        )
        self.assertEqual(
            self.app._voice_shortcut.pending_backend,
            app_module._VOICE_HOTKEY_BACKEND_WETYPE,
        )
        self.app._supervisor.request_reconnect.assert_called_once_with()

        wetype_control.stop.return_value = False
        self.app._handle_mic_button_pressed()
        self.assertEqual(self.app._ble_session.mic_open_calls, 1)
        self.assertEqual(wetype_control.start.call_count, 1)
        self.assertEqual(wetype_control.stop.call_count, 2)
        retry_failed = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            retry_failed.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED,
        )

    def test_stale_wetype_completion_cannot_overwrite_a_new_session(self):
        self.app._voice_shortcut.runtime_generation = 12
        self.app._set_runtime_voice_result(
            bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
            provider="wetype",
        )
        self.app._supervisor.request_reconnect = mock.Mock()

        self.app._voice_shortcut.on_cleanup(11, False)

        status = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            status.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
        )
        self.assertIsNone(self.app._voice_shortcut.pending_tokens)
        self.app._supervisor.request_reconnect.assert_not_called()

    def test_wetype_mapping_does_not_require_a_keyboard_shortcut_backend(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        action = self.app._primary_button_action("mic")
        with mock.patch.object(
            win32_input,
            "can_begin_tracked_hold",
            side_effect=AssertionError("WeType must not inspect keyboard tracking"),
        ):
            self.assertTrue(self.app._prepare_voice_mapping_locked("mic", action))

    def test_successful_hold_down_is_owned_until_matching_key_up(self):
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ):
            self.assertTrue(
                self.app._voice_shortcut.apply(
                    app_module.voice_controller.VoiceHostAction.KEY_DOWN
                )
            )
            self.assertEqual(
                self.app._voice_shortcut.pending_tokens,
                DEFAULT_VOICE_TOKENS,
            )
            self.assertTrue(
                self.app._voice_shortcut.apply(
                    app_module.voice_controller.VoiceHostAction.KEY_UP
                )
            )

        self.assertEqual(
            calls,
            [("down", DEFAULT_VOICE_TOKENS), ("up", DEFAULT_VOICE_TOKENS)],
        )
        self.assertIsNone(self.app._voice_shortcut.pending_tokens)

    def test_wetype_physical_release_finishes_shortcut_without_waiting_for_audio_stop(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        wetype_control = mock.Mock()
        wetype_control.start.return_value = True
        wetype_control.stop.return_value = True
        self.app._voice_shortcut.wetype_control = wetype_control

        with mock.patch.object(win32_input, "send_voice_key_combo_down") as marked_down:
            self.app._handle_mic_button_pressed()
            self.app._voice_audio_stream_active = True
            self.assertTrue(self.app._voice_pcm_forwarding_enabled)

            self.assertTrue(
                self.app._release_hold_voice_on_physical_release_locked(
                    "test physical release"
                )
            )

            self.assertFalse(self.app._voice_shortcut.controller.active)
            self.assertFalse(self.app._voice_pcm_forwarding_enabled)
            wetype_control.start.assert_called_once_with(DEFAULT_VOICE_TOKENS)
            wetype_control.stop.assert_called_once_with()
            marked_down.assert_not_called()

            self.app._on_control_event(AudioStopped())

        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)
        wetype_control.stop.assert_called_once_with()

    def test_non_wetype_providers_keep_the_marked_voice_backend(self):
        providers = (
            voice_program_manager.VOICE_PROGRAM_NONE,
            voice_program_manager.VOICE_PROGRAM_SOGOU,
            voice_program_manager.VOICE_PROGRAM_CUSTOM,
        )
        for provider in providers:
            with self.subTest(provider=provider):
                self.app._config["voice_program"] = (
                    voice_program_manager.normalize_voice_program_settings(
                        {"provider": provider}
                    )
                )
                self.app._voice_shortcut.active_backend = None
                with mock.patch.object(
                    win32_input, "send_voice_key_combo_down"
                ) as marked_down, mock.patch.object(
                    self.app._voice_shortcut.wetype_control, "start"
                ) as wetype_start:
                    self.assertTrue(
                        self.app._voice_shortcut.apply(
                            app_module.voice_controller.VoiceHostAction.KEY_DOWN
                        )
                    )

                marked_down.assert_called_once_with(DEFAULT_VOICE_TOKENS)
                wetype_start.assert_not_called()

    def test_wetype_failed_stop_keeps_the_session_backend_for_retry(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        wetype_control = mock.Mock()
        wetype_control.start.return_value = True
        wetype_control.stop.side_effect = [False, True]
        self.app._voice_shortcut.wetype_control = wetype_control
        self.assertTrue(
            self.app._voice_shortcut.apply(
                app_module.voice_controller.VoiceHostAction.KEY_DOWN
            )
        )

        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_SOGOU}
            )
        )
        self.assertFalse(
            self.app._voice_shortcut.apply(
                app_module.voice_controller.VoiceHostAction.KEY_UP
            )
        )
        self.assertEqual(
            self.app._voice_shortcut.active_backend,
            app_module._VOICE_HOTKEY_BACKEND_WETYPE,
        )
        self.assertTrue(
            self.app._voice_shortcut.apply(
                app_module.voice_controller.VoiceHostAction.KEY_UP
            )
        )
        self.assertEqual(wetype_control.stop.call_count, 2)
        self.assertIsNone(self.app._voice_shortcut.active_backend)

    def test_hotkey_success_sends_mic_open(self):
        with mock.patch.object(win32_input, "send_voice_key_combo_down"):
            self.app._handle_mic_button_pressed()

        self.assertEqual(self.app._ble_session.mic_open_calls, 1)
        self.assertTrue(self.app._voice_shortcut.controller.active)

    def test_sogou_process_is_confirmed_before_hotkey_and_mic_open(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_SOGOU}
            )
        )
        calls = []

        def wait_for_process(*, timeout):
            calls.append(("wait", timeout))
            return True

        def send_mic_open():
            calls.append(("mic_open", None))
            self.app._ble_session.mic_open_calls += 1

        self.app._ble_session.send_mic_open_threadsafe = send_mic_open
        with mock.patch.object(
            voice_program_manager,
            "wait_for_sogou_voice_process",
            side_effect=wait_for_process,
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ):
            self.assertTrue(self.app._handle_mic_button_pressed())

        self.assertEqual(
            calls,
            [
                ("wait", 0.6),
                ("down", DEFAULT_VOICE_TOKENS),
                ("mic_open", None),
            ],
        )

    def test_sogou_process_failure_suppresses_hotkey_and_mic_open(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_SOGOU}
            )
        )
        with mock.patch.object(
            voice_program_manager,
            "wait_for_sogou_voice_process",
            return_value=False,
        ) as wait_for_process, mock.patch.object(
            win32_input, "send_voice_key_combo_down"
        ) as send_down:
            self.assertFalse(self.app._handle_mic_button_pressed())

        wait_for_process.assert_called_once_with(timeout=0.6)
        send_down.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)
        status = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            status.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED,
        )

    def test_failed_audio_start_rolls_back_the_entire_stream_state(self):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_SOGOU}
            )
        )
        with mock.patch.object(
            voice_program_manager,
            "wait_for_sogou_voice_process",
            return_value=False,
        ):
            self.app._on_control_event(AudioStarted(session_id=1))

        self.assertFalse(self.app._voice_audio_stream_active)
        self.assertTrue(self.app._voice_audio_stop_processed)
        self.assertFalse(self.app._voice_audio_start_fallback_pending)
        self.assertFalse(self.app._voice_raw_input_trigger_pending)
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)
        self.assertFalse(self.app._voice_mic_gesture_active)
        status = bridge_runtime_status.read_status(self.app._config_root)
        self.assertFalse(status.voice_active)
        self.assertEqual(
            status.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_HOST_START_FAILED,
        )

    def test_audio_start_waits_for_real_pcm_before_reporting_receive(self):
        with mock.patch.object(win32_input, "send_voice_key_combo_down"):
            self.app._on_control_event(AudioStarted(session_id=1))

        waiting = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            waiting.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_ACTIVE,
        )

        self.app._voice_audio.write_frame(self.app._voice_audio.sink, [100, -100])

        receiving = bridge_runtime_status.read_status(self.app._config_root)
        self.assertEqual(
            receiving.voice_runtime_state,
            bridge_runtime_status.VOICE_RUNTIME_RECEIVING_AUDIO,
        )

    def test_voice_hold_watchdog_forces_key_up_and_reconnect(self):
        timers = []
        reconnects = []
        calls = []
        self.app._voice_hold_watchdog_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback)) or timers[-1]
        )
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ):
            self.app._handle_mic_button_pressed()
            timers[0].fire()

        self.assertEqual(
            calls,
            [("down", DEFAULT_VOICE_TOKENS), ("up", DEFAULT_VOICE_TOKENS)],
        )
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertEqual(self.app._ble_session.mic_open_calls, 1)
        self.assertEqual(self.app._ble_session.mic_close_calls, 1)
        self.assertEqual(reconnects, [True])

    def test_stale_voice_hold_watchdog_cannot_release_a_new_session(self):
        timers = []
        calls = []
        self.app._voice_hold_watchdog_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback)) or timers[-1]
        )

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ):
            self.app._handle_mic_button_pressed()
            first_callback = timers[0].callback
            with self.app._voice_shortcut.lock:
                self.assertTrue(
                    self.app._release_hold_voice_on_physical_release_locked(
                        "test first release"
                    )
                )
            self.app._handle_mic_button_pressed()
            first_callback()

        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.assertEqual(
            calls,
            [
                ("down", DEFAULT_VOICE_TOKENS),
                ("up", DEFAULT_VOICE_TOKENS),
                ("down", DEFAULT_VOICE_TOKENS),
            ],
        )

    def test_watchdog_start_failure_immediately_releases_the_host_key(self):
        reconnects = []
        calls = []
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)

        class FailingTimer:
            def start(self):
                raise RuntimeError("simulated timer start failure")

            def cancel(self):
                pass

        self.app._voice_hold_watchdog_timer_factory = (
            lambda _delay, _callback: FailingTimer()
        )

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ):
            self.app._handle_mic_button_pressed()

        self.assertEqual(
            calls,
            [("down", DEFAULT_VOICE_TOKENS), ("up", DEFAULT_VOICE_TOKENS)],
        )
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertEqual(self.app._ble_session.mic_close_calls, 1)
        self.assertEqual(reconnects, [True])

    def test_raw_input_press_runs_before_matching_atvv_events(self):
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ):
            self.app._on_button_event("mic", True, event_source="hid")
            self.app._on_control_event(AudioStarted(session_id=1))
            self.app._on_control_event(MicButtonPressed())
            self.app._on_button_event("mic", False, event_source="hid")
            self.app._on_control_event(AudioStopped())

        self.assertEqual(
            calls,
            [("down", DEFAULT_VOICE_TOKENS), ("up", DEFAULT_VOICE_TOKENS)],
        )
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertFalse(self.app._voice_shortcut.controller.active)

    def test_audio_start_uses_configured_hotkey_without_waiting_for_f5(self):
        self._save_voice_settings(mode="hold", hotkey_text="ralt")
        self.app._reload_settings_if_changed()
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(tokens),
        ):
            self.app._on_control_event(AudioStarted(session_id=1))

        self.assertEqual(calls, [("ralt",)])
        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_audio_start_can_fallback_without_a_physical_key_edge(self):
        self._save_voice_settings(mode="hold", hotkey_text="ctrl+l")
        self.app._reload_settings_if_changed()
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(tokens),
        ):
            self.app._on_control_event(AudioStarted(session_id=1))

        self.assertEqual(calls, [("ctrl", "l")])
        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_duplicate_audio_start_does_not_send_a_second_key_down(self):
        self._save_voice_settings(mode="hold", hotkey_text="ctrl+l")
        self.app._reload_settings_if_changed()
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(tokens),
        ):
            self.app._on_control_event(AudioStarted(session_id=1))
            self.app._on_control_event(AudioStarted(session_id=1))

        self.assertEqual(calls, [("ctrl", "l")])
        self.assertTrue(self.app._voice_shortcut.controller.active)

    def test_hid_mic_button_is_ignored_until_ble_session_is_connected(self):
        self.app._ble_session = None
        with mock.patch.object(win32_input, "send_voice_key_combo_down") as hotkey:
            self.app._on_button_event("mic", True)

        hotkey.assert_not_called()
        self.assertFalse(self.app._voice_shortcut.controller.active)

    def test_mic_button_before_audio_start_does_not_send_a_second_key_down(self):
        self._save_voice_settings(mode="hold", hotkey_text="ctrl+l")
        self.app._reload_settings_if_changed()
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(tokens),
        ):
            self.app._on_control_event(MicButtonPressed())
            self.app._on_control_event(AudioStarted(session_id=1))

        self.assertEqual(calls, [("ctrl", "l")])
        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.assertEqual(self.app._ble_session.mic_open_calls, 1)

    def test_no_usable_endpoint_suppresses_hotkey_and_mic_open(self):
        self.app._voice_audio.sink = None
        self.app._config["output_endpoint_name"] = "some endpoint that is not open"

        with mock.patch.object(win32_input, "send_voice_key_combo_down") as hotkey:
            self.app._handle_mic_button_pressed()

        hotkey.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_removed_release_finish_setting_never_sends_an_extra_tap(self):
        # Schema 2 exposed this field. Keep the runtime fail-safe even if an
        # old in-memory config reaches the app before it has been re-saved.
        self.app._config["voice_release_finish_tap_enabled"] = True
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ), mock.patch.object(win32_input, "send_voice_key_combo_tap") as finish_tap:
            self.app._on_button_event("mic", True, event_source="hid")
            self.app._on_control_event(AudioStarted(session_id=1))
            self.app._on_button_event("mic", False, event_source="hid")
            self.app._on_control_event(AudioStopped())

            self.app._on_button_event("mic", True, event_source="hid")
            self.app._on_control_event(AudioStarted(session_id=2))
            self.app._on_control_event(AudioStopped())
            self.app._on_button_event("mic", False, event_source="hid")

        self.assertEqual(
            calls,
            [
                ("down", DEFAULT_VOICE_TOKENS),
                ("up", DEFAULT_VOICE_TOKENS),
                ("down", DEFAULT_VOICE_TOKENS),
                ("up", DEFAULT_VOICE_TOKENS),
            ],
        )
        finish_tap.assert_not_called()
        self.assertFalse(self.app._voice_shortcut.controller.active)

    def test_windows_actually_delivers_the_hold_hotkey(self):
        original_platform = sys.platform
        original_sender = win32_input._real_voice_event
        sys.platform = "win32"
        win32_input._real_voice_event = lambda vk, key_up: None
        try:
            self.app._handle_mic_button_pressed()
        finally:
            sys.platform = original_platform
            win32_input._real_voice_event = original_sender

        self.assertEqual(self.app._ble_session.mic_open_calls, 1)
        self.assertTrue(self.app._voice_shortcut.controller.active)


class CorruptButtonBindingFailsClosedTests(_AppWiringTestCase):
    def test_unknown_or_malformed_binding_does_not_escape_raw_input_callback(self):
        for malformed in (
            {"kind": "unknown", "keys": []},
            {"kind": "key_combo", "keys": ["not_a_real_key"]},
            {"kind": "key_combo", "keys": "ctrl+a"},
            {},
            "not-a-mapping",
        ):
            self.app._bindings = {"bindings": {"back": malformed}}
            self.app._on_button_event("back", True)

        self.assertFalse(self.app._voice_shortcut.controller.active)


class OrdinaryButtonGestureWiringTests(_AppWiringTestCase):
    def _use_recorded_repeat_timers(self):
        timers = []

        def timer_factory(delay, callback):
            timer = _ManualTimer(callback)
            timer.delay = delay
            timers.append(timer)
            return timer

        self.app._button_gestures._timer_factory = timer_factory
        self.app._button_gestures._hold_timer_factory = (
            lambda _delay, callback: _ManualTimer(callback)
        )
        self.addCleanup(self.app._button_gestures.reset)
        return timers

    def test_direction_hold_repeats_faster_and_release_stops_both_sources(self):
        timers = self._use_recorded_repeat_timers()
        for source in ("hid_tap", "chromecast"):
            for button in ("up", "down", "left", "right"):
                with self.subTest(source=source, button=button), mock.patch.object(
                    win32_input, "send_arrow_" + button
                ) as send, mock.patch.object(
                    app_module.element_navigation_control_windows,
                    "route_mapped_navigation_key", return_value=False,
                ):
                    self.app._on_button_event(button, True, event_source=source)
                    send.assert_called_once_with()
                    self.assertEqual(timers[-1].delay, 0.350)
                    # Repeated device DOWN reports must not add extra steps.
                    self.app._on_button_event(button, True, event_source=source)
                    send.assert_called_once_with()
                    for _ in range(3):
                        timers[-1].fire()
                        self.assertEqual(timers[-1].delay, 0.065)
                    self.assertEqual(send.call_count, 4)
                    stale_timer = timers[-1]
                    self.app._on_button_event(button, False, event_source=source)
                    # A timer already dispatched before cancellation is stale too.
                    stale_timer.callback()
                    self.assertEqual(send.call_count, 4)
                    self.app._on_button_event(button, True, event_source=source)
                    self.assertEqual(send.call_count, 5)
                    self.assertEqual(timers[-1].delay, 0.350)
                    stale_timer.callback()
                    self.assertEqual(send.call_count, 5)
                    self.app._on_button_event(button, False, event_source=source)

    def test_direction_speed_does_not_change_other_repeatable_actions(self):
        timers = self._use_recorded_repeat_timers()
        cases = (
            ("up", key_mapping.ActionKind.SYSTEM_VOLUME_UP, 0.100),
            ("up", key_mapping.ActionKind.DELETE_BACKWARD, 0.100),
            ("volume_up", key_mapping.ActionKind.SYSTEM_VOLUME_UP, 0.100),
            ("volume_down", key_mapping.ActionKind.ARROW_DOWN, 0.100),
            ("back", key_mapping.ActionKind.DELETE_BACKWARD, 0.050),
        )
        for button, kind, interval in cases:
            with self.subTest(button=button, kind=kind), mock.patch.object(
                self.app, "_apply_button_action"
            ) as apply:
                self.app._bindings["bindings"][button] = key_mapping.ButtonAction(kind).to_dict()
                self.app._on_button_event(button, True, event_source="hid_tap")
                self.assertEqual(timers[-1].delay, 0.350)
                timers[-1].fire()
                self.assertEqual(timers[-1].delay, interval)
                self.assertEqual(apply.call_count, 2)
                self.app._on_button_event(button, False, event_source="hid_tap")

    def test_faster_direction_repeat_routes_navigation_without_duplicate_input(self):
        timers = self._use_recorded_repeat_timers()
        with mock.patch.object(
            app_module.element_navigation_control_windows,
            "route_mapped_navigation_key", return_value=True,
        ) as route, mock.patch.object(win32_input, "send_arrow_up") as send:
            self.app._on_button_event("up", True, event_source="hid_tap")
            timers[-1].fire()
            self.assertEqual(timers[-1].delay, 0.065)
            self.app._on_button_event("up", False, event_source="hid_tap")
            timers[-1].callback()
            self.assertEqual(route.call_args_list, [mock.call(0x26), mock.call(0x26)])
            send.assert_not_called()

    def test_dispatch_callback_does_not_reacquire_the_mapping_lock(self):
        lock_held = threading.Event()
        release_lock = threading.Event()
        callback_finished = threading.Event()

        def hold_mapping_lock():
            with self.app._button_mapping_lock:
                lock_held.set()
                release_lock.wait(1.0)

        holder = threading.Thread(target=hold_mapping_lock)
        callback = threading.Thread(
            target=lambda: (
                self.app._on_button_trigger(
                    "up",
                    app_module.button_gesture.ButtonTrigger.SINGLE_CLICK,
                ),
                callback_finished.set(),
            )
        )
        holder.start()
        try:
            self.assertTrue(lock_held.wait(1.0))
            with mock.patch.object(win32_input, "send_arrow_up"):
                callback.start()
                self.assertTrue(callback_finished.wait(0.5))
        finally:
            release_lock.set()
            holder.join(1.0)
            callback.join(1.0)

        self.assertFalse(holder.is_alive())
        self.assertFalse(callback.is_alive())

    def test_saved_mapping_is_reloaded_before_the_next_button_event(self):
        updated = config.default_key_bindings()
        updated["bindings"]["back"] = {"kind": "key_combo", "keys": ["f8"]}
        config.save_key_bindings(self.app._bindings_path, updated)

        calls = []
        original = win32_input.send_key_combo_tap
        win32_input.send_key_combo_tap = lambda keys: calls.append(tuple(keys))
        try:
            self.app._on_button_event("back", True)
            self.app._on_button_event("back", False)
        finally:
            win32_input.send_key_combo_tap = original

        self.assertEqual(calls, [("f8",)])

    def test_semantic_arrow_action_uses_its_function_executor(self):
        calls = []
        original = getattr(win32_input, "send_arrow_up", None)
        win32_input.send_arrow_up = lambda: calls.append("arrow_up")
        try:
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_UP)
            )
        finally:
            if original is None:
                delattr(win32_input, "send_arrow_up")
            else:
                win32_input.send_arrow_up = original

        self.assertEqual(calls, ["arrow_up"])

    def test_navigation_owned_mapping_is_not_also_injected(self):
        control = app_module.element_navigation_control_windows
        for accepted in (True, False):
            with self.subTest(accepted=accepted), mock.patch.object(
                control, "route_mapped_navigation_key", return_value=accepted
            ) as route, mock.patch.object(win32_input, "send_arrow_up") as inject:
                self.app._apply_button_action(key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_UP))
                route.assert_called_once_with(0x26)
                self.assertEqual(inject.call_count, 0 if accepted else 1)

    def test_custom_combo_bypasses_semantic_navigation_route(self):
        with mock.patch.object(app_module.element_navigation_control_windows,
                               "route_mapped_navigation_key", return_value=True) as route, mock.patch.object(
            win32_input, "send_key_combo_tap"
        ) as inject:
            self.app._apply_button_action(key_mapping.ButtonAction(key_mapping.ActionKind.KEY_COMBO, keys=("up",)))
            route.assert_not_called()
            inject.assert_called_once_with(("up",))

    def test_remote_page_key_controls_navigation_only_when_claimed(self):
        control = app_module.element_navigation_control_windows
        for token, vk in (
            ("pageup", 0x21), ("page_up", 0x21),
            ("pagedown", 0x22), ("page_down", 0x22),
        ):
            action = settings_ui._display_to_action(token)
            for accepted in (True, False):
                with self.subTest(token=token, accepted=accepted), mock.patch.object(
                    control, "route_mapped_navigation_key", return_value=accepted
                ) as route, mock.patch.object(win32_input, "send_key_combo_tap") as inject:
                    self.app._apply_button_action(action)
                    route.assert_called_once_with(vk)
                    self.assertEqual(inject.call_count, 0 if accepted else 1)

    def test_app_switcher_cleanup_tracks_all_persistent_switcher_keys(self):
        with mock.patch.object(
            win32_input,
            "send_app_switcher",
            side_effect=win32_input.InputCleanupIncompleteError("stuck"),
        ):
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.APP_SWITCHER)
            )

        self.assertEqual(
            self.app._button_key_release_pending,
            ("ctrl", "alt", "tab"),
        )
        self.assertEqual(len(self._button_input_release_timers), 1)

    def test_element_navigation_action_uses_the_isolated_controller(self):
        result = app_module.element_navigation_control_windows.ToggleResult(
            app_module.element_navigation_control_windows.ToggleResultKind.DELIVERED,
            321,
        )
        with mock.patch.object(
            app_module.element_navigation_control_windows,
            "toggle_element_navigation",
            return_value=result,
        ) as toggle:
            self.app._apply_button_action(
                key_mapping.ButtonAction(
                    key_mapping.ActionKind.ELEMENT_NAVIGATION_TOGGLE
                )
            )

        toggle.assert_called_once_with()

    def test_element_navigation_failure_does_not_stop_button_processing(self):
        with mock.patch.object(
            app_module.element_navigation_control_windows,
            "toggle_element_navigation",
            side_effect=RuntimeError("simulated companion failure"),
        ), self.assertLogs(level="ERROR") as captured:
            self.app._apply_button_action(
                key_mapping.ButtonAction(
                    key_mapping.ActionKind.ELEMENT_NAVIGATION_TOGGLE
                )
            )

        self.assertTrue(
            any("element navigation toggle failed" in line for line in captured.output)
        )

    def test_element_navigation_diagnostic_matches_the_dispatch_result(self):
        control = app_module.element_navigation_control_windows
        cases = [
            (control.ToggleResult(kind, 321, error="unavailable"),
             kind != control.ToggleResultKind.FAILED, "")
            for kind in control.ToggleResultKind
        ]
        cases.append((RuntimeError("simulated companion failure"), False, "RuntimeError"))
        for result, success, error_type in cases:
            with self.subTest(result=result), mock.patch.object(
                control, "toggle_element_navigation",
                side_effect=result if isinstance(result, Exception) else None,
                return_value=result,
            ), mock.patch.object(self.app._diagnostic_trace, "emit") as emit:
                self.app._apply_button_action(key_mapping.ButtonAction(
                    key_mapping.ActionKind.ELEMENT_NAVIGATION_TOGGLE))
                outcomes = [call.kwargs for call in emit.call_args_list
                            if call.args[0] == "action_result"]
                self.assertEqual(len(outcomes), 1)
                self.assertEqual(outcomes[0]["success"], success)
                self.assertEqual(outcomes[0]["error"],
                                 "" if success else "element_navigation_failed")
                self.assertEqual(outcomes[0]["error_type"], error_type)

    def test_application_diagnostic_matches_launch_availability(self):
        for available in (False, True):
            with self.subTest(available=available), mock.patch.object(
                app_module, "open_configured_application", return_value=available,
            ) as launch, mock.patch.object(self.app._diagnostic_trace, "emit") as emit:
                action = key_mapping.ButtonAction(key_mapping.ActionKind.OPEN_CODEX)
                self.app._apply_button_action(action)
                launch.assert_called_once_with(action)
                outcomes = [call.kwargs for call in emit.call_args_list
                            if call.args[0] == "action_result"]
                self.assertEqual(len(outcomes), 1)
                self.assertEqual(outcomes[0]["success"], available)
                self.assertEqual(outcomes[0]["error"],
                                 "" if available else "application_unavailable")

    def test_incomplete_button_rollback_is_released_before_the_next_action(self):
        original_up = win32_input.send_arrow_up
        original_down = win32_input.send_arrow_down
        original_release = win32_input.send_key_combo_up
        releases = []
        actions = []
        win32_input.send_arrow_up = lambda: (_ for _ in ()).throw(
            win32_input.InputCleanupIncompleteError("simulated stuck arrow key")
        )
        win32_input.send_arrow_down = lambda: actions.append("arrow_down")
        win32_input.send_key_combo_up = lambda keys: releases.append(tuple(keys))
        try:
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_UP)
            )
            self.assertEqual(self.app._button_key_release_pending, ("up",))

            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_DOWN)
            )
        finally:
            win32_input.send_arrow_up = original_up
            win32_input.send_arrow_down = original_down
            win32_input.send_key_combo_up = original_release

        self.assertEqual(releases, [("up",)])
        self.assertEqual(actions, ["arrow_down"])
        self.assertIsNone(self.app._button_key_release_pending)

    def test_pending_button_release_blocks_new_actions_when_retry_is_incomplete(self):
        original_down = win32_input.send_arrow_down
        original_release = win32_input.send_key_combo_up
        actions = []
        self.app._button_key_release_pending = ("ctrl", "l")
        win32_input.send_arrow_down = lambda: actions.append("arrow_down")
        win32_input.send_key_combo_up = lambda _keys: (_ for _ in ()).throw(
            win32_input.InputCleanupIncompleteError("still stuck")
        )
        try:
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_DOWN)
            )
        finally:
            win32_input.send_arrow_down = original_down
            win32_input.send_key_combo_up = original_release

        self.assertEqual(actions, [])
        self.assertEqual(self.app._button_key_release_pending, ("ctrl", "l"))

    def test_incomplete_button_release_retries_without_another_action(self):
        with mock.patch.object(
            win32_input,
            "send_arrow_up",
            side_effect=win32_input.InputCleanupIncompleteError("stuck"),
        ), mock.patch.object(
            win32_input,
            "send_key_combo_up",
        ) as send_up:
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_UP)
            )
            self.assertEqual(len(self._button_input_release_timers), 1)
            self._button_input_release_timers[0].fire()

        send_up.assert_called_once_with(("up",))
        self.assertIsNone(self.app._button_key_release_pending)
        self.assertIsNone(self.app._button_input_release_retry_timer)
        self.assertEqual(
            self.app._button_input_release_retry_delay,
            app_module._BUTTON_INPUT_RELEASE_RETRY_INITIAL_SECONDS,
        )

    def test_repeated_release_failures_keep_only_one_live_retry(self):
        self.app._button_key_release_pending = ("up",)
        with mock.patch.object(
            win32_input,
            "send_key_combo_up",
            side_effect=win32_input.InputCleanupIncompleteError("still stuck"),
        ):
            self.assertFalse(self.app._release_pending_button_keys())
            first_timer = self.app._button_input_release_retry_timer
            self.assertFalse(self.app._release_pending_button_keys())
            self.assertIs(self.app._button_input_release_retry_timer, first_timer)
            self.assertEqual(len(self._button_input_release_timers), 1)

            self._button_input_release_timers[0].fire()
            second_timer = self.app._button_input_release_retry_timer
            self.assertIsNot(second_timer, first_timer)
            self.assertEqual(len(self._button_input_release_timers), 2)

            self._button_input_release_timers[0].fire()
            self.assertIs(self.app._button_input_release_retry_timer, second_timer)
            self.assertEqual(len(self._button_input_release_timers), 2)

    def test_key_and_mouse_release_debt_share_one_retry_timer(self):
        self.app._button_key_release_pending = ("up",)
        self.app._button_mouse_release_pending = "left"
        with mock.patch.object(
            win32_input,
            "send_key_combo_up",
            side_effect=win32_input.InputCleanupIncompleteError("key stuck"),
        ), mock.patch.object(
            win32_input,
            "send_mouse_button_up",
            side_effect=win32_input.InputCleanupIncompleteError("mouse stuck"),
        ):
            self.assertFalse(self.app._release_pending_button_inputs())

        self.assertEqual(len(self._button_input_release_timers), 1)
        self.assertIs(
            self.app._button_input_release_retry_timer,
            self._button_input_release_timers[0],
        )

    def test_mouse_actions_dispatch_physical_buttons(self):
        button_calls = []
        with mock.patch.object(
            win32_input,
            "send_mouse_button_click",
            side_effect=lambda button: button_calls.append(button),
        ):
            for action_kind in (
                key_mapping.ActionKind.MOUSE_LEFT_CLICK,
                key_mapping.ActionKind.MOUSE_RIGHT_CLICK,
                key_mapping.ActionKind.MOUSE_MIDDLE_CLICK,
                key_mapping.ActionKind.MOUSE_X1_CLICK,
                key_mapping.ActionKind.MOUSE_X2_CLICK,
            ):
                self.app._apply_button_action(key_mapping.ButtonAction(action_kind))

        self.assertEqual(button_calls, ["left", "right", "middle", "x1", "x2"])

    def test_old_wheel_mapping_becomes_nonrepeating_page_key(self):
        for button_id in ("mic", "power", "up", "down", "left", "right", "ok", "back",
                          "volume_up", "volume_down", "home", "menu", "tv"):
            for kind in (key_mapping.ActionKind.MOUSE_WHEEL_UP,
                         key_mapping.ActionKind.MOUSE_WHEEL_DOWN):
                with self.subTest(button_id=button_id, kind=kind):
                    self.app._bindings["bindings"][button_id] = {"kind": kind.value, "keys": []}
                    self.assertFalse(self.app._is_button_repeatable(button_id))
                    action = key_mapping.button_action_for(
                        self.app._bindings, button_id, key_mapping.ButtonTrigger.SINGLE_CLICK
                    )
                    self.assertEqual(action.kind, key_mapping.ActionKind.KEY_COMBO)

    def test_every_visible_action_option_saves_and_has_an_execution_route(self):
        senders = (
            "send_key_combo_tap", "send_escape", "send_return", "send_arrow_up",
            "send_arrow_down", "send_arrow_left", "send_arrow_right",
            "send_delete_backward", "send_show_desktop", "send_context_menu",
            "send_app_switcher", "send_volume_up", "send_volume_down",
            "send_volume_mute", "send_play_pause", "send_mouse_button_click", "paste_text",
        )
        with ExitStack() as stack:
            effects = [stack.enter_context(mock.patch.object(win32_input, name)) for name in senders]
            effects.append(stack.enter_context(mock.patch.object(
                app_module, "open_configured_application", return_value=True
            )))
            effects.append(stack.enter_context(mock.patch.object(
                app_module.action_executor, "request_program_launch", return_value=True
            )))
            effects.append(stack.enter_context(mock.patch.object(
                app_module.element_navigation_control_windows,
                "toggle_element_navigation",
                return_value=app_module.element_navigation_control_windows.ToggleResult(
                    app_module.element_navigation_control_windows.ToggleResultKind.DELIVERED, 321
                ),
            )))
            stack.enter_context(mock.patch.object(
                app_module.element_navigation_control_windows,
                "route_mapped_navigation_key", return_value=False
            ))
            for option in settings_ui._PRESET_KEY_COMBOS:
                with self.subTest(option=option):
                    content = "预设文字" if option == "预设文字" else None
                    program_path = r"C:\Programs\Example.exe" if option == "打开程序" else None
                    self.assertEqual(settings_ui.button_action_validation_message(
                        "up", "single_click", option, text_content=content, program_path=program_path
                    ), "")
                    self.assertEqual(settings_ui.button_action_validation_message(
                        "up", "double_click", option, text_content=content, program_path=program_path
                    ), "")
                    action = settings_ui._validated_button_action("up", "single_click", option,
                                                                  text_content=content, program_path=program_path)
                    if action.kind == key_mapping.ActionKind.DISABLED:
                        continue
                    before = sum(effect.call_count for effect in effects)
                    self.app._apply_button_action(action)
                    self.assertEqual(sum(effect.call_count for effect in effects), before + 1)

    def test_physical_mouse_hold_skips_click_without_recording_cleanup_debt(self):
        with mock.patch.object(
            win32_input,
            "send_mouse_button_click",
            side_effect=win32_input.MouseButtonInUseError("physical hold"),
        ):
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.MOUSE_LEFT_CLICK)
            )

        self.assertIsNone(self.app._button_mouse_release_pending)

    def test_incomplete_mouse_click_is_retained_and_released_before_next_action(self):
        actions = []
        releases = []
        with mock.patch.object(
            win32_input,
            "send_mouse_button_click",
            side_effect=win32_input.InputCleanupIncompleteError("still down"),
        ), mock.patch.object(
            win32_input,
            "send_mouse_button_up",
            side_effect=lambda button: releases.append(button),
        ), mock.patch.object(
            win32_input,
            "send_arrow_down",
            side_effect=lambda: actions.append("arrow_down"),
        ):
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.MOUSE_X2_CLICK)
            )
            self.assertEqual(self.app._button_mouse_release_pending, "x2")

            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_DOWN)
            )

        self.assertEqual(releases, ["x2"])
        self.assertEqual(actions, ["arrow_down"])
        self.assertIsNone(self.app._button_mouse_release_pending)

    def test_pending_mouse_release_blocks_new_actions_when_retry_is_incomplete(self):
        actions = []
        self.app._button_mouse_release_pending = "left"
        with mock.patch.object(
            win32_input,
            "send_mouse_button_up",
            side_effect=win32_input.InputCleanupIncompleteError("still down"),
        ), mock.patch.object(
            win32_input,
            "send_arrow_down",
            side_effect=lambda: actions.append("arrow_down"),
        ):
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_DOWN)
            )

        self.assertEqual(actions, [])
        self.assertEqual(self.app._button_mouse_release_pending, "left")

    def test_fallback_safety_release_cannot_erase_a_new_pending_action_release(self):
        first_release_started = threading.Event()
        allow_first_release = threading.Event()
        action_attempted = threading.Event()
        release_calls = []
        release_calls_lock = threading.Lock()

        def release_keys(keys):
            with release_calls_lock:
                release_calls.append(tuple(keys))
                call_number = len(release_calls)
            if call_number == 1:
                first_release_started.set()
                allow_first_release.wait(1.0)

        def fail_action():
            action_attempted.set()
            raise win32_input.InputCleanupIncompleteError("simulated stuck down key")

        with mock.patch.object(
            win32_input,
            "send_key_combo_up",
            side_effect=release_keys,
        ), mock.patch.object(
            win32_input,
            "send_arrow_down",
            side_effect=fail_action,
        ):
            fallback_thread = threading.Thread(
                target=lambda: self.app._release_raw_fallback_keyups(
                    {"up"},
                    reason="test_handover",
                )
            )
            fallback_thread.start()
            self.assertTrue(first_release_started.wait(1.0))

            action_thread = threading.Thread(
                target=lambda: self.app._apply_button_action(
                    key_mapping.ButtonAction(key_mapping.ActionKind.ARROW_DOWN)
                )
            )
            action_thread.start()
            self.assertFalse(action_attempted.wait(0.1))

            allow_first_release.set()
            fallback_thread.join(1.0)
            action_thread.join(1.0)

        self.assertFalse(fallback_thread.is_alive())
        self.assertFalse(action_thread.is_alive())
        self.assertEqual(release_calls, [("up",)])
        self.assertEqual(self.app._button_key_release_pending, ("down",))

    def test_open_app_action_uses_application_executor(self):
        calls = []
        original = getattr(app_module, "open_configured_application", None)
        app_module.open_configured_application = lambda action: calls.append(action.kind)
        try:
            self.app._apply_button_action(
                key_mapping.ButtonAction(key_mapping.ActionKind.OPEN_CODEX)
            )
        finally:
            if original is None:
                delattr(app_module, "open_configured_application")
            else:
                app_module.open_configured_application = original

        self.assertEqual(calls, [key_mapping.ActionKind.OPEN_CODEX])

    def test_one_physical_direction_press_emits_one_tap_mapping_action(self):
        calls = []
        with mock.patch.object(
            win32_input,
            "send_arrow_up",
            side_effect=lambda: calls.append("up"),
        ):
            self.app._on_button_event("up", True, event_source="hid")
            self.app._on_button_event("up", True, event_source="hid_tap")
            self.app._on_button_event("up", True, event_source="hid")
            self.app._on_button_event("up", False, event_source="hid_tap")
            self.app._on_button_event("up", False, event_source="hid")

        self.assertEqual(calls, ["up"])

    def test_unconfigured_voice_does_not_block_ordinary_buttons_or_open_audio(self):
        for provider in ("none", "unknown", "custom"):
            with self.subTest(provider=provider):
                self.app._config["voice_program"] = {"provider": provider}
                with mock.patch.object(self.app._voice_audio, "open") as output:
                    self.assertFalse(self.app._prepare_voice_mapping_locked(
                        "mic", self.app._primary_button_action("mic")))
                    self.assertFalse(self.app._handle_mic_button_pressed())
                    output.assert_not_called()
                with mock.patch.object(win32_input, "send_arrow_up") as up:
                    self.app._on_button_event("up", True, event_source="hid_tap")
                    self.app._on_button_event("up", False, event_source="hid_tap")
                    up.assert_called_once()
                self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_chatterfly_without_its_own_key_uses_control_without_keyboard_fallback(self):
        self.app._config["voice_program"] = {"provider": "chatterfly"}
        config.set_voice_hotkey_for_provider(self.app._config, "chatterfly", "")
        with mock.patch.object(self.app._voice_audio, "open", return_value=True) as output, \
                mock.patch.object(self.app._voice_shortcut, "apply", return_value=True) as press:
            self.assertTrue(self.app._prepare_voice_mapping_locked(
                "mic", self.app._primary_button_action("mic")))
            self.assertTrue(self.app._handle_mic_button_pressed())
            output.assert_called_once_with()
            press.assert_called_once_with(app_module.voice_controller.VoiceHostAction.KEY_DOWN)
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_direct_direction_edge_arms_global_hook_before_mapping_injection(self):
        up_usage = next(
            usage
            for usage, button in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button == "up"
        )
        expected_key = frida_compat.TAP_DIRECTION_USAGE_TO_KEY[up_usage]
        order = []
        physicalizer = mock.Mock()
        physicalizer.record_rc003_direction_edge.side_effect = (
            lambda *args: order.append(("global_edge", args)) or True
        )
        self.app._voice_key_physicalizer = physicalizer

        with mock.patch.object(
            app_module.element_navigation_control_windows,
            "record_rc003_direction_edge",
        ) as navigation_fallback, mock.patch.object(
            win32_input,
            "send_arrow_up",
            side_effect=lambda: order.append(("mapping",)),
        ):
            self.app._on_direct_hid_report(
                1,
                up_usage.to_bytes(2, "little") + b"\x00\x00\x00\x00",
            )
            self.app._on_direct_hid_report(1, b"\x00" * 6)

        self.assertEqual(
            order,
            [
                ("global_edge", (*expected_key, True)),
                ("mapping",),
                ("global_edge", (*expected_key, False)),
            ],
        )
        navigation_fallback.assert_not_called()

    def test_direct_direction_edge_is_consumed_by_the_process_hook(self):
        left_usage = next(
            usage
            for usage, button in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button == "left"
        )
        vk, scan_code, extended = frida_compat.TAP_DIRECTION_USAGE_TO_KEY[
            left_usage
        ]
        physicalizer = (
            app_module.voice_key_physicalizer_windows.VoiceKeyPhysicalizer()
        )
        self.app._voice_key_physicalizer = physicalizer
        event = app_module.voice_key_physicalizer_windows.KBDLLHOOKSTRUCT(
            vkCode=vk,
            scanCode=scan_code,
            flags=(
                app_module.voice_key_physicalizer_windows.LLKHF_EXTENDED
                if extended
                else 0
            ),
            time=0,
            dwExtraInfo=0,
        )

        with mock.patch.object(win32_input, "send_arrow_left"):
            self.app._on_direct_hid_report(
                1,
                left_usage.to_bytes(2, "little") + b"\x00\x00\x00\x00",
            )
            self.assertTrue(
                physicalizer.consume_rc003_direction_event(event, True)
            )
            self.app._on_direct_hid_report(1, b"\x00" * 6)
            self.assertTrue(
                physicalizer.consume_rc003_direction_event(event, False)
            )

    def test_direction_edge_uses_navigation_fallback_without_global_hook(self):
        up_usage = next(
            usage
            for usage, button in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button == "up"
        )
        expected_key = frida_compat.TAP_DIRECTION_USAGE_TO_KEY[up_usage]
        order = []

        with mock.patch.object(
            app_module.element_navigation_control_windows,
            "record_rc003_direction_edge",
            side_effect=lambda *args: order.append(("fallback", args)) or True,
        ), mock.patch.object(
            win32_input,
            "send_arrow_up",
            side_effect=lambda: order.append(("mapping",)),
        ):
            self.app._on_direct_hid_report(
                1,
                up_usage.to_bytes(2, "little") + b"\x00\x00\x00\x00",
            )
            self.app._on_direct_hid_report(1, b"\x00" * 6)

        self.assertEqual(
            order,
            [
                ("fallback", (*expected_key, True)),
                ("mapping",),
                ("fallback", (*expected_key, False)),
            ],
        )

    def test_custom_combo_on_direction_button_does_not_start_hold_repeat(self):
        self.app._bindings["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.KEY_COMBO,
            ("shift", "3"),
        ).to_dict()

        with mock.patch.object(win32_input, "send_key_combo_tap") as action:
            self.app._on_button_event("up", True, event_source="hid_tap")

        action.assert_called_once_with(("shift", "3"))
        self.assertNotIn("up", self.app._button_gestures._repeat_timers)

        self.app._on_button_event("up", False, event_source="hid_tap")

    def test_legacy_remote_combo_configuration_keeps_single_actions(self):
        self.app._bindings["bindings"]["tv"] = {
            "kind": "escape",
            "keys": [],
        }
        self.app._bindings["bindings"]["up"] = {
            "kind": "arrow_up",
            "keys": [],
        }
        self.app._bindings["combo_bindings"] = {
            "modifier": "tv",
            "bindings": {"up": {"kind": "return", "keys": []}},
            "display_notes": {},
        }

        with mock.patch.object(win32_input, "send_escape") as tv_action, mock.patch.object(
            win32_input, "send_arrow_up"
        ) as up_action, mock.patch.object(win32_input, "send_return") as combo_action:
            self.app._on_button_event("tv", True, event_source="hid_tap")
            self.app._on_button_event("up", True, event_source="hid_tap")
            self.app._on_button_event("up", False, event_source="hid_tap")
            self.app._on_button_event("tv", False, event_source="hid_tap")

        combo_action.assert_not_called()
        tv_action.assert_called_once_with()
        up_action.assert_called_once_with()

    def test_direct_snapshot_releases_old_modifier_before_new_target(self):
        self.app._bindings["bindings"]["tv"] = {
            "kind": "escape",
            "keys": [],
        }
        self.app._bindings["bindings"]["up"] = {
            "kind": "arrow_up",
            "keys": [],
        }
        self.app._bindings["combo_bindings"] = {
            "modifier": "tv",
            "bindings": {"up": {"kind": "return", "keys": []}},
            "display_notes": {},
        }
        tv_usage = next(
            usage
            for usage, button in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button == "tv"
        )
        up_usage = next(
            usage
            for usage, button in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button == "up"
        )

        with mock.patch.object(win32_input, "send_escape") as tv_action, mock.patch.object(
            win32_input, "send_arrow_up"
        ) as up_action, mock.patch.object(win32_input, "send_return") as combo_action:
            self.app._on_direct_hid_report(
                1, tv_usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"
            )
            self.app._on_direct_hid_report(
                1, up_usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"
            )
            self.app._on_direct_hid_report(1, b"\x00" * 6)

        tv_action.assert_called_once_with()
        up_action.assert_called_once_with()
        combo_action.assert_not_called()

    def test_direct_multi_usage_snapshot_keeps_independent_single_actions(self):
        self.app._bindings["bindings"]["menu"] = {
            "kind": "context_menu",
            "keys": [],
        }
        self.app._bindings["bindings"]["up"] = {
            "kind": "arrow_up",
            "keys": [],
        }
        self.app._bindings["combo_bindings"] = {
            "modifier": "menu",
            "bindings": {"up": {"kind": "return", "keys": []}},
            "display_notes": {},
        }
        menu_usage = next(
            usage
            for usage, button in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button == "menu"
        )
        up_usage = next(
            usage
            for usage, button in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button == "up"
        )
        payload = (
            up_usage.to_bytes(2, "little")
            + menu_usage.to_bytes(2, "little")
            + b"\x00\x00"
        )

        with mock.patch.object(win32_input, "send_context_menu") as menu_action, mock.patch.object(
            win32_input, "send_arrow_up"
        ) as up_action, mock.patch.object(win32_input, "send_return") as combo_action:
            self.app._on_direct_hid_report(1, payload)
            self.app._on_direct_hid_report(1, b"\x00" * 6)

        combo_action.assert_not_called()
        menu_action.assert_called_once_with()
        up_action.assert_called_once_with()

    def test_unused_remote_combo_modifier_keeps_its_single_click(self):
        self.app._bindings["bindings"]["tv"] = {
            "kind": "escape",
            "keys": [],
        }
        self.app._bindings["combo_bindings"] = {
            "modifier": "tv",
            "bindings": {"up": {"kind": "return", "keys": []}},
            "display_notes": {},
        }

        with mock.patch.object(win32_input, "send_escape") as tv_action:
            self.app._on_button_event("tv", True)
            self.app._on_button_event("tv", False)

        tv_action.assert_called_once_with()

    def test_quicker_uri_action_uses_the_protocol_executor(self):
        action = key_mapping.ButtonAction(
            key_mapping.ActionKind.QUICKER_URI,
            uri="quicker:runaction:pin-window",
        )

        with mock.patch.object(
            app_module.action_executor, "open_quicker_uri"
        ) as launcher:
            self.app._apply_button_action(action)

        launcher.assert_called_once_with(action)

    def test_raw_keyboard_fallback_never_executes_a_mapping(self):
        self.app._direct_hid_interception_ready = False

        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            self.app._on_raw_button_event("up", True, "keyboard")
            self.app._on_raw_button_event("up", False, "keyboard")

        press.assert_not_called()
        release.assert_not_called()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())

    def test_raw_keyboard_fallback_tracks_both_edges_without_sticking(self):
        self.app._direct_hid_interception_ready = False

        self.app._on_raw_button_event("up", True, "keyboard")
        self.assertEqual(self.app._raw_fallback_buttons_down, {"up"})
        self.app._on_raw_button_event("up", False, "keyboard")

        self.assertEqual(self.app._raw_fallback_buttons_down, set())

    def test_unknown_physical_key_mapping_is_disabled_without_hid_interception(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="up",
            windows_button_id=None,
            vkey=0xFF,
            make_code=0x7F,
            flags=0,
            message=0x0100,
        )
        raw_up = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=False,
            button_id="up",
            windows_button_id=None,
            vkey=0xFF,
            make_code=0x7F,
            flags=1,
            message=0x0101,
        )

        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures,
            "release",
        ) as release:
            self.app._on_raw_physical_event(raw_down)
            self.app._on_raw_button_event("up", True, "keyboard", None)
            self.app._on_raw_physical_event(raw_up)
            self.app._on_raw_button_event("up", False, "keyboard", None)

        press.assert_not_called()
        release.assert_not_called()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())
        self.assertEqual(self.app._raw_fallback_physical_buttons_down, {})

        self.app._direct_hid_interception_ready = True
        with mock.patch.object(
            self.app._button_gestures,
            "press",
        ) as recovered_press, mock.patch.object(
            self.app._button_gestures,
            "release",
        ) as recovered_release:
            self.app._on_button_event("up", True, event_source="hid_tap")
            self.app._on_button_event("up", False, event_source="hid_tap")

        recovered_press.assert_called_once_with("up")
        recovered_release.assert_called_once_with("up")
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

    def test_direction_fallback_handles_cross_source_edges_without_mapping(self):
        self.app._direct_hid_interception_ready = False

        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            self.app._on_raw_button_event("up", True, "hid")
            self.app._on_raw_button_event("up", False, "keyboard")
            self.app._on_raw_button_event("down", True, "keyboard")
            self.app._on_raw_button_event("down", False, "hid")

        press.assert_not_called()
        release.assert_not_called()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())

    def test_raw_hid_fallback_never_executes_a_mapping(self):
        self.app._direct_hid_interception_ready = False
        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            self.app._on_raw_button_event("ok", True, "hid")
            self.app._on_raw_button_event("ok", False, "hid")

        press.assert_not_called()
        release.assert_not_called()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())

        self.app._direct_hid_interception_ready = True
        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            self.app._on_raw_button_event("ok", True, "hid")
            self.app._on_raw_button_event("ok", False, "hid")

        press.assert_not_called()
        release.assert_not_called()

    def test_raw_hid_fallback_clears_when_keyboard_edge_arrives_last(self):
        self.app._direct_hid_interception_ready = False

        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            self.app._on_raw_button_event("ok", True, "hid")
            self.app._on_raw_button_event("ok", False, "keyboard")

        press.assert_not_called()
        release.assert_not_called()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())

    def test_every_raw_button_preserves_only_the_windows_original(self):
        self.app._direct_hid_interception_ready = False

        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release, mock.patch.object(
            win32_input, "send_voice_key_combo_down"
        ) as voice_down:
            for button_id in app_module._RAW_FALLBACK_KEY_TOKENS:
                with self.subTest(button_id=button_id):
                    self.app._on_raw_button_event(button_id, True, "hid")
                    self.app._on_raw_button_event(button_id, False, "keyboard")

        press.assert_not_called()
        release.assert_not_called()
        voice_down.assert_not_called()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())

    def test_raw_corruption_cancels_active_buttons_until_real_release(self):
        self.app._direct_hid_interception_ready = False
        self.app._raw_fallback_buttons_down = {"up"}

        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys, mock.patch.object(
            self.app._button_gestures, "reset"
        ) as gesture_reset, mock.patch.object(
            self.app._button_combos, "reset"
        ) as combo_reset:
            self.app._on_raw_input_corruption("hid_payload_invalid")

        release_keys.assert_called_once_with(("up",))
        gesture_reset.assert_called_once_with()
        combo_reset.assert_called_once_with()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"up"})

        with mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_raw_button_event("ok", True, "hid")
            self.app._on_raw_button_event("ok", False, "hid")
            self.app._on_raw_button_event("ok", True, "hid")

        press.assert_not_called()
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"up"})
        self.assertEqual(self.app._raw_fallback_buttons_down, {"ok"})
        self.app._on_raw_button_event("ok", False, "hid")

    def test_raw_corruption_without_raw_owned_buttons_leaves_direct_input_alone(self):
        self.app._direct_hid_interception_ready = True

        with mock.patch.object(
            self.app._button_gestures, "reset"
        ) as gesture_reset, mock.patch.object(
            self.app._button_combos, "reset"
        ) as combo_reset:
            self.app._on_raw_input_corruption("keyboard_body_too_short")

        gesture_reset.assert_not_called()
        combo_reset.assert_not_called()

    def test_tap_arming_cancels_raw_owned_gesture_before_handover(self):
        self.app._direct_hid_interception_ready = False

        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release, mock.patch.object(
            self.app._button_gestures, "reset"
        ) as reset, mock.patch.object(
            win32_input, "send_key_combo_up"
        ) as release_keys:
            self.app._on_raw_button_event("ok", True, "hid")
            self.app._on_hid_tap_status(
                app_module.frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
                "hid_interception_armed",
            )
            self.app._on_raw_button_event("ok", False, "keyboard")

        press.assert_not_called()
        release.assert_not_called()
        reset.assert_called_once_with()
        release_keys.assert_called_once_with(("enter",))
        self.assertTrue(self.app._direct_hid_interception_armed)
        self.assertFalse(self.app._direct_hid_interception_ready)
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

    def test_tap_handover_cannot_reset_then_receive_a_late_raw_press(self):
        self.app._direct_hid_interception_ready = False
        raw_paused = threading.Event()
        allow_raw = threading.Event()
        calls = []

        def pause_raw(_source):
            raw_paused.set()
            allow_raw.wait(1.0)

        with mock.patch.object(
            self.app, "_record_runtime_button", side_effect=pause_raw
        ), mock.patch.object(
            self.app._button_gestures,
            "press",
            side_effect=lambda button: calls.append(("press", button)),
        ), mock.patch.object(
            self.app._button_gestures,
            "reset",
            side_effect=lambda: calls.append(("reset", None)),
        ):
            raw_worker = threading.Thread(
                target=self.app._on_raw_button_event,
                args=("ok", True, "hid"),
            )
            raw_worker.start()
            self.assertTrue(raw_paused.wait(1.0))

            handover_worker = threading.Thread(
                target=self.app._on_hid_tap_status,
                args=(
                    app_module.frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
                    "hid_interception_armed",
                ),
            )
            handover_worker.start()
            handover_worker.join(0.1)
            self.assertTrue(handover_worker.is_alive())

            allow_raw.set()
            raw_worker.join(1.0)
            handover_worker.join(1.0)

        self.assertFalse(raw_worker.is_alive())
        self.assertFalse(handover_worker.is_alive())
        self.assertEqual(calls, [("reset", None)])
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"ok"})

    def test_late_raw_down_after_tap_arming_is_released_and_quarantined(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        usage = next(
            candidate
            for candidate, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        direct_down = usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"

        self.app._on_hid_tap_status(
            frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
            "hid_interception_armed",
        )
        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys, mock.patch.object(
            self.app._button_gestures,
            "press",
        ) as press:
            self.app._on_raw_physical_event(raw_down)
            self.app._on_raw_physical_event(raw_down)
            self.app._on_raw_button_event("ok", True, "keyboard", "up")
            self.app._on_hid_tap_status(
                frida_compat.HidTapState.READY.value,
                "hid_interception_verified",
            )
            self.assertEqual(
                self.app._input_rearm_blocked_buttons,
                {"ok", "up"},
            )
            self.app._on_direct_hid_report(1, direct_down)

            release_keys.assert_called_once_with(("up",))
            press.assert_not_called()
            self.assertEqual(
                self.app._input_rearm_blocked_buttons,
                {"up"},
            )

            self.app._on_direct_hid_report(1, b"\x00" * 6)
            self.assertEqual(self.app._input_rearm_blocked_buttons, set())
            self.assertEqual(
                self.app._raw_fallback_physical_buttons_down,
                {},
            )
            self.app._on_direct_hid_report(1, direct_down)

        press.assert_called_once_with("up")

    def test_first_direct_snapshot_before_late_raw_down_is_quarantined(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        usage = next(
            candidate
            for candidate, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        direct_down = usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"
        up_vk = win32_keys.VK_CODES["up"]
        self.app._raw_windows_key_down_query = (
            lambda vk_code: vk_code == up_vk
        )

        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys, mock.patch.object(
            self.app._button_gestures,
            "press",
        ) as press:
            self.app._on_hid_tap_status(
                frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
                "hid_interception_armed",
            )
            self.app._on_hid_tap_status(
                frida_compat.HidTapState.READY.value,
                "hid_interception_verified",
            )
            self.app._on_direct_hid_report(1, direct_down)
            self.app._on_raw_physical_event(raw_down)
            self.app._on_raw_button_event("ok", True, "keyboard", "up")

            release_keys.assert_called_once_with(("up",))
            press.assert_not_called()
            self.assertEqual(
                self.app._input_rearm_blocked_buttons,
                {"ok", "up"},
            )

            self.app._on_direct_hid_report(1, b"\x00" * 6)
            self.app._on_direct_hid_report(1, direct_down)

        press.assert_called_once_with("up")

    def test_late_raw_down_preserves_the_active_direct_gesture_until_hid_up(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        usage = next(
            candidate
            for candidate, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        direct_down = usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"
        direct_neutral = b"\x00" * 6

        self.app._on_hid_tap_status(
            frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
            "hid_interception_armed",
        )
        self.app._on_hid_tap_status(
            frida_compat.HidTapState.READY.value,
            "hid_interception_verified",
        )
        self.app._on_direct_hid_report(1, direct_neutral)

        with mock.patch.object(
            win32_input,
            "send_key_combo_up",
        ) as release_keys, mock.patch.object(
            self.app._button_gestures,
            "press",
        ) as press, mock.patch.object(
            self.app._button_gestures,
            "release",
        ) as release, mock.patch.object(
            self.app._button_gestures,
            "cancel_buttons",
        ) as cancel_buttons, mock.patch.object(
            self.app._button_combos,
            "cancel_buttons",
            return_value=set(),
        ):
            self.app._on_direct_hid_report(1, direct_down)
            self.app._on_raw_physical_event(raw_down)
            self.app._on_raw_physical_event(raw_down)
            self.app._on_direct_hid_report(1, direct_neutral)
            self.assertEqual(self.app._input_rearm_blocked_buttons, set())
            self.app._on_direct_hid_report(1, direct_down)

        self.assertEqual(press.call_args_list, [mock.call("up"), mock.call("up")])
        release.assert_called_once_with("up")
        cancel_buttons.assert_called_once_with({"ok"})
        release_keys.assert_called_once_with(("up",))
        self.assertFalse(self.app._direct_hid_handover_waiting_for_neutral)

    def test_late_raw_mic_duplicate_does_not_release_the_active_voice_hold(self):
        mic_usage = next(
            usage
            for usage, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "mic"
        )
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="mic",
            windows_button_id="f5",
            vkey=0x74,
            make_code=0x3F,
            flags=0,
            message=0x0100,
        )
        direct_down = mic_usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"

        with mock.patch.object(
            win32_input, "send_voice_key_combo_down"
        ) as voice_down, mock.patch.object(
            win32_input, "send_voice_key_combo_up"
        ) as voice_up:
            self.app._on_direct_hid_report(1, direct_down)
            self.assertTrue(self.app._voice_shortcut.controller.active)

            self.app._on_raw_physical_event(raw_down)
            self.app._on_raw_physical_event(raw_down)

            self.assertTrue(self.app._voice_shortcut.controller.active)
            voice_up.assert_not_called()
            self.app._on_direct_hid_report(1, b"\x00" * 6)

        voice_down.assert_called_once()
        voice_up.assert_called_once()

    def test_audio_started_voice_hold_survives_raw_before_direct_hid(self):
        mic_usage = next(
            usage
            for usage, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "mic"
        )
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="mic",
            windows_button_id="f5",
            vkey=0x74,
            make_code=0x3F,
            flags=0,
            message=0x0100,
        )
        direct_down = mic_usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"

        with mock.patch.object(
            win32_input, "send_voice_key_combo_down"
        ) as voice_down, mock.patch.object(
            win32_input, "send_voice_key_combo_up"
        ) as voice_up:
            self.app._on_control_event(AudioStarted(session_id=1))
            self.assertTrue(self.app._voice_shortcut.controller.active)
            self.assertTrue(self.app._voice_pcm_forwarding_enabled)

            self.app._on_raw_physical_event(raw_down)
            self.assertTrue(self.app._voice_shortcut.controller.active)
            self.assertTrue(self.app._voice_pcm_forwarding_enabled)
            voice_up.assert_not_called()

            self.app._on_direct_hid_report(1, direct_down)
            self.assertIn("hid_tap", self.app._voice_mic_gesture_sources_down)
            self.app._on_pcm_frame([1, 2, 3])
            self.assertTrue(self.app._voice_audio.writer.flush(1.0).completed)
            self.assertEqual(self.app._voice_audio.sink.write_calls, [(1, 2, 3)])

            self.app._on_direct_hid_report(1, b"\x00" * 6)
            self.assertFalse(self.app._voice_shortcut.controller.active)
            self.assertFalse(self.app._voice_pcm_forwarding_enabled)
            self.app._on_control_event(AudioStopped())

        voice_down.assert_called_once()
        voice_up.assert_called_once()

    def test_late_raw_for_other_button_does_not_cancel_active_direct_hold(self):
        up_usage = next(
            usage
            for usage, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        self.app._direct_hid_interception_ready = True
        self.app._direct_hid_interception_armed = True
        self.app._direct_hid_usages = {up_usage}
        raw_right = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="right",
            windows_button_id="right",
            vkey=0x27,
            make_code=0x4D,
            flags=0,
            message=0x0100,
        )

        with mock.patch.object(
            self.app._button_gestures,
            "cancel_buttons",
        ) as cancel_buttons, mock.patch.object(
            self.app._button_gestures,
            "reset",
        ) as gesture_reset, mock.patch.object(
            self.app._button_combos,
            "cancel_buttons",
            return_value=set(),
        ) as cancel_combo, mock.patch.object(
            self.app._button_combos,
            "reset",
        ) as combo_reset, mock.patch.object(
            win32_input,
            "send_key_combo_up",
        ) as release_keys:
            self.app._on_raw_physical_event(raw_right)

        cancel_combo.assert_called_once_with({"right"})
        cancel_buttons.assert_called_once_with({"right"})
        gesture_reset.assert_not_called()
        combo_reset.assert_not_called()
        release_keys.assert_called_once_with(("right",))
        self.assertEqual(self.app._direct_hid_usages, {up_usage})
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"right"})
        self.assertFalse(self.app._direct_hid_handover_waiting_for_neutral)

    def test_late_raw_for_active_direct_key_keeps_following_hid_edges_live(self):
        usages = {
            button_id: usage
            for usage, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id in {"tv", "up", "right"}
        }
        self.app._direct_hid_interception_ready = True
        self.app._direct_hid_interception_armed = True
        self.app._direct_hid_usages = {usages["tv"], usages["up"]}
        raw_up = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )

        with mock.patch.object(win32_input, "send_key_combo_up"):
            self.app._on_raw_physical_event(raw_up)

        self.assertFalse(self.app._direct_hid_handover_waiting_for_neutral)
        self.assertEqual(
            self.app._input_rearm_blocked_buttons,
            {"ok"},
        )
        tv_right_report = (
            usages["tv"].to_bytes(2, "little")
            + usages["right"].to_bytes(2, "little")
            + b"\x00\x00"
        )
        with mock.patch.object(self.app, "_on_button_event") as button_event:
            self.app._on_direct_hid_report(1, tv_right_report)
        self.assertEqual(
            button_event.call_args_list,
            [
                mock.call(
                    "up",
                    False,
                    event_source="hid_tap",
                    hid_usage=usages["up"],
                ),
                mock.call(
                    "right",
                    True,
                    event_source="hid_tap",
                    hid_usage=usages["right"],
                ),
            ],
        )
        self.assertFalse(self.app._direct_hid_handover_waiting_for_neutral)
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

        self.app._on_direct_hid_report(1, b"\x00" * 6)

        self.assertFalse(self.app._direct_hid_handover_waiting_for_neutral)
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

    def test_raw_release_after_failed_handover_unblocks_physical_alias(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        raw_up = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=False,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=1,
            message=0x0101,
        )

        self.app._on_hid_tap_status(
            frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
            "hid_interception_armed",
        )
        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys:
            self.app._on_raw_physical_event(raw_down)
            self.app._on_raw_button_event("ok", True, "keyboard", "up")
            self.app._on_hid_tap_status(
                frida_compat.HidTapState.FAILED.value,
                "gadget_connection_closed",
            )
            self.app._on_raw_physical_event(raw_up)
            self.app._on_raw_button_event("ok", False, "keyboard", "up")

        release_keys.assert_called_once_with(("up",))
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

    def test_tap_arming_releases_a_windows_fallback_key_and_blocks_the_hold(self):
        self.app._direct_hid_interception_ready = False
        self.app._on_raw_button_event("up", True, "keyboard")

        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys:
            self.app._on_hid_tap_status(
                app_module.frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
                "hid_interception_armed",
            )

        release_keys.assert_called_once_with(("up",))
        self.assertEqual(self.app._raw_fallback_buttons_down, set())
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"up"})

        self.app._on_raw_button_event("up", False, "keyboard")
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

    def test_raw_fallback_stays_unmapped_if_armed_tap_fails_before_ready(self):
        self.app._direct_hid_interception_ready = False
        self.app._on_hid_tap_status(
            app_module.frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
            "hid_interception_armed",
        )
        self.app._on_hid_tap_status(
            app_module.frida_compat.HidTapState.FAILED.value,
            "gadget_connection_closed",
        )

        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            self.app._on_raw_button_event("ok", True, "hid")
            self.app._on_raw_button_event("ok", False, "keyboard")

        press.assert_not_called()
        release.assert_not_called()
        self.assertFalse(self.app._direct_hid_interception_armed)
        self.assertEqual(self.app._raw_fallback_buttons_down, set())

    def test_raw_fallback_hold_timeout_releases_windows_key_and_waits_for_up(self):
        self.app._direct_hid_interception_ready = False
        timers = []

        def timer_factory(_delay, callback):
            timer = _ManualTimer(callback)
            timers.append(timer)
            return timer

        self.app._raw_fallback_timer_factory = timer_factory
        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys, mock.patch.object(
            self.app._button_gestures, "press"
        ) as press:
            self.app._on_raw_button_event("up", True, "keyboard")
            timers[0].fire()
            self.app._on_raw_button_event("up", True, "keyboard")
            self.app._on_raw_button_event("up", False, "keyboard")

        release_keys.assert_called_once_with(("up",))
        press.assert_not_called()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

    def test_rearm_guard_never_treats_elapsed_time_as_a_release(self):
        self.app._input_rearm_blocked_buttons = {"ok"}

        with mock.patch.object(app_module.time, "monotonic", return_value=101.0), mock.patch.object(
            self.app._button_gestures, "press"
        ) as press:
            self.app._on_button_event("ok", True, event_source="hid_tap")

        press.assert_not_called()
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"ok"})
        self.app._on_button_event("ok", False, event_source="hid_tap")
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

        with mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_button_event("ok", True, event_source="hid_tap")
        press.assert_called_once_with("ok")

    def test_clean_handover_keeps_the_first_direct_press(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        usage = next(
            candidate
            for candidate, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        down_report = usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"

        self.app._on_hid_tap_status(
            frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
            "hid_interception_armed",
        )
        self.app._on_hid_tap_status(
            frida_compat.HidTapState.READY.value,
            "hid_interception_verified",
        )
        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures,
            "release",
        ) as release:
            self.app._on_direct_hid_report(1, down_report)
            self.app._on_direct_hid_report(1, b"\x00" * 6)

        press.assert_called_once_with("up")
        release.assert_called_once_with("up")

    def test_unknown_windows_state_quarantines_until_direct_neutral(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        self.app._raw_windows_key_down_query = mock.Mock(
            side_effect=OSError("state unavailable")
        )
        usage = next(
            candidate
            for candidate, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        down_report = usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"

        self.app._on_hid_tap_status(
            frida_compat.HidTapState.ATTACHED_WAITING_IO.value,
            "hid_interception_armed",
        )
        self.app._on_hid_tap_status(
            frida_compat.HidTapState.READY.value,
            "hid_interception_verified",
        )
        with mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_direct_hid_report(1, down_report)
            press.assert_not_called()
            self.app._on_direct_hid_report(1, b"\x00" * 6)
            self.app._on_direct_hid_report(1, down_report)

        press.assert_called_once_with("up")

    def test_direct_hid_report_emits_one_complete_hold(self):
        usage = next(
            usage
            for usage, button_id in app_module.frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        down_report = usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"
        up_report = b"\x00" * 6

        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            self.app._on_direct_hid_report(1, down_report)
            self.app._on_direct_hid_report(1, down_report)
            self.app._on_direct_hid_report(1, up_report)

        press.assert_called_once_with("up")
        release.assert_called_once_with("up")
        self.assertEqual(self.app._direct_hid_usages, set())

    def test_hid_trace_links_raw_reports_decisions_and_logical_edges(self):
        trace = self.app._diagnostic_trace
        trace.set_enabled(True)
        tap = frida_compat.RC003HidReportTap(
            self.app._on_direct_hid_report,
            enabled=False,
            diagnostic_trace=trace,
        )
        down = bytes.fromhex("010000350000000000")
        neutral = bytes.fromhex("010000000000000000")
        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            for report in (down, down, neutral, down, neutral):
                tap._handle_ioctl_output(report)
        trace.close()
        self.assertEqual(press.call_args_list, [mock.call("tv"), mock.call("tv")])
        self.assertEqual(release.call_args_list, [mock.call("tv"), mock.call("tv")])
        records = [json.loads(line) for line in trace.path.read_text().splitlines()]
        raw = [row for row in records if row["event"] == "hid_tap_report"]
        callbacks = [row for row in records if row["event"] == "hid_report"]
        decisions = [row for row in records if row["event"] == "hid_report_decision"]
        edges = [row for row in records if row["event"] == "button_edge"]
        self.assertEqual([row["tap_report_seq"] for row in raw], [1, 2, 3, 4, 5])
        self.assertEqual([row["forwarded"] for row in raw], [True, False, True, True, True])
        self.assertEqual(raw[0]["raw_hex"], down.hex())
        self.assertEqual(raw[1]["decision"], "unchanged")
        expected_ids = [row["hid_report_id"] for row in raw if row["forwarded"]]
        for rows in (callbacks, decisions, edges):
            self.assertEqual([row["hid_report_id"] for row in rows], expected_ids)
        self.assertEqual([row["resulting_usages"] for row in decisions], [[53], [], [53], []])
        self.assertEqual([row["callback_seq"] for row in callbacks], [1, 2, 3, 4])

    def test_hid_trace_records_ignored_callback_without_an_edge(self):
        trace = self.app._diagnostic_trace
        trace.set_enabled(True)
        self.app._direct_hid_interception_ready = False
        with mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_direct_hid_report(1, bytes.fromhex("350000000000"))
        trace.close()
        press.assert_not_called()
        records = [json.loads(line) for line in trace.path.read_text().splitlines()]
        decision = next(row for row in records if row["event"] == "hid_report_decision")
        self.assertEqual(decision["reason"], "tap_not_ready")
        self.assertEqual(decision["resulting_usages"], [])

    def test_direct_neutral_report_clears_handover_block(self):
        self.app._input_rearm_blocked_buttons = {"up", "ok"}

        self.app._on_direct_hid_report(1, b"\x00" * 6)

        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

    def test_direct_snapshot_clears_only_blocked_buttons_that_are_absent(self):
        up_usage = next(
            usage
            for usage, button_id in app_module.frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        self.app._input_rearm_blocked_buttons = {"up", "ok"}

        self.app._on_direct_hid_report(
            1,
            up_usage.to_bytes(2, "little") + b"\x00\x00\x00\x00",
        )

        self.assertEqual(self.app._input_rearm_blocked_buttons, {"up"})

    def test_same_hold_across_hid_tap_recovery_never_starts_twice(self):
        usage = next(
            candidate
            for candidate, button_id in app_module.frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        down_report = usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"
        neutral_report = b"\x00" * 6

        class ReadyTap:
            status = app_module.frida_compat.HidTapState.READY.value

        with mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_direct_hid_report(1, down_report)
            self.app._on_hid_tap_status(
                app_module.frida_compat.HidTapState.UNHEALTHY.value,
                "simulated_loss",
            )
            self.app._hid_report_tap = ReadyTap()
            with mock.patch.object(app_module.time, "monotonic", return_value=1000.0):
                self.app._on_direct_hid_report(1, down_report)
            self.app._on_direct_hid_report(1, neutral_report)
            self.app._on_direct_hid_report(1, down_report)

        self.assertEqual(press.call_args_list, [mock.call("up"), mock.call("up")])

    def test_raw_device_removal_cancels_all_button_state_and_reconnects(self):
        usage = next(
            usage
            for usage, button_id in app_module.frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "down"
        )
        self.app._direct_hid_usages = {usage}
        self.app._raw_fallback_buttons_down = {"up"}
        self.app._input_rearm_blocked_buttons = {"left"}
        self.app._direct_hid_interception_armed = True
        reconnects = []
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)

        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys, mock.patch.object(
            self.app._button_gestures, "reset"
        ) as gesture_reset, mock.patch.object(
            self.app._button_combos, "reset"
        ) as combo_reset:
            self.app._on_raw_input_device_removed()

        release_keys.assert_called_once_with(("up",))
        gesture_reset.assert_called_once_with()
        combo_reset.assert_called_once_with()
        self.assertEqual(reconnects, [True])
        self.assertEqual(self.app._direct_hid_usages, set())
        self.assertEqual(self.app._raw_fallback_buttons_down, set())
        self.assertEqual(
            self.app._input_rearm_blocked_buttons,
            {"down", "left", "up"},
        )
        self.assertFalse(self.app._direct_hid_interception_ready)
        self.assertFalse(self.app._direct_hid_interception_armed)

    def test_raw_device_removal_blocks_physical_alias_until_release(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        raw_up = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=False,
            button_id="down",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=1,
            message=0x0101,
        )
        self.app._supervisor.request_reconnect = lambda: None
        self.app._on_raw_physical_event(raw_down)

        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys:
            self.app._on_raw_input_device_removed()

        release_keys.assert_called_once_with(("up",))
        self.assertEqual(
            self.app._input_rearm_blocked_buttons,
            {"ok", "up"},
        )
        self.assertEqual(
            self.app._raw_fallback_release_debts,
            {
                raw_input_windows.physical_signature(raw_down): (
                    {"ok"},
                    {"up"},
                )
            },
        )

        self.app._on_raw_physical_event(raw_up)
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())
        self.assertEqual(self.app._raw_fallback_release_debts, {})

    def test_release_debt_accumulates_remapped_alias_across_two_recoveries(self):
        first_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        remapped_down = replace(first_down, button_id="down")
        remapped_up = replace(
            remapped_down,
            is_pressed=False,
            flags=1,
            message=0x0101,
        )
        signature = raw_input_windows.physical_signature(first_down)
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        self.app._supervisor.request_reconnect = lambda: None
        self.app._on_raw_physical_event(first_down)

        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys:
            self.app._on_raw_input_device_removed()
            self.app._on_raw_physical_event(remapped_down)
            self.app._on_raw_input_device_removed()

        self.assertEqual(release_keys.call_count, 2)
        release_keys.assert_has_calls([mock.call(("up",)), mock.call(("up",))])
        self.assertEqual(
            self.app._raw_fallback_release_debts,
            {signature: ({"ok", "down"}, {"up"})},
        )
        self.assertEqual(
            self.app._input_rearm_blocked_buttons,
            {"ok", "down", "up"},
        )

        self.app._on_raw_physical_event(remapped_up)

        self.assertEqual(self.app._raw_fallback_release_debts, {})
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())
        with mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_button_event("down", True)
        press.assert_called_once_with("down")

        with mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_button_event("ok", True)
        press.assert_called_once_with("ok")

    def test_raw_release_debt_waits_for_every_physical_signature(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        first_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        second_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x49,
            flags=0,
            message=0x0100,
        )
        first_up = replace(
            first_down,
            is_pressed=False,
            flags=1,
            message=0x0101,
        )
        second_up = replace(
            second_down,
            is_pressed=False,
            flags=1,
            message=0x0101,
        )
        self.app._supervisor.request_reconnect = lambda: None
        self.app._on_raw_physical_event(first_down)
        self.app._on_raw_physical_event(second_down)

        with mock.patch.object(win32_input, "send_key_combo_up") as release_keys:
            self.app._on_raw_input_device_removed()
            self.app._on_raw_input_corruption("keyboard_body_too_short")

        release_keys.assert_called_once_with(("up",))
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"ok", "up"})
        self.app._on_raw_physical_event(first_up)
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"ok", "up"})
        self.app._on_raw_physical_event(second_up)
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())
        self.assertEqual(self.app._raw_fallback_release_debts, {})

    def test_removed_custom_mapping_still_clears_release_debt(self):
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id=None,
            vkey=0x70,
            make_code=0x3B,
            flags=0,
            message=0x0100,
        )
        raw_up_without_mapping = replace(
            raw_down,
            is_pressed=False,
            button_id=None,
            flags=1,
            message=0x0101,
        )
        self.app._supervisor.request_reconnect = lambda: None
        self.app._on_raw_physical_event(raw_down)

        self.app._on_raw_input_device_removed()
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"ok"})
        self.app._on_raw_physical_event(raw_up_without_mapping)

        self.assertEqual(self.app._input_rearm_blocked_buttons, set())
        self.assertEqual(self.app._raw_fallback_release_debts, {})

    def test_release_debt_cannot_unblock_a_still_active_direct_button(self):
        raw_down = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="ok",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        raw_up = replace(
            raw_down,
            is_pressed=False,
            flags=1,
            message=0x0101,
        )
        up_usage = next(
            usage
            for usage, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        signature = raw_input_windows.physical_signature(raw_down)
        self.app._raw_fallback_release_debts[signature] = ({"ok"}, {"up"})
        self.app._input_rearm_blocked_buttons = {"ok", "up"}
        self.app._direct_hid_usages = {up_usage}

        self.app._on_raw_physical_event(raw_up)

        self.assertEqual(self.app._input_rearm_blocked_buttons, {"up"})
        self.assertEqual(self.app._raw_fallback_release_debts, {})

    def test_direct_report_revalidates_after_raw_collection_is_removed(self):
        usage = next(
            usage
            for usage, button_id in app_module.frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )

        class ReadyTap:
            status = app_module.frida_compat.HidTapState.READY.value

        self.app._hid_report_tap = ReadyTap()
        self.app._direct_hid_usages = {usage}
        self.app._supervisor.request_reconnect = lambda: None

        self.app._on_raw_input_device_removed()
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"up"})
        self.assertFalse(self.app._direct_hid_interception_ready)

        self.app._on_direct_hid_report(1, b"\x00" * 6)

        self.assertTrue(self.app._direct_hid_interception_ready)
        self.assertTrue(self.app._direct_hid_interception_armed)
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())

    def test_tap_failure_serializes_stale_release_against_final_report(self):
        usage = next(
            usage
            for usage, button_id in app_module.frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        self.app._direct_hid_usages = {usage}
        status_started = threading.Event()
        original_set_runtime_input_state = self.app._set_runtime_input_state

        def record_status_start(**kwargs):
            status_started.set()
            original_set_runtime_input_state(**kwargs)

        self.app._set_runtime_input_state = record_status_start
        with mock.patch.object(self.app._button_gestures, "reset") as reset:
            with self.app._input_arbitration_lock:
                worker = threading.Thread(
                    target=self.app._on_hid_tap_status,
                    args=(
                        app_module.frida_compat.HidTapState.UNHEALTHY.value,
                        "socket_lost",
                    ),
                )
                worker.start()
                self.assertTrue(status_started.wait(1.0))
                worker.join(timeout=0.1)
                self.assertTrue(worker.is_alive())
                self.assertEqual(self.app._direct_hid_usages, {usage})

            worker.join(timeout=1.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(self.app._direct_hid_usages, set())
        reset.assert_called_once_with()
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"up"})


class VoiceMappingProductBoundaryTests(_AppWiringTestCase):
    def _save_bindings(self, bindings):
        config.save_key_bindings(self.app._bindings_path, bindings)
        self.app._reload_settings_if_changed()

    def test_non_mic_voice_mapping_is_disabled_as_a_whole_button(self):
        bindings = config.default_key_bindings()
        bindings["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.VOICE_HOLD
        ).to_dict()
        bindings["secondary_bindings"]["up"] = {
            "double_click": key_mapping.ButtonAction(
                key_mapping.ActionKind.ARROW_DOWN
            ).to_dict()
        }
        self._save_bindings(bindings)

        with mock.patch.object(win32_input, "send_voice_key_combo_down") as voice, mock.patch.object(
            win32_input, "send_arrow_down"
        ) as secondary:
            self.app._on_button_event("up", True, event_source="hid_tap")
            self.app._on_button_event("up", False, event_source="hid_tap")
            self.app._on_button_trigger(
                "up", app_module.button_gesture.ButtonTrigger.DOUBLE_CLICK
            )

        self.assertEqual(self.app._removed_voice_bindings, {"up": "voice_hold"})
        voice.assert_not_called()
        secondary.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_old_toggle_mapping_disables_mic_and_its_secondary_gestures(self):
        bindings = config.default_key_bindings()
        bindings["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.VOICE_TOGGLE
        ).to_dict()
        bindings["secondary_bindings"]["mic"] = {
            "long_press": key_mapping.ButtonAction(
                key_mapping.ActionKind.ARROW_UP
            ).to_dict()
        }
        self._save_bindings(bindings)

        with mock.patch.object(win32_input, "send_voice_key_combo_down") as voice, mock.patch.object(
            win32_input, "send_arrow_up"
        ) as secondary:
            self.app._on_button_event("mic", True)
            self.app._on_button_event("mic", False)
            self.app._on_button_trigger(
                "mic", app_module.button_gesture.ButtonTrigger.LONG_PRESS
            )

        self.assertEqual(self.app._removed_voice_bindings, {"mic": "voice_toggle"})
        voice.assert_not_called()
        secondary.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_secondary_voice_mapping_disables_the_whole_button(self):
        bindings = config.default_key_bindings()
        bindings["secondary_bindings"]["left"] = {
            "double_click": key_mapping.ButtonAction(
                key_mapping.ActionKind.VOICE_HOLD
            ).to_dict()
        }
        self._save_bindings(bindings)

        with mock.patch.object(win32_input, "send_arrow_left") as primary:
            self.app._on_button_event("left", True, event_source="hid_tap")
            self.app._on_button_event("left", False, event_source="hid_tap")

        self.assertEqual(self.app._removed_voice_bindings, {"left": "voice_hold"})
        primary.assert_not_called()
        self.assertFalse(
            self.app._is_button_action_configured(
                "left", app_module.button_gesture.ButtonTrigger.SINGLE_CLICK
            )
        )

    def test_reselecting_an_ordinary_action_clears_the_removed_marker(self):
        legacy = config.default_key_bindings()
        legacy["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.VOICE_HOLD
        ).to_dict()
        self._save_bindings(legacy)
        self.assertIn("up", self.app._removed_voice_bindings)

        refreshed = config.default_key_bindings()
        refreshed["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ARROW_UP
        ).to_dict()
        self._save_bindings(refreshed)

        with mock.patch.object(win32_input, "send_arrow_up") as action:
            self.app._on_button_event("up", True, event_source="hid_tap")
            self.app._on_button_event("up", False, event_source="hid_tap")

        self.assertNotIn("up", self.app._removed_voice_bindings)
        action.assert_called_once_with()

    def test_physical_mic_hold_release_sends_one_down_and_one_up(self):
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ):
            self.app._on_button_event("mic", True, event_source="hid")
            self.app._on_button_event("mic", False, event_source="hid")

        self.assertEqual(
            calls,
            [("down", DEFAULT_VOICE_TOKENS), ("up", DEFAULT_VOICE_TOKENS)],
        )
        self.assertFalse(self.app._voice_shortcut.controller.active)











    def test_audio_lifecycle_fallback_works_without_a_physical_edge(self):
        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ):
            self.app._on_control_event(AudioStarted(session_id=1))
            self.app._on_control_event(AudioStopped())

        self.assertEqual(
            calls,
            [("down", DEFAULT_VOICE_TOKENS), ("up", DEFAULT_VOICE_TOKENS)],
        )
        self.assertFalse(self.app._voice_shortcut.controller.active)

    def test_physical_mic_release_failure_retains_state_and_reconnects(self):
        reconnect_calls = []
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(1)

        with mock.patch.object(win32_input, "send_voice_key_combo_down"), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=OSError("simulated release failure"),
        ):
            self.app._on_button_event("mic", True, event_source="hid")
            self.app._on_button_event("mic", False, event_source="hid")

        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.assertEqual(reconnect_calls, [1])

    def test_mic_normal_mapping_dispatches_once_and_rejects_unsolicited_voice(self):
        self.app._bindings["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ARROW_UP
        ).to_dict()
        actions = []
        with mock.patch.object(
            win32_input,
            "send_arrow_up",
            side_effect=lambda: actions.append("up"),
        ), mock.patch.object(win32_input, "send_voice_key_combo_down") as voice:
            self.app._on_button_event("mic", True, event_source="hid_tap")
            self.app._on_control_event(MicButtonPressed())
            self.app._on_control_event(AudioStarted(session_id=1))
            self.app._on_button_event("mic", False, event_source="hid_tap")

        self.assertEqual(actions, ["up"])
        voice.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_close_calls, 1)


    def test_ordinary_mic_same_source_next_press_is_not_suppressed(self):
        self.app._bindings["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ARROW_UP
        ).to_dict()
        actions = []
        with mock.patch.object(
            win32_input,
            "send_arrow_up",
            side_effect=lambda: actions.append("up"),
        ):
            self.app._on_button_event("mic", True, event_source="hid_tap")
            self.app._on_button_event("mic", False, event_source="hid_tap")
            self.app._on_button_event("mic", True, event_source="hid_tap")
            self.app._on_button_event("mic", False, event_source="hid_tap")

        self.assertEqual(actions, ["up", "up"])

    def test_stale_ordinary_mic_source_cannot_block_the_next_press(self):
        self.app._bindings["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ARROW_UP
        ).to_dict()
        clock = [100.0]
        actions = []

        with mock.patch.object(
            app_module.time,
            "monotonic",
            side_effect=lambda: clock[0],
        ), mock.patch.object(
            win32_input,
            "send_arrow_up",
            side_effect=lambda: actions.append("up"),
        ):
            self.app._on_button_event("mic", True, event_source="hid")
            self.app._on_button_event("mic", True, event_source="hid_tap")
            clock[0] += app_module._ORDINARY_MIC_SOURCE_STALE_SECONDS + 0.01
            self.app._on_button_event("mic", True, event_source="hid")
            self.app._on_button_event("mic", False, event_source="hid")

        self.assertEqual(actions, ["up", "up"])
        self.assertEqual(self.app._ordinary_mic_sources_down, set())
        self.assertFalse(self.app._ordinary_mic_gesture_active)

    def test_non_mic_legacy_voice_data_is_removed_from_runtime_bindings(self):
        bindings = config.default_key_bindings()
        bindings["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ESCAPE
        ).to_dict()
        bindings["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.VOICE_HOLD
        ).to_dict()
        self._save_bindings(bindings)

        self.assertIn("up", self.app._removed_voice_bindings)

    def test_active_voice_mapping_reload_is_deferred_until_release(self):
        with mock.patch.object(win32_input, "send_voice_key_combo_down"), mock.patch.object(
            win32_input, "send_voice_key_combo_up"
        ):
            self.app._on_button_event("mic", True, event_source="hid")
            refreshed = config.default_key_bindings()
            refreshed["bindings"]["mic"] = key_mapping.ButtonAction(
                key_mapping.ActionKind.ESCAPE
            ).to_dict()
            config.save_key_bindings(self.app._bindings_path, refreshed)
            self.app._reload_settings_if_changed()
            self.assertIsNotNone(self.app._pending_bindings)

            self.app._on_button_event("mic", False, event_source="hid")

        self.assertIsNone(self.app._pending_bindings)
        self.assertEqual(
            self.app._bindings["bindings"]["mic"]["kind"],
            key_mapping.ActionKind.ESCAPE.value,
        )

    def test_ordinary_mic_release_finishes_before_voice_mapping_applies(self):
        self.app._bindings["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ARROW_UP
        ).to_dict()

        with mock.patch.object(win32_input, "send_arrow_up"):
            self.app._on_button_event("mic", True, event_source="hid")

            refreshed = config.default_key_bindings()
            config.save_key_bindings(self.app._bindings_path, refreshed)
            self.app._reload_settings_if_changed()
            self.assertIsNotNone(self.app._pending_bindings)

            self.app._on_button_event("mic", False, event_source="hid")

        self.assertEqual(self.app._ordinary_mic_sources_down, set())
        self.assertFalse(self.app._ordinary_mic_gesture_active)
        self.assertIsNone(self.app._pending_bindings)
        self.assertEqual(
            self.app._bindings["bindings"]["mic"]["kind"],
            key_mapping.ActionKind.VOICE_HOLD.value,
        )

    def test_detected_removed_voice_button_reports_but_does_not_execute(self):
        bindings = config.default_key_bindings()
        bindings["bindings"]["up"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.VOICE_HOLD
        ).to_dict()
        self._save_bindings(bindings)
        request = key_detection_bridge.request_detection(self.app._config_root)

        with mock.patch.object(win32_input, "send_voice_key_combo_down") as voice:
            self.app._on_button_event("up", True, event_source="hid_tap")
            self.app._on_button_event("up", False, event_source="hid_tap")

        self.assertEqual(key_detection_bridge.poll_detection(request), "up")
        voice.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)


class LiveBridgeKeyDetectionTests(_AppWiringTestCase):
    def test_next_ordinary_button_is_reported_and_its_mapping_is_suppressed(self):
        request = key_detection_bridge.request_detection(self.app._config_root)
        with mock.patch.object(self.app._button_gestures, "press") as press, mock.patch.object(
            self.app._button_gestures, "release"
        ) as release:
            self.app._on_button_event("back", True)
            self.app._on_button_event("back", False)

        self.assertEqual(key_detection_bridge.poll_detection(request), "back")
        press.assert_not_called()
        release.assert_not_called()
        self.assertEqual(self.app._key_detection_suppressed_buttons, set())

    def test_raw_keyboard_fallback_can_feed_detection_before_mapping_bypass(self):
        self.app._direct_hid_interception_ready = False
        request = key_detection_bridge.request_detection(self.app._config_root)

        with mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_raw_button_event("up", True, "keyboard")
            self.app._on_raw_button_event("up", False, "keyboard")

        self.assertEqual(key_detection_bridge.poll_detection(request), "up")
        press.assert_not_called()
        self.assertEqual(self.app._raw_fallback_buttons_down, set())

    def test_detected_mic_button_never_triggers_host_or_device_voice(self):
        request = key_detection_bridge.request_detection(self.app._config_root)
        with mock.patch.object(win32_input, "send_voice_key_combo_down") as hotkey:
            self.app._on_button_event("mic", True)
            self.app._on_button_event("mic", False)

        self.assertEqual(key_detection_bridge.poll_detection(request), "mic")
        hotkey.assert_not_called()
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)
        self.assertEqual(self.app._ble_session.mic_close_calls, 0)





    def test_atvv_first_detection_expires_and_next_normal_press_triggers_voice(self):
        clock = [100.0]
        request = key_detection_bridge.request_detection(self.app._config_root)
        hotkey_calls = []
        with mock.patch.object(
            app_module.time,
            "monotonic",
            side_effect=lambda: clock[0],
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: hotkey_calls.append(tokens),
        ):
            self.app._on_control_event(MicButtonPressed())
            self.app._on_control_event(AudioStarted(session_id=1))
            self.app._on_control_event(AudioStopped())

            clock[0] += app_module._KEY_DETECTION_MIC_RELEASE_GRACE_SECONDS + 0.01
            self.app._on_button_event("mic", True, event_source="hid")

        self.assertEqual(key_detection_bridge.poll_detection(request), "mic")
        self.assertEqual(hotkey_calls, [DEFAULT_VOICE_TOKENS])
        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.assertEqual(self.app._ble_session.mic_open_calls, 0)

    def test_detection_suppression_timeout_allows_a_later_real_press(self):
        self.app._key_detection_suppressed_buttons = {"back"}
        self.app._key_detection_suppression_deadlines = {"back": 100.0}

        with mock.patch.object(app_module.time, "monotonic", return_value=101.0), mock.patch.object(
            key_detection_bridge,
            "publish_next_button",
            return_value=False,
        ), mock.patch.object(self.app._button_gestures, "press") as press:
            self.app._on_button_event("back", True, event_source="hid_tap")

        press.assert_called_once_with("back")
        self.assertEqual(self.app._key_detection_suppressed_buttons, set())
        self.app._on_button_event("back", False, event_source="hid_tap")


class PlaybackWriteFailureTests(_AppWiringTestCase):
    """XRBM-014 review round 2 P1 #6: a playback write failure must fail
    closed (discard the sink) and request a reconnect, not log indefinitely
    while the device keeps streaming.
    """

    def test_write_failure_requests_reconnect_and_cleanup_closes_sink(self):
        sink = _FakePlaybackSink(fail_write=True)
        self.app._voice_audio.sink = sink
        self.app._voice_pcm_forwarding_enabled = True
        reconnect_calls = []
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(1)

        self.app._on_pcm_frame([0, 0])
        result = self._flush_playback()

        self.assertTrue(result.completed)
        self.assertIsInstance(result.error, OSError)
        self.assertFalse(sink.closed)
        self.assertIs(self.app._voice_audio.sink, sink)
        self.assertEqual(reconnect_calls, [1])

        _run(self.app._cleanup_once())
        self.assertTrue(sink.closed)
        self.assertIsNone(self.app._voice_audio.sink)

    def test_write_success_does_not_touch_playback_or_reconnect(self):
        self.app._voice_pcm_forwarding_enabled = True
        reconnect_calls = []
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(1)

        self.app._on_pcm_frame([0, 0])
        self.assertTrue(self._flush_playback().ok)

        self.assertIsNotNone(self.app._voice_audio.sink)
        self.assertEqual(reconnect_calls, [])

    def test_write_success_logs_the_latest_playback_timing_snapshot(self):
        class TimedSink(_FakePlaybackSink):
            def timing_snapshot(self):
                return app_module.audio_playback.PlaybackTimingSnapshot(
                    open_elapsed_ms=12.0,
                    last_write_elapsed_ms=2.5,
                    max_write_elapsed_ms=3.5,
                    write_count=1,
                    underflow_count=2,
                )

        self.app._voice_audio.sink = TimedSink()
        self.app._voice_pcm_forwarding_enabled = True

        with self.assertLogs(self.app._logger, level="INFO") as captured:
            self.app._on_pcm_frame([1, 2, 3])
            self.assertTrue(self._flush_playback().ok)

        self.assertIn(
            "write_ms=2.50 max_write_ms=3.50 underflows=2",
            "\n".join(captured.output),
        )

    def test_pcm_enqueue_does_not_wait_for_a_blocking_sink_write(self):
        write_started = threading.Event()
        release_write = threading.Event()

        class BlockingSink(_FakePlaybackSink):
            def write(self, samples):
                write_started.set()
                release_write.wait(2.0)
                super().write(samples)

        self.app._voice_audio.sink = BlockingSink()
        self.app._voice_pcm_forwarding_enabled = True

        started = time.monotonic()
        self.app._on_pcm_frame([1, 2, 3])
        elapsed = time.monotonic() - started

        self.assertTrue(write_started.wait(1.0))
        self.assertLess(elapsed, 0.1)
        release_write.set()
        self.assertTrue(self._flush_playback().ok)

    def test_audio_stop_waits_for_queued_pcm_before_releasing_hotkey(self):
        write_started = threading.Event()
        release_write = threading.Event()
        key_up_calls = []

        class BlockingSink(_FakePlaybackSink):
            def write(self, samples):
                write_started.set()
                release_write.wait(2.0)
                super().write(samples)

        self.app._voice_audio.sink = BlockingSink()
        self.app._voice_shortcut.controller.on_mic_button_pressed()
        self.app._voice_audio_stream_active = True
        self.app._voice_audio_stop_processed = False
        self.app._voice_pcm_forwarding_enabled = True
        self.app._on_pcm_frame([1, 2, 3])
        self.assertTrue(write_started.wait(1.0))

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: key_up_calls.append(tokens),
        ):
            stop_thread = threading.Thread(
                target=self.app._on_control_event,
                args=(AudioStopped(),),
            )
            stop_thread.start()
            time.sleep(0.05)
            self.assertTrue(stop_thread.is_alive())
            self.assertEqual(key_up_calls, [])
            release_write.set()
            stop_thread.join(1.0)

        self.assertFalse(stop_thread.is_alive())
        self.assertEqual(key_up_calls, [DEFAULT_VOICE_TOKENS])

    def test_full_playback_queue_disables_forwarding_and_requests_reconnect(self):
        write_started = threading.Event()
        release_write = threading.Event()
        reconnect_calls = []
        sink = _FakePlaybackSink()

        def write(samples):
            write_started.set()
            release_write.wait(2.0)
            self.app._voice_audio.write_frame(sink, samples)

        self.app._voice_audio.sink = sink
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(1)
        writer = app_module.audio_playback_worker.PlaybackWriteWorker(
            write,
            self.app._voice_audio.on_worker_error,
            max_pending_frames=1,
        )
        writer.start()
        self.app._voice_audio.writer = writer
        self.app._voice_pcm_forwarding_enabled = True
        self.app._on_pcm_frame([1])
        self.assertTrue(write_started.wait(1.0))
        self.app._on_pcm_frame([2])
        self.app._on_pcm_frame([3])

        self.assertFalse(self.app._voice_pcm_forwarding_enabled)
        self.assertEqual(reconnect_calls, [1])
        self.assertIsInstance(
            writer.failure,
            app_module.audio_playback_worker.PlaybackBackpressureError,
        )
        release_write.set()
        self.assertTrue(self._flush_playback().completed)

    def test_no_playback_open_is_a_silent_no_op(self):
        self.app._voice_audio.sink = None
        self.app._voice_pcm_forwarding_enabled = True
        reconnect_calls = []
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(1)

        self.app._on_pcm_frame([0, 0])  # must not raise

        self.assertEqual(reconnect_calls, [])

    def test_ordinary_mic_unsolicited_audio_never_reaches_existing_sink(self):
        sink = self.app._voice_audio.sink
        self.app._bindings["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ESCAPE
        ).to_dict()

        self.app._on_control_event(AudioStarted(session_id=1))
        self.app._on_pcm_frame([1, 2, 3])

        self.assertEqual(sink.write_calls, [])
        self.assertFalse(self.app._voice_pcm_forwarding_enabled)
        self.assertEqual(self.app._ble_session.mic_close_calls, 1)


class CrossThreadReconnectTests(_AppWiringTestCase):
    """ble_transport_winrt.py invokes _on_pcm_frame on its own dedicated
    worker thread, never the event-loop thread - a playback failure there
    must still correctly reach request_reconnect().
    """

    def test_on_pcm_frame_failure_from_a_real_worker_thread_requests_reconnect(self):
        self.app._voice_audio.sink = _FakePlaybackSink(fail_write=True)
        self.app._voice_pcm_forwarding_enabled = True
        reconnect_calls = []
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(
            threading.current_thread()
        )

        worker = threading.Thread(target=self.app._on_pcm_frame, args=([0, 0],))
        worker.start()
        worker.join(timeout=2.0)
        self._flush_playback()

        self.assertEqual(len(reconnect_calls), 1)
        self.assertNotEqual(reconnect_calls[0], threading.main_thread())


class InputLifecycleTests(_AppWiringTestCase):
    def test_input_channels_start_before_the_ble_supervisor(self):
        calls = []
        self.assertIs(app_module.element_navigation_runtime._diagnostic_trace,
                      self.app._diagnostic_trace)

        class Supervisor:
            async def run_forever(self):
                calls.append("supervisor")

        self.app._supervisor = Supervisor()
        with mock.patch.object(
            self.app,
            "_start_input_channels",
            side_effect=lambda: calls.append("input_start"),
        ), mock.patch.object(
            self.app,
            "_stop_input_channels",
            side_effect=lambda: calls.append("input_stop"),
        ):
            self._loop.run_until_complete(self.app.run_forever())

        self.assertEqual(calls, ["input_start", "supervisor", "input_stop"])
        self.assertIsNone(app_module.element_navigation_runtime._diagnostic_trace)

    def test_stock_xiaomi_only_observes_windows_keys(self):
        with mock.patch.object(app_module.xiaomi_input_recovery_windows, "enhanced_keys_bound",
                               return_value=False), \
             mock.patch.object(self.app, "_start_hid_listener") as raw, \
             mock.patch.object(self.app, "_start_hid_report_tap") as legacy, \
             mock.patch.object(self.app, "_start_voice_key_physicalizer") as hook, \
             mock.patch.object(self.app, "_arm_raw_fallback_hold_guard_locked") as arm:
            self.app._start_input_channels()
            self.app._on_raw_physical_event(raw_input_windows.RawInputEvent(
                source="keyboard", is_pressed=True, button_id="up", windows_button_id="up",
            ))
            self.app._on_raw_button_event("up", True, "keyboard", "up")
            self.app._on_raw_button_event("up", False, "keyboard", "up")
        raw.assert_called_once_with()
        legacy.assert_not_called()
        hook.assert_not_called()
        arm.assert_not_called()
        self.assertFalse(self.app._raw_fallback_physical_buttons_down)
        self.assertEqual(self.app._runtime_hid_tap_state, "system_keys")

    def test_enhanced_xiaomi_uses_only_the_selected_driver(self):
        with mock.patch.object(app_module.xiaomi_input_recovery_windows, "enhanced_keys_bound",
                               return_value=True) as binding, \
             mock.patch.object(app_module.quarbor_input_windows, "QuarborReceiver") as receiver, \
             mock.patch.object(raw_input_windows, "RawInputButtonListener") as raw, \
             mock.patch.object(raw_input_windows, "enumerate_matching_device_paths") as enumerate_paths, \
             mock.patch.object(self.app, "_start_hid_report_tap") as legacy:
            self.app._start_input_channels()
        binding.assert_called_once_with(self.app._selected_remote_key)
        receiver.assert_called_once_with(self.app._selected_remote_key,
                                        self.app._on_direct_hid_report, self.app._on_hid_tap_status)
        receiver.return_value.start.assert_called_once_with()
        raw.return_value.start.assert_called_once_with(None)
        raw.return_value.set_raw_event_callback.assert_not_called()
        enumerate_paths.assert_not_called()
        legacy.assert_not_called()
        self.assertEqual(self.app._runtime_raw_input_state, "quarbor")
        self.app._hid_report_tap = None
        self.app._hid_listener = None

    def test_unavailable_voice_physicalizer_degrades_without_losing_owner_state(self):
        timers = []

        class UnavailablePhysicalizer:
            is_running = False

            def start(self):
                raise (
                    app_module.voice_key_physicalizer_windows.
                    VoiceKeyPhysicalizerUnavailableError("unavailable")
                )

        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
            UnavailablePhysicalizer,
        ):
            self.app._voice_key_physicalizer_timer_factory = (
                lambda _delay, callback: timers.append(_ManualTimer(callback))
                or timers[-1]
            )
            self.app._start_voice_key_physicalizer()

        self.assertIsNone(self.app._voice_key_physicalizer)
        self.assertFalse(self.app._voice_key_physicalizer_ready)
        self.assertEqual(self.app._runtime_voice_key_physicalizer_state, "failed")
        self.assertEqual(len(timers), 1)

    def test_still_running_voice_physicalizer_is_retained_for_shutdown(self):
        class StuckPhysicalizer:
            is_running = True

            def start(self):
                raise (
                    app_module.voice_key_physicalizer_windows.
                    VoiceKeyPhysicalizerUnavailableError("stuck")
                )

        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
            StuckPhysicalizer,
        ), self.assertRaises(
            app_module.voice_key_physicalizer_windows.
            VoiceKeyPhysicalizerUnavailableError
        ):
            self.app._start_voice_key_physicalizer()

        self.assertIsInstance(
            self.app._voice_key_physicalizer,
            StuckPhysicalizer,
        )

    def test_ready_then_immediate_exit_never_publishes_ready(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer(immediate_exit=True)
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
            return_value=physicalizer,
        ):
            self.app._start_voice_key_physicalizer()

        self.assertFalse(self.app._voice_key_physicalizer_ready)
        self.assertEqual(
            self.app._runtime_voice_key_physicalizer_state,
            "recovering",
        )
        self.assertEqual(len(timers), 1)

    def test_repeated_start_failures_keep_one_recovery_timer(self):
        timers = []
        instances = []

        def build_physicalizer():
            instance = _FakeVoicePhysicalizer(
                start_error=(
                    app_module.voice_key_physicalizer_windows.
                    VoiceKeyPhysicalizerUnavailableError("failed")
                )
            )
            instances.append(instance)
            return instance

        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
            side_effect=build_physicalizer,
        ):
            self.app._start_voice_key_physicalizer()
            with self.app._voice_key_physicalizer_lifecycle_lock:
                self.app._schedule_voice_key_physicalizer_recovery_locked()
            self.assertEqual(len(timers), 1)
            timers[0].fire()

        self.assertEqual(len(instances), 2)
        self.assertEqual(len(timers), 2)
        self.assertIsNone(self.app._voice_key_physicalizer)

    def test_normal_shutdown_cancels_recovery_and_never_restarts(self):
        timers = []
        instances = []

        def build_physicalizer():
            instance = _FakeVoicePhysicalizer(
                start_error=(
                    app_module.voice_key_physicalizer_windows.
                    VoiceKeyPhysicalizerUnavailableError("failed")
                )
            )
            instances.append(instance)
            return instance

        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
            side_effect=build_physicalizer,
        ):
            self.app._start_voice_key_physicalizer()
            self.app._stop_input_channels()
            timers[0].fire()

        self.assertEqual(len(instances), 1)
        self.assertTrue(timers[0].cancelled)
        self.assertEqual(
            self.app._runtime_voice_key_physicalizer_state,
            "stopped",
        )

    def test_stale_recovery_timer_cannot_stop_replacement_generation(self):
        timers = []
        old = _FakeVoicePhysicalizer(accepts_new_down=False)
        old.is_running = True
        self.app._voice_key_physicalizer = old
        self.app._voice_key_physicalizer_generation = 1
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._voice_key_physicalizer_lifecycle_lock:
            self.app._schedule_voice_key_physicalizer_recovery_locked()

        replacement = _FakeVoicePhysicalizer(accepts_new_down=False)
        replacement.is_running = True
        self.app._voice_key_physicalizer = replacement
        self.app._voice_key_physicalizer_generation = 2
        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
        ) as build:
            timers[0].fire()

        self.assertEqual(replacement.stop_calls, 0)
        self.assertIs(self.app._voice_key_physicalizer, replacement)
        build.assert_not_called()

    def test_required_confirmation_failure_closes_admission_and_schedules_recovery(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer(accepts_new_down=False)
        physicalizer.is_running = True
        self.app._voice_key_physicalizer = physicalizer
        self.app._voice_key_physicalizer_generation = 7
        self.app._voice_key_physicalizer_ready = True
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        snapshot = mock.Mock(
            generation=11,
            receipt_callback_entry_delta=0,
            receipt_marker_callback_delta=0,
        )
        snapshot.trace_fields.return_value = {}

        self.app._on_voice_key_physicalizer_health_failure(
            physicalizer,
            7,
            "required_confirmation_timeout",
            snapshot,
        )

        self.assertFalse(self.app._voice_key_physicalizer_ready)
        self.assertEqual(
            self.app._runtime_voice_key_physicalizer_state,
            "recovering",
        )
        self.assertEqual(len(timers), 1)

    def test_tracking_lost_owner_still_running_never_republishes_ready(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer()
        physicalizer.is_running = True
        self.app._voice_key_physicalizer = physicalizer
        self.app._voice_key_physicalizer_generation = 8
        self.app._voice_key_physicalizer_lost_generation = 8
        self.app._voice_key_physicalizer_ready = False
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._voice_key_physicalizer_lifecycle_lock:
            self.app._schedule_voice_key_physicalizer_recovery_locked()

        timers[0].fire()

        self.assertFalse(self.app._voice_key_physicalizer_ready)
        self.assertEqual(physicalizer.stop_calls, 0)
        self.assertEqual(len(timers), 2)

    def test_degraded_owner_waits_for_cleanup_then_restarts_once(self):
        timers = []
        old = _FakeVoicePhysicalizer(accepts_new_down=False)
        old.is_running = True
        replacement = _FakeVoicePhysicalizer()
        self.app._voice_key_physicalizer = old
        self.app._voice_key_physicalizer_generation = 4
        self.app._voice_key_physicalizer_ready = False
        self.app._voice_shortcut.pending_tokens = ("ralt",)
        self.app._voice_key_physicalizer_degraded_retry_deadline = (
            time.monotonic() + 10.0
        )
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._voice_key_physicalizer_lifecycle_lock:
            self.app._schedule_voice_key_physicalizer_recovery_locked()

        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
            return_value=replacement,
        ) as build:
            timers[0].fire()
            self.assertEqual(old.stop_calls, 0)
            self.assertEqual(len(timers), 2)
            self.app._voice_shortcut.pending_tokens = None
            timers[1].fire()

        self.assertEqual(old.stop_calls, 1)
        self.assertEqual(replacement.start_calls, 1)
        self.assertIs(self.app._voice_key_physicalizer, replacement)
        self.assertTrue(self.app._voice_key_physicalizer_ready)
        build.assert_called_once_with()

    def test_persistent_cleanup_debt_enters_failed_state_without_restart_loop(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer(accepts_new_down=False)
        physicalizer.is_running = True
        self.app._voice_key_physicalizer = physicalizer
        self.app._voice_key_physicalizer_generation = 3
        self.app._voice_key_physicalizer_ready = False
        self.app._voice_shortcut.pending_tokens = ("ralt",)
        self.app._voice_key_physicalizer_degraded_retry_deadline = (
            time.monotonic() - 0.1
        )
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._voice_key_physicalizer_lifecycle_lock:
            self.app._schedule_voice_key_physicalizer_recovery_locked()

        timers[0].fire()

        self.assertEqual(physicalizer.stop_calls, 0)
        self.assertEqual(len(timers), 1)
        self.assertEqual(
            self.app._runtime_voice_key_physicalizer_state,
            "failed",
        )

    def test_late_direct_key_up_resumes_failed_degraded_owner_recovery(self):
        timers = []
        old = _FakeVoicePhysicalizer(accepts_new_down=False)
        old.is_running = True
        replacement = _FakeVoicePhysicalizer()
        self.app._voice_key_physicalizer = old
        self.app._voice_key_physicalizer_generation = 9
        self.app._voice_key_physicalizer_ready = False
        self.app._voice_key_physicalizer_degraded_retry_deadline = (
            time.monotonic() - 0.1
        )
        self.app._voice_shortcut.pending_tokens = None
        self.app._voice_shortcut.controller.on_mic_button_pressed()
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._voice_key_physicalizer_lifecycle_lock:
            self.app._schedule_voice_key_physicalizer_recovery_locked()

        timers[0].fire()

        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.assertIsNone(self.app._voice_shortcut.pending_tokens)
        self.assertEqual(
            self.app._runtime_voice_key_physicalizer_state,
            "failed",
        )
        self.assertEqual(len(timers), 1)

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
        ) as send_up, mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
        ) as send_down, mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
            return_value=replacement,
        ):
            with self.app._voice_shortcut.lock:
                self.assertTrue(
                    self.app._release_hold_voice_on_physical_release_locked(
                        "late physical release"
                    )
                )
            self.assertEqual(len(timers), 2)
            timers[1].fire()

        send_up.assert_called_once_with(DEFAULT_VOICE_TOKENS)
        send_down.assert_not_called()
        self.assertEqual(old.stop_calls, 1)
        self.assertEqual(replacement.start_calls, 1)
        self.assertEqual(replacement.stop_calls, 0)
        self.assertIs(self.app._voice_key_physicalizer, replacement)
        self.assertTrue(self.app._voice_key_physicalizer_ready)

    def test_replacement_start_failure_replaces_retired_generation_timer(self):
        timers = []
        retired = _FakeVoicePhysicalizer(accepts_new_down=False)
        failed_replacement = _FakeVoicePhysicalizer(
            start_error=(
                app_module.voice_key_physicalizer_windows.
                VoiceKeyPhysicalizerUnavailableError("failed")
            )
        )
        ready_replacement = _FakeVoicePhysicalizer()
        self.app._voice_key_physicalizer = retired
        self.app._voice_key_physicalizer_generation = 12
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._voice_key_physicalizer_lifecycle_lock:
            self.app._schedule_voice_key_physicalizer_recovery_locked()
        retired_callback = timers[0].callback

        retired.is_running = False
        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
            side_effect=[failed_replacement, ready_replacement],
        ):
            self.app._start_voice_key_physicalizer(recovering=True)
            self.assertTrue(timers[0].cancelled)
            self.assertEqual(len(timers), 2)
            self.assertIs(
                self.app._voice_key_physicalizer_retry_timer,
                timers[1],
            )

            retired_callback()
            self.assertIs(
                self.app._voice_key_physicalizer_retry_timer,
                timers[1],
            )
            timers[1].fire()
            retired_callback()

        self.assertEqual(failed_replacement.start_calls, 1)
        self.assertEqual(ready_replacement.start_calls, 1)
        self.assertEqual(ready_replacement.stop_calls, 0)
        self.assertIs(self.app._voice_key_physicalizer, ready_replacement)
        self.assertTrue(self.app._voice_key_physicalizer_ready)

    def test_failed_degraded_owner_stop_never_starts_replacement(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer(
            accepts_new_down=False,
            stop_error=RuntimeError("stuck"),
        )
        physicalizer.is_running = True
        self.app._voice_key_physicalizer = physicalizer
        self.app._voice_key_physicalizer_generation = 5
        self.app._voice_key_physicalizer_ready = False
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._voice_key_physicalizer_lifecycle_lock:
            self.app._schedule_voice_key_physicalizer_recovery_locked()

        with mock.patch.object(
            app_module.voice_key_physicalizer_windows,
            "VoiceKeyPhysicalizer",
        ) as build:
            timers[0].fire()

        self.assertEqual(physicalizer.stop_calls, 1)
        self.assertIs(self.app._voice_key_physicalizer, physicalizer)
        self.assertEqual(
            self.app._runtime_voice_key_physicalizer_state,
            "failed",
        )
        build.assert_not_called()

    def test_repeated_raw_start_failures_keep_one_capped_backoff_timer(self):
        timers = []

        def timer_factory(delay, callback):
            timer = _ManualTimer(callback)
            timer.delay = delay
            timers.append(timer)
            return timer

        self.app._raw_input_timer_factory = timer_factory
        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=[],
        ):
            self.app._start_hid_listener()
            with self.app._raw_input_lifecycle_lock:
                self.app._schedule_raw_input_recovery_locked()
            self.assertEqual(len(timers), 1)
            for _index in range(6):
                timers[-1].fire()

        self.assertEqual(
            [timer.delay for timer in timers],
            [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0],
        )

    def test_raw_recovery_stops_old_listener_and_replaces_it_once(self):
        timers = []
        old_listener = _FakeRecoveringRawListener()
        old_listener.is_running = True
        new_listener = _FakeRecoveringRawListener()
        self.app._hid_listener = old_listener
        self.app._raw_input_generation = 4
        self.app._raw_input_retry_delay = 8.0

        def timer_factory(delay, callback):
            timer = _ManualTimer(callback)
            timer.delay = delay
            timers.append(timer)
            return timer

        self.app._raw_input_timer_factory = timer_factory
        with self.app._raw_input_lifecycle_lock:
            self.app._schedule_raw_input_recovery_locked()

        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=["fake-path"],
        ), mock.patch.object(
            app_module.hid_identity,
            "select_single_device_path",
            return_value="fake-path",
        ), mock.patch.object(
            app_module.raw_input_windows,
            "RawInputButtonListener",
            return_value=new_listener,
        ):
            timers[0].fire()

        self.assertEqual(old_listener.stop_calls, 1)
        self.assertEqual(new_listener.start_calls, 1)
        self.assertIs(self.app._hid_listener, new_listener)
        self.assertEqual(self.app._raw_input_retry_delay, 1.0)
        self.assertIsNone(self.app._raw_input_retry_timer)
        self.assertIsNotNone(new_listener.raw_callback)
        self.assertIsNotNone(new_listener.sourced_callback)

    def test_raw_recovery_stop_failure_retains_old_listener_and_never_starts_second(self):
        timers = []
        old_listener = _FakeRecoveringRawListener(
            stop_error=raw_input_windows.RawInputUnavailableError("stuck")
        )
        old_listener.is_running = True
        self.app._hid_listener = old_listener
        self.app._raw_input_generation = 4
        self.app._raw_input_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._raw_input_lifecycle_lock:
            self.app._schedule_raw_input_recovery_locked()

        with mock.patch.object(
            app_module.raw_input_windows,
            "RawInputButtonListener",
        ) as build_listener, mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
        ) as enumerate_paths:
            timers[0].fire()

        self.assertEqual(old_listener.stop_calls, 1)
        self.assertIs(self.app._hid_listener, old_listener)
        build_listener.assert_not_called()
        enumerate_paths.assert_not_called()
        self.assertEqual(len(timers), 2)
        self.assertEqual(self.app._runtime_raw_input_state, "failed_stopping")

    def test_physical_tracking_loss_schedules_listener_replacement(self):
        timers = []
        old_listener = _FakeRecoveringRawListener()
        old_listener.is_running = True
        new_listener = _FakeRecoveringRawListener()
        self.app._hid_listener = old_listener
        self.app._raw_input_generation = 4
        self.app._raw_input_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )

        self.app._on_physical_keyboard_tracking_lost(
            "physical_keyboard_edge_mismatch",
            _listener=old_listener,
            _generation=4,
        )

        self.assertEqual(self.app._raw_input_lost_generation, 4)
        self.assertEqual(self.app._runtime_raw_input_state, "unhealthy")
        self.assertEqual(len(timers), 1)

        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=["fake-path"],
        ), mock.patch.object(
            app_module.hid_identity,
            "select_single_device_path",
            return_value="fake-path",
        ), mock.patch.object(
            app_module.raw_input_windows,
            "RawInputButtonListener",
            return_value=new_listener,
        ):
            timers[0].fire()

        self.assertEqual(old_listener.stop_calls, 1)
        self.assertEqual(new_listener.start_calls, 1)
        self.assertIs(self.app._hid_listener, new_listener)
        self.assertEqual(self.app._runtime_raw_input_state, "ready")

    def test_device_removed_during_start_never_publishes_ready(self):
        timers = []
        reconnects = []

        class RemovedDuringStartListener(_FakeRecoveringRawListener):
            def start(self, _device_path):
                self.start_calls += 1
                self.is_running = True
                self.removed_callback()

        listener = RemovedDuringStartListener()
        self.app._raw_input_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)

        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=["fake-path"],
        ), mock.patch.object(
            app_module.hid_identity,
            "select_single_device_path",
            return_value="fake-path",
        ), mock.patch.object(
            app_module.raw_input_windows,
            "RawInputButtonListener",
            return_value=listener,
        ):
            self.app._start_hid_listener()

        self.assertEqual(listener.start_calls, 1)
        self.assertEqual(reconnects, [True])
        self.assertEqual(
            self.app._raw_input_lost_generation,
            self.app._raw_input_generation,
        )
        self.assertEqual(self.app._runtime_raw_input_state, "recovering")
        self.assertEqual(len(timers), 1)

    def test_raw_listener_exit_between_liveness_check_and_ready_publish_never_leaves_ready(self):
        timers = []
        listener = _FakeRecoveringRawListener()
        exit_attempted = threading.Event()
        exit_finished = threading.Event()
        exit_thread = []
        original_set_runtime_state = self.app._set_runtime_input_state

        def publish_state(**changes):
            if changes.get("raw_input_state") == "ready" and not exit_thread:
                def report_exit():
                    exit_attempted.set()
                    listener.corruption_callback("raw_input_listener_exited")
                    exit_finished.set()

                worker = threading.Thread(target=report_exit)
                exit_thread.append(worker)
                worker.start()
                self.assertTrue(exit_attempted.wait(1.0))
                self.assertFalse(exit_finished.wait(0.05))
            original_set_runtime_state(**changes)

        self.app._raw_input_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=["fake-path"],
        ), mock.patch.object(
            app_module.hid_identity,
            "select_single_device_path",
            return_value="fake-path",
        ), mock.patch.object(
            app_module.raw_input_windows,
            "RawInputButtonListener",
            return_value=listener,
        ), mock.patch.object(
            self.app,
            "_set_runtime_input_state",
            side_effect=publish_state,
        ):
            self.app._start_hid_listener()

        exit_thread[0].join(1.0)
        self.assertFalse(exit_thread[0].is_alive())
        self.assertEqual(self.app._runtime_raw_input_state, "recovering")
        self.assertEqual(
            self.app._raw_input_lost_generation,
            self.app._raw_input_generation,
        )
        self.assertEqual(len(timers), 1)

    def test_stale_raw_generation_callbacks_cannot_mutate_current_input_state(self):
        old_listener = _FakeRecoveringRawListener()
        current_listener = _FakeRecoveringRawListener()
        self.app._hid_listener = current_listener
        self.app._raw_input_generation = 8
        event = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="up",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        reconnects = []
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)

        self.app._on_raw_physical_event(
            event,
            _listener=old_listener,
            _generation=7,
        )
        self.app._on_raw_button_event(
            "up",
            True,
            "keyboard",
            "up",
            _listener=old_listener,
            _generation=7,
        )
        self.app._on_raw_input_corruption(
            "raw_input_listener_exited",
            _listener=old_listener,
            _generation=7,
        )
        self.app._on_physical_keyboard_tracking_lost(
            "raw_input_listener_exited",
            _listener=old_listener,
            _generation=7,
        )
        self.app._on_raw_input_device_removed(
            _listener=old_listener,
            _generation=7,
        )

        self.assertEqual(self.app._raw_fallback_physical_buttons_down, {})
        self.assertEqual(self.app._raw_fallback_buttons_down, set())
        self.assertEqual(self.app._input_rearm_blocked_buttons, set())
        self.assertEqual(reconnects, [])
        self.assertIsNone(self.app._raw_input_retry_timer)

    def test_raw_recovery_waits_for_inflight_callback_then_cancels_its_state(self):
        entered_callback = threading.Event()
        allow_callback = threading.Event()
        timers = []
        old_listener = _FakeRecoveringRawListener()
        old_listener.is_running = True
        self.app._hid_listener = old_listener
        self.app._raw_input_generation = 4
        self.app._direct_hid_interception_ready = False
        self.app._direct_hid_interception_armed = False

        class BlockingPhysicalState(dict):
            def setdefault(self, key, default=None):
                entered_callback.set()
                allow_callback.wait(1.0)
                return super().setdefault(key, default)

        self.app._raw_fallback_physical_buttons_down = BlockingPhysicalState()
        self.app._raw_input_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._raw_input_lifecycle_lock:
            self.app._schedule_raw_input_recovery_locked()
        event = raw_input_windows.RawInputEvent(
            source="keyboard",
            is_pressed=True,
            button_id="up",
            windows_button_id="up",
            vkey=0x26,
            make_code=0x48,
            flags=0,
            message=0x0100,
        )
        raw_worker = threading.Thread(
            target=lambda: self.app._on_raw_physical_event(
                event,
                _listener=old_listener,
                _generation=4,
            )
        )
        recovery_worker = threading.Thread(target=timers[0].fire)

        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=[],
        ), mock.patch.object(
            win32_input,
            "send_key_combo_up",
        ) as release_keys:
            raw_worker.start()
            self.assertTrue(entered_callback.wait(1.0))
            recovery_worker.start()
            recovery_worker.join(0.05)
            self.assertTrue(recovery_worker.is_alive())
            self.assertEqual(self.app._raw_input_generation, 4)
            allow_callback.set()
            raw_worker.join(1.0)
            recovery_worker.join(1.0)

        self.assertFalse(raw_worker.is_alive())
        self.assertFalse(recovery_worker.is_alive())
        self.assertEqual(old_listener.stop_calls, 1)
        self.assertEqual(self.app._raw_fallback_physical_buttons_down, {})
        self.assertEqual(self.app._input_rearm_blocked_buttons, {"up"})
        release_keys.assert_called_once_with(("up",))

    def test_inflight_raw_recovery_cannot_restart_after_final_shutdown(self):
        stop_started = threading.Event()
        allow_stop = threading.Event()
        timers = []

        class BlockingStopListener(_FakeRecoveringRawListener):
            def stop(self):
                self.stop_calls += 1
                stop_started.set()
                allow_stop.wait(1.0)
                self.is_running = False

        old_listener = BlockingStopListener()
        old_listener.is_running = True
        self.app._hid_listener = old_listener
        self.app._raw_input_generation = 4
        self.app._raw_input_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        with self.app._raw_input_lifecycle_lock:
            self.app._schedule_raw_input_recovery_locked()
        recovery_worker = threading.Thread(target=timers[0].fire)
        shutdown_worker = threading.Thread(target=self.app._stop_input_channels)

        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
        ) as enumerate_paths, mock.patch.object(
            app_module.raw_input_windows,
            "RawInputButtonListener",
        ) as build_listener:
            recovery_worker.start()
            self.assertTrue(stop_started.wait(1.0))
            shutdown_worker.start()
            allow_stop.set()
            recovery_worker.join(1.0)
            shutdown_worker.join(1.0)

        self.assertFalse(recovery_worker.is_alive())
        self.assertFalse(shutdown_worker.is_alive())
        self.assertEqual(old_listener.stop_calls, 1)
        enumerate_paths.assert_not_called()
        build_listener.assert_not_called()
        self.assertTrue(self.app._raw_input_stopping)
        self.assertFalse(self.app._accept_input_events)
        self.assertIsNone(self.app._hid_listener)
        self.assertIsNone(self.app._raw_input_retry_timer)

    def test_raw_shutdown_cancels_recovery_and_never_restarts(self):
        timers = []

        def timer_factory(_delay, callback):
            timer = _ManualTimer(callback)
            timers.append(timer)
            return timer

        self.app._raw_input_timer_factory = timer_factory
        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=[],
        ) as enumerate_paths:
            self.app._start_hid_listener()
            self.app._stop_input_channels()
            timers[0].fire()

        self.assertTrue(timers[0].cancelled)
        self.assertEqual(enumerate_paths.call_count, 1)
        self.assertIsNone(self.app._raw_input_retry_timer)
        self.assertFalse(self.app._accept_input_events)

    def test_uncontrolled_recovery_listener_is_retained_and_retried(self):
        timers = []
        listener = _FakeRecoveringRawListener(
            start_error=raw_input_windows.RawInputUnavailableError("stuck"),
            running_after_error=True,
        )

        def timer_factory(delay, callback):
            timer = _ManualTimer(callback)
            timer.delay = delay
            timers.append(timer)
            return timer

        self.app._raw_input_timer_factory = timer_factory
        with self.app._raw_input_lifecycle_lock:
            self.app._schedule_raw_input_recovery_locked()
        with mock.patch.object(
            app_module.raw_input_windows,
            "enumerate_matching_device_paths",
            return_value=["fake-path"],
        ), mock.patch.object(
            app_module.hid_identity,
            "select_single_device_path",
            return_value="fake-path",
        ), mock.patch.object(
            app_module.raw_input_windows,
            "RawInputButtonListener",
            return_value=listener,
        ):
            timers[0].fire()

        self.assertIs(self.app._hid_listener, listener)
        self.assertEqual(listener.start_calls, 1)
        self.assertEqual(len(timers), 2)
        self.assertEqual([timer.delay for timer in timers], [1.0, 2.0])

    def test_raw_listener_exit_retries_without_ble_reconnect(self):
        timers = []
        listener = _FakeRecoveringRawListener()
        listener.is_running = False
        self.app._hid_listener = listener
        self.app._raw_input_generation = 7
        reconnects = []
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)
        self.app._raw_input_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )

        self.app._on_raw_input_corruption(
            "raw_input_listener_exited",
            _listener=listener,
            _generation=7,
        )
        self.app._on_raw_input_corruption(
            "raw_input_listener_exited",
            _listener=listener,
            _generation=7,
        )

        self.assertEqual(len(timers), 1)
        self.assertEqual(reconnects, [])

    def test_stale_physicalizer_callback_cannot_replace_current_state(self):
        timers = []
        old = _FakeVoicePhysicalizer()
        current = _FakeVoicePhysicalizer()
        current.is_running = True
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        self.app._voice_key_physicalizer = current
        self.app._voice_key_physicalizer_generation = 2
        self.app._voice_key_physicalizer_ready = True

        with mock.patch.object(
            self.app,
            "_force_voice_hold_release_locked",
        ) as release_voice, mock.patch.object(
            self.app,
            "_release_pending_button_keys",
        ) as release_buttons:
            self.app._on_voice_key_physicalizer_tracking_lost(old, 1)

        self.assertTrue(self.app._voice_key_physicalizer_ready)
        self.assertEqual(timers, [])
        release_voice.assert_not_called()
        release_buttons.assert_not_called()

    def test_physicalizer_loss_with_healthy_raw_releases_only_marked_right_alt(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer()
        physicalizer.is_running = True
        self.app._voice_key_physicalizer = physicalizer
        self.app._voice_key_physicalizer_generation = 1
        self.app._voice_key_physicalizer_ready = True
        self.app._voice_shortcut.hotkey = app_module.hotkey.HotkeySpec.parse("ralt")
        self.app._voice_shortcut.pending_tokens = ("ralt",)
        self.app._voice_shortcut.pending_backend = (
            app_module._VOICE_HOTKEY_BACKEND_MARKED
        )
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )

        with mock.patch.object(
            self.app,
            "_force_voice_hold_release_locked",
            return_value=True,
        ) as release_voice, mock.patch.object(
            self.app,
            "_release_pending_button_keys",
        ) as release_buttons:
            self.app._on_voice_key_physicalizer_tracking_lost(
                physicalizer,
                1,
            )

        release_voice.assert_called_once_with(
            "voice key physicalizer stopped unexpectedly"
        )
        release_buttons.assert_not_called()
        self.assertEqual(len(timers), 1)

    def test_physicalizer_loss_with_healthy_raw_preserves_other_combos(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer()
        physicalizer.is_running = True
        self.app._voice_key_physicalizer = physicalizer
        self.app._voice_key_physicalizer_generation = 1
        self.app._voice_key_physicalizer_ready = True
        self.app._voice_shortcut.hotkey = app_module.hotkey.HotkeySpec.parse("lctrl+f9")
        self.app._voice_shortcut.pending_tokens = ("lctrl", "f9")
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )

        with mock.patch.object(
            self.app,
            "_force_voice_hold_release_locked",
        ) as release_voice, mock.patch.object(
            self.app,
            "_release_pending_button_keys",
        ) as release_buttons:
            self.app._on_voice_key_physicalizer_tracking_lost(
                physicalizer,
                1,
            )

        release_voice.assert_not_called()
        release_buttons.assert_not_called()

    def test_second_tracker_loss_releases_pending_modifier_combo_once(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer()
        physicalizer.is_running = True
        self.app._voice_key_physicalizer = physicalizer
        self.app._voice_key_physicalizer_generation = 1
        self.app._voice_key_physicalizer_ready = True
        self.app._voice_shortcut.pending_tokens = ("lctrl", "lwin")
        self.app._button_key_release_pending = ("lctrl", "lwin")
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        raw_input_windows._set_physical_keyboard_tracker_active(False)

        with mock.patch.object(
            self.app,
            "_force_voice_hold_release_locked",
            return_value=True,
        ) as release_voice, mock.patch.object(
            self.app,
            "_release_pending_button_keys",
            return_value=True,
        ) as release_buttons:
            self.app._on_voice_key_physicalizer_tracking_lost(
                physicalizer,
                1,
            )

        release_voice.assert_called_once()
        release_buttons.assert_called_once_with()

    def test_dual_tracker_loss_without_owned_hold_sends_no_key_up(self):
        timers = []
        physicalizer = _FakeVoicePhysicalizer()
        physicalizer.is_running = True
        self.app._voice_key_physicalizer = physicalizer
        self.app._voice_key_physicalizer_generation = 1
        self.app._voice_key_physicalizer_ready = True
        self.app._voice_key_physicalizer_timer_factory = (
            lambda _delay, callback: timers.append(_ManualTimer(callback))
            or timers[-1]
        )
        raw_input_windows._set_physical_keyboard_tracker_active(False)

        with mock.patch.object(
            self.app,
            "_force_voice_hold_release_locked",
        ) as release_voice, mock.patch.object(
            win32_input,
            "send_key_combo_up",
        ) as send_up:
            self.app._on_voice_key_physicalizer_tracking_lost(
                physicalizer,
                1,
            )

        release_voice.assert_not_called()
        send_up.assert_not_called()

    def test_raw_tracker_loss_retries_pending_combo_even_with_physicalizer_ready(self):
        self.app._voice_key_physicalizer_ready = True
        self.app._button_key_release_pending = ("lctrl", "f9")

        with mock.patch.object(win32_input, "send_key_combo_up") as send_up:
            self.app._on_physical_keyboard_tracking_lost("raw_failed")

        send_up.assert_called_once_with(("lctrl", "f9"))
        self.assertIsNone(self.app._button_key_release_pending)

    def test_raw_tracker_loss_without_button_debt_sends_no_button_key_up(self):
        with mock.patch.object(win32_input, "send_key_combo_up") as send_up:
            self.app._on_physical_keyboard_tracking_lost("raw_failed")

        send_up.assert_not_called()

    def test_final_input_shutdown_stops_all_three_owners(self):
        tap = _FakeInputOwner()
        raw = _FakeHidListener()
        physicalizer = _FakeInputOwner()
        self.app._hid_report_tap = tap
        self.app._hid_listener = raw
        self.app._voice_key_physicalizer = physicalizer

        self.app._stop_input_channels()

        self.assertEqual(tap.stop_calls, 1)
        self.assertEqual(raw.stop_calls, 1)
        self.assertEqual(physicalizer.stop_calls, 1)
        self.assertIsNone(self.app._hid_report_tap)
        self.assertIsNone(self.app._hid_listener)
        self.assertIsNone(self.app._voice_key_physicalizer)
        self.assertFalse(self.app._accept_input_events)

    def test_final_input_shutdown_cancels_release_retry_before_final_key_up(self):
        self.app._button_key_release_pending = ("up",)
        with self.app._button_action_lock:
            self.app._schedule_button_input_release_retry_locked()
        retry_timer = self._button_input_release_timers[0]

        with mock.patch.object(win32_input, "send_key_combo_up") as send_up:
            self.app._stop_input_channels()
            retry_timer.fire()

        self.assertTrue(retry_timer.cancelled)
        send_up.assert_called_once_with(("up",))
        self.assertIsNone(self.app._button_key_release_pending)
        self.assertIsNone(self.app._button_input_release_retry_timer)

    def test_final_shutdown_keeps_input_enabled_until_tap_and_raw_releases_finish(self):
        events = []
        usage = next(
            usage
            for usage, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "up"
        )
        self.app._direct_hid_usages = {usage}

        class Tap:
            def stop(inner_self):
                events.append(("tap", self.app._accept_input_events))
                self.app._on_hid_tap_status(
                    frida_compat.HidTapState.STOPPED.value,
                    "",
                )

        class Raw:
            def stop(inner_self):
                events.append(("raw", self.app._accept_input_events))

        self.app._hid_report_tap = Tap()
        self.app._hid_listener = Raw()
        with mock.patch.object(self.app, "_on_button_event") as button_event:
            self.app._stop_input_channels()

        self.assertEqual(events, [("tap", True), ("raw", True)])
        button_event.assert_not_called()
        self.assertFalse(self.app._accept_input_events)

    def test_ble_cleanup_does_not_disable_ordinary_button_mapping(self):
        calls = []
        _run(self.app._cleanup_once())

        with mock.patch.object(
            win32_input,
            "send_arrow_up",
            side_effect=lambda: calls.append("up"),
        ):
            self.app._on_button_event("up", True, event_source="hid_tap")
            self.app._on_button_event("up", False, event_source="hid_tap")

        self.assertEqual(calls, ["up"])
        self.assertTrue(self.app._accept_input_events)
        self.assertFalse(self.app._accept_ble_events)

    def test_ble_cleanup_rejects_late_ble_callbacks_without_reconnect(self):
        reconnects = []
        self.app._supervisor.request_reconnect = lambda: reconnects.append(True)
        _run(self.app._cleanup_once())

        self.app._on_disconnected()
        self.app._on_session_error(RuntimeError("late"))
        self.app._on_control_event(MicButtonPressed())

        self.assertEqual(reconnects, [])


class CleanupOwnershipTests(_AppWiringTestCase):
    """BLE retries clean BLE/audio state without tearing down input."""

    def test_unreleased_voice_owner_cannot_be_hidden_by_worker_replacement(self):
        launcher = app_module.bridge_launcher
        self.app._voice_shortcut.pending_tokens = ("ralt",)
        physicalizer = self.app._voice_shortcut.doubao_physicalizer
        tracker = _FakeVoicePhysicalizer()
        tracker.is_running = True
        self.app._voice_key_physicalizer = tracker
        listener = _FakeHidListener()
        self.app._hid_listener = listener
        handle = launcher._InProcessBridgeHandle()
        with mock.patch.object(launcher, "_in_process_restart_blocked", False), \
                mock.patch.object(launcher.single_instance, "BridgeInstanceGuard"), \
                mock.patch.object(self.app._voice_shortcut, "release_pending", return_value=False), \
                mock.patch.object(app_module, "main", side_effect=lambda **_kwargs: self.app._stop_input_channels()), \
                mock.patch.object(launcher.threading, "Thread") as replacement:
            launcher._run_in_process_bridge(handle)
            result = launcher.start_in_process_bridge(grace_checks=0)
            self.assertEqual(result.exit_code, launcher.single_instance.CLEANUP_FAILED_EXIT_CODE)
            physicalizer.stop.assert_not_called()
            self.assertEqual(tracker.stop_calls, 0)
            self.assertEqual(listener.stop_calls, 0)
            replacement.assert_not_called()

    def test_ble_cleanup_keeps_input_owner_and_clears_ble_audio(self):
        hid = _FakeHidListener()
        self.app._hid_listener = hid
        self.app._ble_session = _FakeBleSession()
        self.app._voice_audio.sink = _FakePlaybackSink()

        _run(self.app._cleanup_once())  # must not raise

        self.assertIs(self.app._hid_listener, hid)
        self.assertEqual(hid.stop_calls, 0)
        self.assertIsNone(self.app._ble_session)
        self.assertIsNone(self.app._voice_audio.sink)
        self.assertTrue(self.app._accept_input_events)
        self.assertFalse(self.app._accept_ble_events)


    def test_cleanup_never_releases_alt_without_bridge_owned_down(self):
        with mock.patch.object(win32_input, "send_voice_key_combo_up") as release:
            _run(self.app._cleanup_once())

        release.assert_not_called()

    def test_successful_cleanup_applies_deferred_bindings_before_reconnect(self):
        pending = config.default_key_bindings()
        pending["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ESCAPE
        ).to_dict()
        self.app._pending_bindings = pending

        _run(self.app._cleanup_once())

        self.assertIsNone(self.app._pending_bindings)
        self.assertEqual(
            self.app._bindings["bindings"]["mic"]["kind"],
            key_mapping.ActionKind.ESCAPE.value,
        )

    def test_incomplete_cleanup_retains_deferred_bindings(self):
        original_kind = self.app._bindings["bindings"]["mic"]["kind"]
        pending = config.default_key_bindings()
        pending["bindings"]["mic"] = key_mapping.ButtonAction(
            key_mapping.ActionKind.ESCAPE
        ).to_dict()
        self.app._pending_bindings = pending
        self.app._ble_session = _FakeBleSession(close_raises=True)

        with self.assertRaises(app_module.CleanupIncompleteError):
            _run(self.app._cleanup_once())

        self.assertIs(self.app._pending_bindings, pending)
        self.assertEqual(
            self.app._bindings["bindings"]["mic"]["kind"],
            original_kind,
        )

    def test_cleanup_releases_and_clears_pending_ordinary_button_keys(self):
        original = win32_input.send_key_combo_up
        released = []
        self.app._button_key_release_pending = ("ctrl", "l")
        win32_input.send_key_combo_up = lambda keys: released.append(tuple(keys))
        try:
            _run(self.app._cleanup_once())
        finally:
            win32_input.send_key_combo_up = original

        self.assertEqual(released, [("ctrl", "l")])
        self.assertIsNone(self.app._button_key_release_pending)

    def test_cleanup_retains_incomplete_ordinary_button_release(self):
        original = win32_input.send_key_combo_up
        self.app._button_key_release_pending = ("ctrl", "l")
        win32_input.send_key_combo_up = lambda _keys: (_ for _ in ()).throw(
            win32_input.InputCleanupIncompleteError("still stuck")
        )
        try:
            with self.assertRaises(app_module.CleanupIncompleteError) as ctx:
                _run(self.app._cleanup_once())
        finally:
            win32_input.send_key_combo_up = original

        self.assertIn("ordinary button input", str(ctx.exception))
        self.assertEqual(self.app._button_key_release_pending, ("ctrl", "l"))

    def test_cleanup_releases_and_clears_pending_mouse_button(self):
        released = []
        self.app._button_mouse_release_pending = "x1"
        with mock.patch.object(
            win32_input,
            "send_mouse_button_up",
            side_effect=lambda button: released.append(button),
        ):
            _run(self.app._cleanup_once())

        self.assertEqual(released, ["x1"])
        self.assertIsNone(self.app._button_mouse_release_pending)

    def test_cleanup_retains_incomplete_mouse_button_release(self):
        self.app._button_mouse_release_pending = "right"
        with mock.patch.object(
            win32_input,
            "send_mouse_button_up",
            side_effect=win32_input.InputCleanupIncompleteError("still down"),
        ), self.assertRaises(app_module.CleanupIncompleteError) as ctx:
            _run(self.app._cleanup_once())

        self.assertIn("ordinary button input", str(ctx.exception))
        self.assertEqual(self.app._button_mouse_release_pending, "right")

    def test_input_shutdown_failure_retains_hid_owner(self):
        hid = _FakeHidListener(stop_raises=True)
        self.app._hid_listener = hid

        with self.assertRaises(app_module.CleanupIncompleteError) as ctx:
            self.app._stop_input_channels()
        self.assertIn("Raw Input listener", str(ctx.exception))

        self.assertIs(self.app._hid_listener, hid)
        self.assertFalse(self.app._accept_input_events)

    def test_ble_close_failure_retains_ble_owner_but_not_stop_input(self):
        hid = _FakeHidListener()
        ble = _FakeBleSession(close_raises=True)
        playback = _FakePlaybackSink()
        self.app._hid_listener = hid
        self.app._ble_session = ble
        self.app._voice_audio.sink = playback

        with self.assertRaises(app_module.CleanupIncompleteError) as ctx:
            _run(self.app._cleanup_once())
        self.assertIn("BLE session", str(ctx.exception))

        # Retained, not hidden:
        self.assertIs(self.app._ble_session, ble)
        self.assertEqual(ble.close_calls, 1)
        self.assertEqual(hid.stop_calls, 0)
        self.assertIs(self.app._hid_listener, hid)
        self.assertTrue(playback.closed)
        self.assertIsNone(self.app._voice_audio.sink)

    def test_ble_and_input_failures_are_reported_by_separate_lifecycles(self):
        hid = _FakeHidListener(stop_raises=True)
        ble = _FakeBleSession(close_raises=True)
        playback = _FakePlaybackSink()
        self.app._hid_listener = hid
        self.app._ble_session = ble
        self.app._voice_audio.sink = playback

        with self.assertRaises(app_module.CleanupIncompleteError) as ble_ctx:
            _run(self.app._cleanup_once())
        self.assertIn("BLE session", str(ble_ctx.exception))

        with self.assertRaises(app_module.CleanupIncompleteError) as input_ctx:
            self.app._stop_input_channels()
        self.assertIn("Raw Input listener", str(input_ctx.exception))

        self.assertIs(self.app._hid_listener, hid)
        self.assertIs(self.app._ble_session, ble)
        self.assertTrue(playback.closed)
        self.assertIsNone(self.app._voice_audio.sink)

    def test_cleanup_failure_propagates_out_of_run_forever_without_a_second_connect(self):
        """End-to-end: wires _cleanup_once() as the real
        ConnectionSupervisor.cleanup callable and proves a retained-owner
        failure ends run_forever() entirely - no second connect()
        generation is ever attempted over the still-live HID listener.
        """

        hid = _FakeHidListener()
        self.app._hid_listener = hid
        self.app._ble_session = _FakeBleSession(close_raises=True)
        self.app._voice_audio.sink = _FakePlaybackSink()

        connect_calls = []

        async def scenario():
            # ConnectionSupervisor.__init__ captured its ``_loop`` at
            # construction time (setUp() built self.app synchronously,
            # off any running loop - see connection_supervisor.py's module
            # docstring). Rebind it to the loop this coroutine is actually
            # running on before calling request_reconnect(), exactly as
            # the real app does by constructing everything inside one
            # asyncio.run(); otherwise request_reconnect()'s
            # call_soon_threadsafe hop lands on a loop nothing drives and
            # run_forever() hangs forever on _disconnect_event.wait()
            # (XRBM-019 review round 1 P1 #1 - the prior version of this
            # test only "passed" because that loop mismatch raised into
            # the cleanup path, never proving the intended behavior).
            self.app._supervisor._loop = asyncio.get_running_loop()
            self.app._supervisor._connect = lambda: _record_connect(connect_calls)

            task = asyncio.ensure_future(self.app._supervisor.run_forever())
            # Let run_forever() run its first connect() and reach the
            # disconnect_event.wait() suspension point before we end the
            # attempt explicitly - request_reconnect() is what a real BLE
            # disconnect/protocol-error/playback-failure callback would
            # call; nothing here relies on an accidental cross-loop
            # exception to unblock the wait.
            await asyncio.sleep(0)
            self.app._supervisor.request_reconnect()

            # Bounded so a real regression (e.g. cleanup ownership lost
            # again, or the wait never unblocking) fails the test instead
            # of hanging the whole suite.
            with self.assertRaises(app_module.CleanupIncompleteError):
                await asyncio.wait_for(task, timeout=5.0)

        _run(scenario())

        self.assertEqual(connect_calls, [1])  # only the first attempt ever ran
        self.assertEqual(self.app._supervisor.attempt_count, 1)
        # BLE cleanup failure ends retries, while the process-lifetime input
        # owner remains untouched until RC003App.run_forever() exits.
        self.assertIs(self.app._hid_listener, hid)
        self.assertEqual(hid.stop_calls, 0)


class StartHidListenerOwnershipTests(_AppWiringTestCase):
    """XRBM-019 review round 1 P1 #3: RawInputButtonListener intentionally
    retains its thread/window when its own bounded failed-start cleanup
    cannot stop them (see raw_input_windows.py's ``_abandon_failed_start``).
    ``_start_hid_listener()`` must consult ``is_running`` rather than
    unconditionally clearing ``self._hid_listener`` to ``None`` on any
    failed ``start()`` - doing so would lose the owner and let a later
    ``_connect_once()`` generation start a second listener over a still-
    live one (the exact defect class XRBM-019 exists to eliminate; see
    also CleanupOwnershipTests' end-to-end supervisor test above, which
    proves no second connect() generation is ever reached once cleanup
    itself fails on a retained owner).
    """

    def _patch_device_discovery(self, fake_listener):
        original_enumerate = app_module.raw_input_windows.enumerate_matching_device_paths
        original_select = app_module.hid_identity.select_single_device_path
        original_listener_cls = app_module.raw_input_windows.RawInputButtonListener
        app_module.raw_input_windows.enumerate_matching_device_paths = lambda **_kwargs: ["fake-path"]
        app_module.hid_identity.select_single_device_path = lambda paths: paths[0]
        app_module.raw_input_windows.RawInputButtonListener = lambda callback: fake_listener

        def _restore():
            app_module.raw_input_windows.enumerate_matching_device_paths = original_enumerate
            app_module.hid_identity.select_single_device_path = original_select
            app_module.raw_input_windows.RawInputButtonListener = original_listener_cls

        return _restore

    def test_a_failed_start_that_is_still_running_retains_the_owner_and_raises(self):
        fake_listener = _FakeHidListenerForFailedStart(is_running_after_failed_start=True)
        restore = self._patch_device_discovery(fake_listener)
        try:
            with self.assertRaises(app_module.raw_input_windows.RawInputUnavailableError):
                self.app._start_hid_listener()
        finally:
            restore()

        self.assertIs(self.app._hid_listener, fake_listener)
        self.assertEqual(fake_listener.start_calls, 1)

    def test_a_failed_start_confirmed_stopped_clears_the_owner(self):
        fake_listener = _FakeHidListenerForFailedStart(is_running_after_failed_start=False)
        restore = self._patch_device_discovery(fake_listener)
        try:
            self.app._start_hid_listener()  # must not raise
        finally:
            restore()

        self.assertIsNone(self.app._hid_listener)
        self.assertEqual(fake_listener.start_calls, 1)



class HidTapStartupStateTests(_AppWiringTestCase):
    def test_pre_copy_tap_does_not_arm_global_arrow_gate(self):
        self.app._hid_report_tap = mock.Mock(native_copy_interception=True)
        with mock.patch.object(
            app_module.element_navigation_control_windows, "record_rc003_direction_edge"
        ) as navigation_gate:
            self.app._voice_key_physicalizer = mock.Mock()
            self.app._voice_key_physicalizer_ready = True
            self.app._record_rc003_direction_edge(0x4F, True)
            self.app._record_rc003_direction_edge(0x4F, False)
            self.app._voice_key_physicalizer.record_rc003_direction_edge.assert_not_called()
            navigation_gate.assert_not_called()

    def test_pre_copy_handover_does_not_release_physical_keyboard_key(self):
        self.app._hid_report_tap = mock.Mock(native_copy_interception=True)
        self.app._direct_hid_interception_armed = False
        with mock.patch.object(self.app, "_windows_buttons_down_before_hid_handover") as state_query, mock.patch.object(
            self.app, "_release_raw_fallback_keyups"
        ) as release:
            state_query.return_value = {"right"}
            self.app._on_hid_tap_status("attached_waiting_for_hid_io", "hid_interception_armed")
            state_query.assert_not_called()
            for call in release.call_args_list:
                self.assertNotIn("right", call.args[0])

    def test_unhealthy_tap_forces_release_of_its_active_voice_source(self):
        usage = next(
            usage
            for usage, button_id in app_module.frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id == "mic"
        )
        report = usage.to_bytes(2, "little") + b"\x00\x00\x00\x00"

        calls = []
        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_down",
            side_effect=lambda tokens: calls.append(("down", tokens)),
        ), mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: calls.append(("up", tokens)),
        ):
            self.app._on_direct_hid_report(1, report)
            self.assertEqual(self.app._voice_mic_gesture_sources_down, {"hid_tap"})
            self.app._on_hid_tap_status("unhealthy", "socket_lost")

        self.assertEqual(
            calls,
            [("down", DEFAULT_VOICE_TOKENS), ("up", DEFAULT_VOICE_TOKENS)],
        )
        self.assertEqual(self.app._voice_mic_gesture_sources_down, set())
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertFalse(self.app._direct_hid_interception_ready)
        self.assertEqual(self.app._ble_session.mic_close_calls, 0)

    def test_thread_start_is_logged_separately_from_verified_ready(self):
        instances = []

        class FakeTap:
            def __init__(self, _report_handler, *, status_handler, diagnostic_trace, selected_key):
                self.status_handler = status_handler
                self.diagnostic_trace = diagnostic_trace
                self.status = "starting"
                instances.append(self)

            def start(self):
                return True

            def stop(self):
                pass

        with mock.patch.object(
            app_module.frida_compat, "RC003HidReportTap", FakeTap
        ), self.assertLogs(self.app._logger, level="INFO") as captured:
            self.app._start_hid_report_tap()
            instances[0].status_handler("ready", "hid_io_verified")

        self.assertIs(instances[0].diagnostic_trace, self.app._diagnostic_trace)

        text = "\n".join(captured.output)
        self.assertIn("tap thread started; state=starting", text)
        self.assertNotIn("tap enabled", text)
        self.assertIn("tap state: ready detail=hid_io_verified", text)

    def test_failed_start_cleanup_retains_tap_owner_and_raises(self):
        instances = []

        class StuckTap:
            status = "starting"

            def __init__(self, _report_handler, *, status_handler, diagnostic_trace, selected_key):
                instances.append(self)

            def start(self):
                raise RuntimeError("start failed")

            def stop(self):
                raise RuntimeError("stop failed")

        with mock.patch.object(
            app_module.frida_compat, "RC003HidReportTap", StuckTap
        ):
            with self.assertRaises(RuntimeError):
                self.app._start_hid_report_tap()

        self.assertIs(self.app._hid_report_tap, instances[0])


class VoiceCleanupFailurePreservesPendingStateTests(_AppWiringTestCase):
    """A failed key-up must remain owed after cleanup or audio stop."""

    def _configure_active_wetype_session(self, *, stop_result: bool):
        self.app._config["voice_program"] = (
            voice_program_manager.normalize_voice_program_settings(
                {"provider": voice_program_manager.VOICE_PROGRAM_WETYPE}
            )
        )
        control = mock.Mock()
        control.stop.return_value = stop_result
        self.app._voice_shortcut.wetype_control = control
        self.app._voice_shortcut.controller.on_mic_button_pressed()
        self.app._voice_shortcut.active_backend = (
            app_module._VOICE_HOTKEY_BACKEND_WETYPE
        )
        return control

    def test_cleanup_finishes_an_active_wetype_shortcut_session(self):
        control = self._configure_active_wetype_session(stop_result=True)
        control.current_generation = 7
        self.app._voice_shortcut.track_generation(7)
        self.app._set_runtime_voice_result(bridge_runtime_status.VOICE_RUNTIME_RECEIVING_AUDIO)
        self.app._set_runtime_voice_active(True)

        _run(self.app._cleanup_once())

        control.stop.assert_called_once_with()
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertIsNone(self.app._voice_shortcut.active_backend)
        self.assertFalse(self.app._runtime_voice_active)
        self.assertEqual(self.app._current_voice_runtime_state(), "not_tested")

    def test_cleanup_retains_failed_wetype_shortcut_release_for_retry(self):
        control = self._configure_active_wetype_session(stop_result=False)

        with self.assertRaises(app_module.CleanupIncompleteError) as ctx:
            _run(self.app._cleanup_once())

        self.assertIn("voice hotkey", str(ctx.exception))
        control.stop.assert_called_once_with()
        self.assertTrue(self.app._voice_shortcut.controller.active)
        self.assertEqual(
            self.app._voice_shortcut.active_backend,
            app_module._VOICE_HOTKEY_BACKEND_WETYPE,
        )

    def test_cleanup_releases_and_clears_an_owned_voice_hotkey(self):
        self.app._voice_shortcut.controller.on_mic_button_pressed()
        released = []

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=lambda tokens: released.append(tuple(tokens)),
        ):
            _run(self.app._cleanup_once())

        self.assertEqual(released, [DEFAULT_VOICE_TOKENS])
        self.assertFalse(self.app._voice_shortcut.controller.active)
        self.assertFalse(self.app._voice_shortcut.controller.holding)

    def test_cleanup_once_preserves_hold_key_up_on_failure(self):
        self.app._voice_shortcut.controller.on_mic_button_pressed()
        self.assertTrue(self.app._voice_shortcut.controller.holding)

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=OSError("simulated key-up delivery failure"),
        ):
            with self.assertRaises(app_module.CleanupIncompleteError) as ctx:
                _run(self.app._cleanup_once())

        self.assertIn("voice hotkey", str(ctx.exception))
        self.assertTrue(self.app._voice_shortcut.controller.holding)
        self.assertTrue(self.app._voice_shortcut.controller.active)

    def test_audio_stopped_preserves_hold_key_up_on_failure_and_reconnects(self):
        self.app._voice_shortcut.controller.on_mic_button_pressed()
        reconnect_calls = []
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(1)

        with mock.patch.object(
            win32_input,
            "send_voice_key_combo_up",
            side_effect=OSError("simulated key-up delivery failure"),
        ):
            self.app._on_control_event(AudioStopped())

        self.assertTrue(self.app._voice_shortcut.controller.holding)
        self.assertEqual(reconnect_calls, [1])


class PlaybackCleanupOwnershipTests(_AppWiringTestCase):
    """XRBM-019 review round 1 P1 #5: both _cleanup_once() and
    _on_pcm_frame() must retain (not discard) the playback sink owner when
    its own close() call fails - EndpointPlaybackSink owns a PortAudio
    stream, and clearing the reference would hide an incompletely closed
    resource and let a reconnect open a second sink over it.
    """

    def test_open_success_logs_selected_endpoint_and_host_api(self):
        class OpenSink:
            owns_stream = False
            ready = True
            output_sample_rate_hz = 48000
            output_channels = 2

            def __init__(self, _name, _host_api):
                pass

            def open(self):
                pass

            def timing_snapshot(self):
                return app_module.audio_playback.PlaybackTimingSnapshot(
                    open_elapsed_ms=12.5,
                    last_write_elapsed_ms=0.0,
                    max_write_elapsed_ms=0.0,
                    write_count=0,
                    underflow_count=0,
                )

        self.app._voice_audio.sink = None
        self.app._config["output_endpoint_name"] = "CABLE Input"
        self.app._config["output_endpoint_host_api"] = "Windows WASAPI"
        endpoint = app_module.audio_output.AudioEndpoint(
            name="CABLE Input", host_api="Windows WASAPI"
        )

        with mock.patch.object(
            app_module.audio_output,
            "enumerate_output_endpoints",
            return_value=[endpoint],
        ), mock.patch.object(
            app_module.audio_output,
            "resolve_selected_endpoint",
            return_value=endpoint,
        ), mock.patch.object(
            app_module.audio_playback,
            "EndpointPlaybackSink",
            OpenSink,
        ), self.assertLogs(self.app._logger, level="INFO") as captured:
            self.assertTrue(self.app._voice_audio.open())

        self.assertIn(
            "voice playback opened: endpoint=CABLE Input "
            "host_api=Windows WASAPI sample_rate=48000 channels=2 open_ms=12.50",
            "\n".join(captured.output),
        )

    def test_cleanup_once_retains_playback_owner_on_close_failure(self):
        sink = _FakePlaybackSink(close_raises=True)
        self.app._hid_listener = None
        self.app._ble_session = _FakeBleSession()
        self.app._voice_audio.sink = sink

        with self.assertRaises(app_module.CleanupIncompleteError) as ctx:
            _run(self.app._cleanup_once())
        self.assertIn("audio playback", str(ctx.exception))

        self.assertIs(self.app._voice_audio.sink, sink)
        self.assertEqual(sink.close_calls, 1)
        self.assertFalse(sink.closed)

    def test_cleanup_retains_sink_when_playback_writer_does_not_stop(self):
        sink = _FakePlaybackSink()

        class StuckWriter:
            def flush(self, _timeout=None):
                return app_module.audio_playback_worker.PlaybackFlushResult(
                    False,
                    app_module.audio_playback_worker.PlaybackFlushTimeoutError(
                        "stuck"
                    ),
                )

            def stop(self, _timeout=None):
                return False

        self.app._hid_listener = None
        self.app._ble_session = _FakeBleSession()
        self.app._voice_audio.sink = sink
        self.app._voice_audio.writer = StuckWriter()

        with self.assertRaises(app_module.CleanupIncompleteError) as ctx:
            _run(self.app._cleanup_once())

        self.assertIn("audio playback writer", str(ctx.exception))
        self.assertIs(self.app._voice_audio.sink, sink)
        self.assertIsNotNone(self.app._voice_audio.writer)
        self.assertEqual(sink.close_calls, 0)

    def test_write_fail_then_cleanup_close_raise_retains_owner(self):
        sink = _FakePlaybackSink(fail_write=True, close_raises=True)
        self.app._voice_audio.sink = sink
        self.app._voice_pcm_forwarding_enabled = True
        reconnect_calls = []
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(1)

        self.app._on_pcm_frame([0, 0])  # must not raise
        result = self._flush_playback()
        self.assertTrue(result.completed)
        self.assertIsInstance(result.error, OSError)

        with self.assertRaises(app_module.CleanupIncompleteError):
            _run(self.app._cleanup_once())

        # Retained, not discarded - close() also failed:
        self.assertIs(self.app._voice_audio.sink, sink)
        self.assertEqual(sink.close_calls, 1)
        # Still fails closed via reconnect either way:
        self.assertEqual(reconnect_calls, [1])

    def test_open_failure_with_unclean_stream_retains_owner_and_reconnects(self):
        instances = []

        class FailedOpenSink:
            owns_stream = True
            ready = False

            def __init__(self, _name, _host_api):
                instances.append(self)

            def open(self):
                raise app_module.audio_output.AudioOutputUnavailableError(
                    "simulated open failure"
                )

        self.app._voice_audio.sink = None
        self.app._config["output_endpoint_name"] = "CABLE Input"
        self.app._config["output_endpoint_host_api"] = "Windows WASAPI"
        reconnect_calls = []
        self.app._supervisor.request_reconnect = lambda: reconnect_calls.append(1)
        endpoint = app_module.audio_output.AudioEndpoint(
            name="CABLE Input", host_api="Windows WASAPI"
        )

        with mock.patch.object(
            app_module.audio_output,
            "enumerate_output_endpoints",
            return_value=[endpoint],
        ), mock.patch.object(
            app_module.audio_output,
            "resolve_selected_endpoint",
            return_value=endpoint,
        ), mock.patch.object(
            app_module.audio_playback,
            "EndpointPlaybackSink",
            FailedOpenSink,
        ):
            self.assertFalse(self.app._voice_audio.open())

        self.assertIs(self.app._voice_audio.sink, instances[0])
        self.assertEqual(reconnect_calls, [1])


class LoggingHandlerCleanupRegressionTests(unittest.TestCase):
    """Regression for XRBM-023 outcome 1: proves _AppWiringTestCase's
    tearDown fix (close/remove the FileHandler, reset ``_configured``)
    actually decouples one app build's logging handler from the next -
    the exact defect that made a real Windows CI runner's
    ``tempfile.TemporaryDirectory().cleanup()`` raise a PermissionError
    on the very first test the suite's discovery order ever runs
    (``CleanupOwnershipTests.test_ble_close_failure_retains_ble_owner_but_
    still_completes_hid_and_playback``): ``logging_setup.get_logger()``
    configures its FileHandler exactly once per process and never closes
    it, so without this cleanup the handle stays open inside that first
    test's temp directory for the rest of the run - and Windows, unlike
    POSIX, refuses to delete a directory containing a still-open handle.
    """

    def test_a_second_app_build_gets_its_own_fresh_handler_after_cleanup(self):
        tmp1 = tempfile.TemporaryDirectory()
        loop1 = None
        try:
            # _build_app_with_owned_loop() (not the bare _build_app()): this
            # test constructs RC003App synchronously, same as
            # _AppWiringTestCase.setUp() - see XRBM-026's
            # EventLoopOwnershipRegressionTests for why a bare
            # asyncio.get_event_loop() call here would leak too.
            bridge, loop1 = _build_app_with_owned_loop(Path(tmp1.name))
            bridge._diagnostic_trace.close()
            logger = logging.getLogger(logging_setup.LOGGER_NAME)
            self.assertEqual(len(logger.handlers), 1)
            handler1 = logger.handlers[0]
            self.assertEqual(
                Path(handler1.baseFilename).parent, Path(tmp1.name) / "logs"
            )
            # App logging is asynchronous; wait for the queued startup record
            # before inspecting its worker-owned stream.
            self.assertTrue(handler1.flush_pending())
            self.assertIsNotNone(handler1.stream)

            # Exactly what _AppWiringTestCase.tearDown now does.
            handler1.close()
            logger.removeHandler(handler1)
            logging_setup._configured = False

            self.assertIsNone(handler1.stream)
            self.assertEqual(logger.handlers, [])
        finally:
            asyncio.set_event_loop(None)
            if loop1 is not None:
                loop1.close()
            for handler in list(logging.getLogger(logging_setup.LOGGER_NAME).handlers):
                handler.close()
                logging.getLogger(logging_setup.LOGGER_NAME).removeHandler(handler)
            logging_setup._configured = False
            # Must not raise: on Windows this would be the PermissionError
            # from outcome 1 if the handle above were still open.
            tmp1.cleanup()

        tmp2 = tempfile.TemporaryDirectory()
        loop2 = None
        try:
            bridge, loop2 = _build_app_with_owned_loop(Path(tmp2.name))
            bridge._diagnostic_trace.close()
            logger = logging.getLogger(logging_setup.LOGGER_NAME)
            self.assertEqual(len(logger.handlers), 1)
            handler2 = logger.handlers[0]
            self.assertIsNot(handler2, handler1)
            self.assertEqual(
                Path(handler2.baseFilename).parent, Path(tmp2.name) / "logs"
            )

            handler2.close()
            logger.removeHandler(handler2)
            logging_setup._configured = False
        finally:
            asyncio.set_event_loop(None)
            if loop2 is not None:
                loop2.close()
            tmp2.cleanup()


class EventLoopOwnershipRegressionTests(unittest.TestCase):
    """Regression for XRBM-026 red evidence (real Windows run 29644660267):
    425 tests passed ("OK (skipped=3)"), then the process printed an ignored
    "unclosed event loop" ResourceWarning for a ProactorEventLoop plus two
    unclosed self-pipe sockets - AFTER unittest's own summary, so
    -W error::ResourceWarning never saw it and the step still exited 0.

    Root cause: RC003App.__init__ builds a ConnectionSupervisor, whose
    __init__ captures ``loop or asyncio.get_event_loop()``
    (connection_supervisor.py). _build_app() runs synchronously in
    _AppWiringTestCase.setUp(), off any running loop - unlike the real app,
    which only ever constructs RC003App inside ``asyncio.run(_run())``
    (app.py), where get_event_loop() correctly returns asyncio.run()'s own
    loop. With no running loop and nothing set for this thread,
    asyncio.get_event_loop() silently creates and caches an implicit
    default loop - shared by every _AppWiringTestCase subclass's setUp() -
    that nothing in the old test suite ever closed.

    These tests prove both halves of the fix: (1) the fixed setUp()/
    tearDown() pattern threads a per-test OWNED loop into ConnectionSupervisor
    instead of that ambient default, and (2) deterministically forcing the
    exact condition real interpreter shutdown eventually creates (every
    strong reference to a loop dropped, including asyncio's own thread-local
    cache, then a GC pass) reproduces the red evidence exactly for the OLD
    pattern while the FIXED pattern never reproduces it - in an isolated
    subprocess, so this test process's own asyncio/event-loop state is never
    touched either way.
    """

    def test_build_app_under_the_fixed_setup_pattern_captures_the_owned_loop(self):
        tmp = tempfile.TemporaryDirectory()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            app = _build_app(Path(tmp.name))
            app._diagnostic_trace.close()
            self.assertIs(app._supervisor._loop, loop)
        finally:
            logger = logging.getLogger(logging_setup.LOGGER_NAME)
            for handler in list(logger.handlers):
                handler.close()
                logger.removeHandler(handler)
            logging_setup._configured = False
            tmp.cleanup()
            asyncio.set_event_loop(None)
            loop.close()

        self.assertTrue(loop.is_closed())

    def test_unowned_default_loop_pattern_reproduces_the_exact_red_evidence(self):
        # The OLD (pre-fix) construction pattern - asyncio.get_event_loop()
        # with no owned/running loop - run in an isolated subprocess, then
        # forced through the exact condition real interpreter shutdown
        # eventually creates. This deterministically reproduces the red
        # evidence's exact shape: one "unclosed event loop" plus two
        # "unclosed <socket.socket" warnings, both printed as unraisable
        # exceptions from inside __del__, while the script's own exit code
        # still reports 0 - proving why -W error::ResourceWarning alone
        # could never have caught it.
        script = (
            "import asyncio, gc\n"
            "class _Sup:\n"
            "    def __init__(self):\n"
            "        self._loop = asyncio.get_event_loop()\n"
            "objs = [_Sup() for _ in range(3)]\n"
            "assert all(o._loop is objs[0]._loop for o in objs)\n"
            "del objs\n"
            "asyncio.get_event_loop_policy()._local._loop = None\n"
            "gc.collect()\n"
            "print('done')\n"
        )
        result = subprocess.run(
            [sys.executable, "-W", "error::ResourceWarning", "-c", script],
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertEqual(result.returncode, 0)
        self.assertIn("unclosed event loop", result.stderr)
        self.assertEqual(result.stderr.count("unclosed <socket.socket"), 2)

    def test_owned_and_closed_loop_pattern_never_reproduces_the_red_evidence(self):
        # Same forced-shutdown stress as the test above, but using the FIXED
        # pattern (_AppWiringTestCase.setUp()/tearDown()'s own approach: a
        # fresh loop is created, set current, then explicitly closed)
        # instead of the bare default-loop getter - proving the fix, not
        # just the bug.
        script = (
            "import asyncio, gc\n"
            "class _Sup:\n"
            "    def __init__(self, loop=None):\n"
            "        self._loop = loop or asyncio.get_event_loop()\n"
            "def _build_owned():\n"
            "    loop = asyncio.new_event_loop()\n"
            "    asyncio.set_event_loop(loop)\n"
            "    sup = _Sup()\n"
            "    asyncio.set_event_loop(None)\n"
            "    loop.close()\n"
            "    return sup\n"
            "objs = [_build_owned() for _ in range(3)]\n"
            "del objs\n"
            "asyncio.get_event_loop_policy()._local._loop = None\n"
            "gc.collect()\n"
            "print('done')\n"
        )
        result = subprocess.run(
            [sys.executable, "-W", "error::ResourceWarning", "-c", script],
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertEqual(result.returncode, 0)
        self.assertNotIn("ResourceWarning", result.stderr)
        self.assertNotIn("unclosed", result.stderr)


async def _record_connect(connect_calls):
    connect_calls.append(1)


if __name__ == "__main__":
    unittest.main()
