import io
import queue
import sys
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

from ovb_rc003 import chromecast_voice_receiver as receiver, doubao_voice_keyboard as keyboard
from ovb_rc003 import win32_input
from ovb_rc003.chromecast_voice import Recording, STOP_TIMEOUT


class GoogleKeyboardTests(unittest.TestCase):
    def test_keyboard_exit_releases_only_claimed_keys_that_are_still_down(self):
        for markers, down, expected in (
            (b"ready\n", {0xA5}, []),
            (b"modifier\n", {0xA5, 0x49}, [(0xA5, True)]),
            (b"modifier\nchord\n", {0x49, 0xA5, 0x41}, [(0x49, True), (0xA5, True)]),
            (b"modifier\nchord\nneutral\n", {0xA5}, []),
        ):
            with (self.subTest(markers=markers), patch("ctypes.windll", create=True) as dll,
                  patch.object(win32_input, "_real_send_input_batch") as release):
                s = object.__new__(keyboard.Session)
                s.chord_keys = (0xA5,), 0x49
                s.messages = queue.SimpleQueue()
                s.process = SimpleNamespace(stdout=io.BytesIO(markers))
                dll.user32.GetAsyncKeyState.side_effect = lambda key: 0x8000 if key in down else 0
                s._read()
                if expected:
                    release.assert_called_once_with(expected)
                else:
                    release.assert_not_called()

    def test_manual_doubao_shortcut_works_when_read_fails_and_checks_real_mismatch(self):
        target = SimpleNamespace(hwnd=1, focus_hwnd=2, pid=3, focus_pid=4)
        for mode in ("hold", "toggle"):
            with (self.subTest(mode=mode), patch.object(keyboard, "service_pid", return_value=7),
                  patch.object(keyboard.focus, "current_target", return_value=target),
                  patch.object(keyboard.Session, "active", return_value=set()),
                  patch.object(keyboard.config, "load_config", return_value={}),
                  patch.object(keyboard.config, "voice_hotkey_source_for_provider", return_value="manual"),
                  patch.object(keyboard.config, "voice_hotkey_for_provider", return_value="ralt+i"),
                  patch.object(keyboard.hotkeys, "read_provider_hotkey") as read):
                read.return_value = keyboard.hotkeys.VoiceHotkeySyncResult("doubao_ime", False, "not_found")
                session = keyboard.Session(target, mode, prepared=object())
                self.assertEqual(session.chord_keys, ((0xA5,), 0x49))
                self.assertEqual(session.arguments[1], "ralt+i")
                self.assertFalse(session.shortcut_read)
                read.return_value = keyboard.hotkeys.VoiceHotkeySyncResult("doubao_ime", True, "read", "rctrl+l")
                with self.assertRaisesRegex(keyboard.KeyboardStartError, "不一致"):
                    keyboard.Session(target, mode, prepared=object())

    def setUp(self):
        self.gate = MagicMock(attempt=12, state="starting", mode="hold")
        self.r = object.__new__(receiver.VoiceReceiver)
        self.r.gate = self.gate
        self.r.keyboard = None
        self.r.stopping = self.r.detect_only = False
        self.r.available = True
        self.r.keyboard_target = object()
        self.r.keyboard_attempt = 0
        self.r.effects = MagicMock()
        self.r.emit = MagicMock()

    def test_press_receipt_is_consumed_once(self):
        session = object.__new__(keyboard.Session)
        session.prepared = None
        session.press_reported = False
        self.assertFalse(session.take_press_report())
        session.press_reported = True
        self.assertTrue(session.take_press_report())
        self.assertFalse(session.take_press_report())

    def command(self, value, attempt=12):
        self.r.host({"attempt": attempt, "result": value})

    @patch.object(keyboard, "Session")
    def test_only_current_physical_attempt_can_start_once(self, session):
        self.command("voice_keyboard_start", attempt=11)
        self.gate.state = "idle"
        self.command("voice_keyboard_start")
        session.assert_not_called()
        self.gate.state = "starting"
        self.command("voice_keyboard_start")
        self.command("voice_keyboard_start")
        session.assert_called_once_with(self.r.keyboard_target, "hold")

    @patch.object(keyboard, "Session")
    def test_release_ack_waits_for_device_and_capture(self, session):
        self.command("voice_keyboard_start")
        k = session.return_value
        k.stop_ok = True
        self.command("released")
        k.finish.assert_not_called()
        self.gate.state = "stopping"
        k.finish.side_effect = (None, True)
        self.command("released")
        self.gate.host_stopped.assert_not_called()
        k.ending = True
        self.r._poll_keyboard()
        self.gate.host_stopped.assert_called_once()
        self.assertTrue(self.gate.host_stopped.call_args.args[1])
        self.assertIsNone(self.r.keyboard)

    @patch.object(keyboard, "Session")
    def test_later_host_release_can_clear_a_failed_acknowledgement(self, session):
        self.command("voice_keyboard_start")
        k = session.return_value
        k.stop_ok = True
        k.finish.side_effect = lambda: k.stop_ok
        self.gate.state = "stopping"
        self.command("release_failed")
        self.gate.host_stopped.assert_called_once_with(12, False, ANY)
        self.assertIs(self.r.keyboard, k)
        self.command("released")
        self.gate.host_stopped.assert_called_with(12, True, ANY)
        self.assertIsNone(self.r.keyboard)

    @patch.object(receiver.time, "monotonic", return_value=100.0)
    def test_missing_stop_reply_releases_hold_without_acknowledging_host(self, clock):
        k = self.r.keyboard = MagicMock(ending=False)
        self.r.keyboard_attempt = self.gate.attempt
        self.gate.state = "stopping"
        self.gate.phase_at = 100.0
        self.r._poll_keyboard()
        k.abandon.assert_not_called()
        clock.return_value += STOP_TIMEOUT
        self.r._poll_keyboard()
        k.abandon.assert_called_once()
        self.assertIs(self.r.keyboard, k)
        self.gate.host_stopped.assert_not_called()
        self.gate.state = "blocked"
        k.finish.return_value = True
        self.command("released")
        self.gate.host_stopped.assert_called_once_with(12, True, clock.return_value)
        self.assertIsNone(self.r.keyboard)

    def test_missing_stop_reply_does_not_send_a_toggle(self):
        k = self.r.keyboard = MagicMock(ending=False)
        self.gate.mode, self.gate.state = "toggle", "blocked"
        self.r._poll_keyboard()
        k.abandon.assert_not_called()
        k.finish.assert_not_called()

    @patch.object(receiver.time, "monotonic", return_value=100.0)
    def test_waiting_for_original_field_reports_once_and_recovers(self, clock):
        k = self.r.keyboard = MagicMock(
            ending=True, stop_waiting_for_field=True, stop_deadline=101.3
        )
        self.r.keyboard_attempt = 12
        self.r._keyboard_stop_notice = None
        k.finish.return_value = None
        self.r._poll_keyboard()
        self.r.emit.assert_not_called()
        clock.return_value = 101.4
        self.r._poll_keyboard()
        self.r._poll_keyboard()
        self.r.emit.assert_called_once_with("voice_keyboard_error", 12, "stop_focus", 101.4)
        self.assertIs(self.r.keyboard, k)
        k.finish.return_value = True
        self.r._poll_keyboard()
        self.assertIsNone(self.r.keyboard)
        self.gate.host_stopped.assert_called_with(12, True, 101.4)

    @patch.object(keyboard, "Session")
    def test_failure_does_not_fall_through_or_allow_a_second_start(self, session):
        session.side_effect = RuntimeError("no driver")
        self.command("voice_keyboard_start")
        self.command("voice_keyboard_start")
        self.assertEqual(session.call_count, 1)
        self.assertEqual(self.gate.host_result.call_args.args[:2], (12, False))

    def ending(self, identities):
        k = object.__new__(keyboard.Session)
        k.mode, k.sent, k.ending, k.stop_ok = "toggle", True, False, True
        k.identity, k.pid, k.target = "mine", 42, "original"
        k.process = MagicMock()
        k.reader = MagicMock()
        k.reader.is_alive.return_value = False
        k.process.stdin.closed = False
        k.process.poll.return_value = 0
        k.finish_sent = False
        k.capture_deadline = None
        k.active = MagicMock(side_effect=identities)
        return k

    def test_replaced_capture_never_receives_the_second_tap(self):
        k = self.ending([{"other"}, {"other"}])
        self.assertTrue(k.finish())
        k.process.stdin.write.assert_not_called()

    def test_unconfirmed_capture_never_receives_a_second_tap(self):
        k = self.ending([{"other"}, {"other"}, set()])
        k.identity = None
        self.assertIsNone(k.finish())
        k.process.stdin.write.assert_not_called()
        k.process.stdin.closed = True
        self.assertTrue(k.finish())

    def test_native_focus_change_recovers_after_manual_stop(self):
        k = self.ending([{"mine"}, set()])
        k.ending = True
        k.process.stdin.closed = True
        k.process.poll.return_value = 3
        self.assertIsNone(k.finish())
        self.assertTrue(k.finish())
        k.process.stdin.write.assert_not_called()

    @patch.object(keyboard, "service_pid", return_value=42)
    @patch.object(keyboard.focus, "current_target", return_value="original")
    def test_confirmed_capture_gets_only_one_second_tap(self, target, pid):
        k = self.ending([{"mine"}, {"mine"}, set()])
        self.assertIsNone(k.finish())
        k.process.stdin.closed = True
        self.assertTrue(k.finish())
        k.process.stdin.write.assert_called_once_with(b"finish\n")

    @patch.object(keyboard, "service_pid", return_value=42)
    @patch.object(keyboard.focus, "current_target", return_value="other")
    def test_toggle_stop_waits_for_the_original_field(self, target, pid):
        k = self.ending([{"mine"}, {"mine"}, set()])
        self.assertIsNone(k.finish())
        k.process.stdin.write.assert_not_called()
        self.assertFalse(k.process.stdin.close.called)
        target.return_value = "original"
        self.assertTrue(k.finish())
        k.process.stdin.write.assert_called_once_with(b"finish\n")

    @patch.object(keyboard, "service_pid", return_value=42)
    @patch.object(keyboard.focus, "current_target", return_value="original")
    def test_toggle_stop_rechecks_an_unavailable_capture_query(self, target, pid):
        k = self.ending([OSError("query unavailable"), {"mine"}, set()])
        self.assertFalse(k.finish())
        k.process.stdin.write.assert_not_called()
        k.process.stdin.close.assert_not_called()
        self.assertTrue(k.finish())
        k.process.stdin.write.assert_called_once_with(b"finish\n")

    def test_installed_service_routes_only_supported_versions(self):
        registry = MagicMock()
        with (
            patch.dict(sys.modules, {"winreg": registry}),
            patch.object(keyboard.sys, "platform", "win32"),
            patch.dict(keyboard.os.environ, {"RC003_DISABLE_LIVE_INPUT": "0"}),
        ):
            for version, supported in (
                ("v1.0.0.23", True),
                ("v1.1.1.12", True),
                ("v1.1.1.13", True),
                ("v1.0.0.24", False),
                ("v1.1.1.14", False),
            ):
                with self.subTest(version=version):
                    path = Path.cwd() / version
                    registry.QueryValueEx.return_value = (str(path), 1)
                    expected = path / "ImeService.exe" if supported else None
                    self.assertEqual(keyboard.installed_service(), expected)


class KeyboardCloseTests(unittest.IsolatedAsyncioTestCase):
    async def test_unconfirmed_stop_keeps_the_recording_owner(self):
        r = object.__new__(receiver.VoiceReceiver)
        k = r.keyboard = MagicMock()
        r._stop_repair = object()
        r._startup = deque()
        r.pending = None
        k.finish.return_value = False
        repair = r._stop_repair
        with patch.object(receiver, "finish_cleanup") as cleanup:
            with self.assertRaisesRegex(RuntimeError, "voice_keyboard_cleanup_unconfirmed"):
                await r.close()
        cleanup.assert_awaited_once_with(repair, cancel=True)
        k.abandon.assert_called_once_with()
        self.assertIs(r.keyboard, k)


class PreparedKeyboardTests(unittest.TestCase):
    def setUp(self):
        with patch.object(keyboard.PreparedKeyboard, "_launch"):
            self.device = keyboard.PreparedKeyboard()
        self.device.process = MagicMock()
        self.device.process.poll.return_value = None
        self.device.messages = queue.SimpleQueue()
        self.device.messages.put(b"ready")
        self.device.refresh()

    def test_exited_keyboard_unblocks_next_provider_only_after_release_and_capture_end(self):
        args = ["hold", "rctrl+l", "1", "2", "3", "4"]
        session = object.__new__(keyboard.Session)
        session.prepared = self.device
        session.number = self.device.begin(args)
        session.shortcut, session.mode = "rctrl+l", "hold"
        session.sent, session.ending, session.stop_ok = True, False, True
        session.finish_sent, session.capture_deadline = False, None
        session.identity = "owned capture"
        session.active = MagicMock(return_value={session.identity})
        self.device.reader = MagicMock()
        self.device.reader.is_alive.return_value = False
        self.device.messages.put(b"idle 1 6")
        self.device.process.poll.return_value = 6

        r = object.__new__(receiver.VoiceReceiver)
        r.keyboard = session
        r.keyboard_attempt = 1
        r._keyboard_stop_notice = None
        r.emit, r.effects = MagicMock(), MagicMock()
        r.gate = Recording()
        r.gate.attempt, r.gate.state = 1, "blocked"
        r.gate.host_released = False
        r.gate.stop_seen = 1.0
        with patch.object(win32_input, "_verified_released_raw_keys", return_value=()) as up:
            r._poll_keyboard(finish=True)
            self.assertEqual(r.gate.state, "blocked")
            up.return_value = (0xA3, 0x4C)
            r._poll_keyboard()
            self.assertEqual(r.gate.state, "blocked")
            session.active.return_value = set()
            r._poll_keyboard()
            self.assertEqual(r.gate.state, "idle")
            next_effects = r.gate.control(bytes((4, 3, 2, 2)), time.monotonic())
            self.assertIn(("host_start", 2), [(e.kind, e.attempt) for e in next_effects])
        self.assertIsNone(r.keyboard)
        self.assertEqual(self.device.result, 6)
        self.device.process.stdin.write.assert_called_once()  # The original begin only.

        next_session = object.__new__(keyboard.Session)
        next_session.prepared, next_session.sent = self.device, False
        next_session.target = "original"
        next_session.arguments = args
        next_session.active = MagicMock(return_value=set())
        next_session._launch = MagicMock()
        with patch.object(keyboard.focus, "current_target", return_value="original"):
            next_session.poll_start(True)
        next_session._launch.assert_called_once_with(args)

    def test_stale_finish_cannot_release_a_later_gesture(self):
        args = ["hold", "rctrl+l", "1", "2", "3", "4"]
        first = self.device.begin(args)
        self.device.end(first, True)
        self.device.messages.put(b"idle 1 0")
        self.device.refresh()
        second = self.device.begin(args)
        self.device.process.stdin.write.reset_mock()
        self.device.end(first, False)
        self.device.messages.put(b"idle 1 0")
        self.device.refresh()
        self.assertFalse(self.device.ready)
        self.device.process.stdin.write.assert_not_called()
        self.device.end(second, True)
        self.device.process.stdin.write.assert_called_once_with(b"finish 2\n")

    def test_genuine_field_change_can_be_followed_by_a_new_gesture(self):
        args = ["hold", "rctrl+l", "1", "2", "3", "4"]
        session = object.__new__(keyboard.Session)
        session.prepared = self.device
        session.number = self.device.begin(args)
        session.sent = True
        self.device.messages.put(b"idle 1 3")
        with self.assertRaises(keyboard.KeyboardTargetChanged):
            session.poll_start(False)
        self.assertTrue(self.device.ready)
        self.assertEqual(self.device.begin(args), 2)

    def test_dead_idle_keyboard_gets_replaced_but_unconfirmed_gesture_does_not(self):
        self.device.process.poll.return_value = 4
        for completed in (0, 1):
            with self.subTest(completed=completed):
                self.device.number, self.device.completed = 1, completed
                session = object.__new__(keyboard.Session)
                session.prepared = self.device
                session.sent = False
                session.target = "original"
                session.arguments = ["hold"]
                session.active = MagicMock(return_value=set())
                session._launch = MagicMock()
                with patch.object(keyboard.focus, "current_target", return_value="original"):
                    if completed:
                        session.poll_start(True)
                        session._launch.assert_called_once_with(["hold"])
                    else:
                        with self.assertRaises(RuntimeError):
                            session.poll_start(True)
                        session._launch.assert_not_called()

    def test_standby_exit_during_start_poll_can_continue_without_sending_a_key(self):
        self.device.ready = False
        self.device.process.poll.side_effect = (None, 7)
        session = object.__new__(keyboard.Session)
        session.prepared, session.sent = self.device, False
        session.target, session.arguments = "original", ["hold"]
        session.active = MagicMock(return_value=set())
        session._launch = MagicMock()
        session.start_deadline = time.monotonic() + 1

        with patch.object(keyboard.focus, "current_target", return_value="original"):
            session.poll_start(True)
            session._launch.assert_not_called()
            session.poll_start(True)

        self.device.process.stdin.write.assert_not_called()
        session._launch.assert_called_once_with(["hold"])
        self.assertIsNone(session.prepared)
        self.assertFalse(session.sent)

    def test_on_demand_keyboard_stays_for_hold_and_toggle_after_standby_exits(self):
        host = keyboard.KeyboardHost()
        host.keyboard = self.device
        self.device.process.poll.return_value = 7
        self.device.process.stdin.closed = False
        self.device.reader = MagicMock()
        self.device.reader.is_alive.return_value = False
        target = SimpleNamespace(hwnd=1, focus_hwnd=2, pid=3, focus_pid=4)
        launches = []

        def launch(device, arguments):
            launches.append(arguments)
            device.messages = queue.SimpleQueue()
            device.process = MagicMock()
            device.process.poll.return_value = None
            device.process.stdin.closed = False
            device.reader = MagicMock()
            device.reader.is_alive.return_value = False

        with (patch.object(keyboard.PreparedKeyboard, "_launch", new=launch),
              patch.object(keyboard, "service_pid", return_value=7),
              patch.object(keyboard.focus, "current_target", return_value=target),
              patch.object(keyboard.Session, "active", return_value=set()),
              patch.object(keyboard.config, "load_config", return_value={}),
              patch.object(keyboard.hotkeys, "read_provider_hotkey") as read):
            read.return_value = keyboard.hotkeys.VoiceHotkeySyncResult("doubao_ime", True, "read", "rctrl+l")
            first = keyboard.Session(target, "hold", host=host)
            first.poll_start(True)
            reused = host.keyboard
            self.assertIsNot(reused, self.device)
            self.device.process.stdin.write.assert_not_called()
            self.device.process.stdin.close.assert_called_once()
            self.assertEqual(len(launches), 1)
            self.assertEqual(launches[0][:2], ["--prepare", "hold"])
            self.assertFalse(first.sent)
            reused.messages.put(b"ready")
            first.poll_start(True)
            self.assertTrue(first.sent)
            reused.messages.put(b"idle 1 0")
            self.assertTrue(first.finish())
            reused.process.stdin.close.assert_not_called()

            read.return_value = keyboard.hotkeys.VoiceHotkeySyncResult("doubao_ime", True, "read", "rctrl+o")
            second = keyboard.Session(target, "toggle", host=host)
            second.poll_start(True)
            self.assertIs(second.prepared, reused)
            self.assertEqual(len(launches), 1)
            self.assertTrue(second.sent)
            self.assertTrue(reused.process.stdin.write.call_args.args[0].startswith(b"begin 2 toggle "))
            second.identity = "completed capture"
            reused.messages.put(b"idle 2 0")
            self.assertTrue(second.finish())
            reused.process.stdin.close.assert_not_called()

            host.close()
            reused.process.stdin.close.assert_called_once()
            self.assertIsNone(host.keyboard)

    def test_failed_on_demand_keyboard_is_not_recreated_in_same_gesture(self):
        host = keyboard.KeyboardHost()
        host.keyboard = self.device
        self.device.process.poll.return_value = 4
        session = object.__new__(keyboard.Session)
        session.prepared = self.device
        session.host, session.sent, session.started_keyboard = host, False, True
        with patch.object(host, "start_for") as start:
            with self.assertRaises(keyboard.KeyboardStartError):
                session.poll_start(True)
            start.assert_not_called()
