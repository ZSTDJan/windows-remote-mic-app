"""Unit tests for the cross-platform half of :mod:`ovb_rc003.app_voice_targets`.

The Windows half (window discovery, UI Automation, key injection) is exercised
on real hardware; these tests pin the registry contract and the override rules
that decide what a button-up is allowed to undo.
"""

from __future__ import annotations

import threading
import time
import unittest
import unittest.mock
from types import SimpleNamespace

from ovb_rc003 import app_voice_targets as targets
from ovb_rc003 import key_mapping


class RegistryTests(unittest.TestCase):
    def test_target_ids_are_unique(self) -> None:
        ids = targets.target_ids()
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_target_is_well_formed(self) -> None:
        for target in targets.TARGETS:
            with self.subTest(target=target.target_id):
                self.assertIn(target.trigger, targets.VALID_TRIGGERS)
                self.assertTrue(target.process_names)
                if target.trigger == targets.TRIGGER_HOTKEY:
                    self.assertTrue(target.hotkey, "hotkey targets must name a chord")
                elif target.trigger in {targets.TRIGGER_HOLD, targets.TRIGGER_CLICK}:
                    self.assertTrue(
                        target.control_names, "control targets must name a control"
                    )

    def test_process_lookup_ignores_case(self) -> None:
        self.assertEqual(
            targets.target_for_process("weixin.exe").target_id, targets.TARGET_WECHAT
        )
        self.assertIsNone(targets.target_for_process("notepad.exe"))

    def test_every_declared_session_chord_resolves_to_keys(self) -> None:
        # A chord that cannot be turned into virtual keys would only blow up at
        # press time, after the window was already dragged to the foreground.
        for target in targets.TARGETS:
            for field in ("session_search", "session_prev", "session_next"):
                raw = getattr(target, field)
                if not raw:
                    continue
                with self.subTest(target=target.target_id, field=field):
                    for token in targets.parse_hotkey(raw):
                        self.assertIsInstance(targets.virtual_key_for(token), int)


class SessionSwitchTests(unittest.TestCase):
    """Conversation switching must refuse to guess; a wrong chord types text."""

    def test_codex_exposes_previous_and_next(self) -> None:
        codex = targets.target_for(targets.TARGET_CODEX)
        self.assertEqual(targets.parse_hotkey(codex.session_prev), ("lctrl", "lshift", "["))
        self.assertEqual(targets.parse_hotkey(codex.session_next), ("lctrl", "lshift", "]"))
        # Brackets are OEM keys: they need explicit VK entries, not ord().
        self.assertEqual(targets.virtual_key_for("["), 0xDB)
        self.assertEqual(targets.virtual_key_for("]"), 0xDD)

    def test_doubao_exposes_search_and_prev_next(self) -> None:
        # Read straight off 豆包工作 → 设置 → 快捷键设置.
        doubao = targets.target_for(targets.TARGET_DOUBAO_VOICE)
        self.assertEqual(targets.parse_hotkey(doubao.session_search), ("lctrl", "g"))
        self.assertEqual(
            targets.parse_hotkey(doubao.session_prev), ("lctrl", "lshift", "'")
        )
        self.assertEqual(
            targets.parse_hotkey(doubao.session_next), ("lctrl", "lshift", ";")
        )
        # The apostrophe and semicolon keys are OEM keys as well.
        self.assertEqual(targets.virtual_key_for("'"), 0xDE)
        self.assertEqual(targets.virtual_key_for(";"), 0xBA)

    def test_native_and_focus_view_of_one_app_agree(self) -> None:
        # Both registry rows describe Doubao; a chord edited on one side only
        # would make the same physical key behave differently per trigger.
        native = targets.target_for(targets.TARGET_DOUBAO)
        focus = targets.target_for(targets.TARGET_DOUBAO_VOICE)
        self.assertEqual(native.session_search, focus.session_search)
        self.assertEqual(native.session_prev, focus.session_prev)
        self.assertEqual(native.session_next, focus.session_next)

    def test_unverified_chord_is_refused_not_guessed(self) -> None:
        wechat = targets.target_for(targets.TARGET_WECHAT)
        for direction in ("prev", "next", "search"):
            with self.subTest(direction=direction):
                with self.assertRaises(targets.AppVoiceTargetError):
                    targets.session_chord(wechat, direction)

    def test_unknown_direction_is_rejected(self) -> None:
        codex = targets.target_for(targets.TARGET_CODEX)
        with self.assertRaises(targets.AppVoiceTargetError):
            targets.session_chord(codex, "sideways")

    def test_step_reports_failure_before_touching_any_window(self) -> None:
        session = targets.AppVoiceSession()
        # No chord is registered for QQ, so this must fail on the registry
        # lookup - if it reached ensure_window() the test would try to launch
        # the real application.
        self.assertFalse(session.step_session(targets.TARGET_QQ, "next"))
        self.assertIsInstance(session.last_error, targets.AppVoiceTargetError)

    def test_search_reports_failure_before_touching_any_window(self) -> None:
        session = targets.AppVoiceSession()
        self.assertFalse(
            session.open_session_search(targets.target_for(targets.TARGET_WECHAT), "价格")
        )
        self.assertIsInstance(session.last_error, targets.AppVoiceTargetError)


class NormalizationTests(unittest.TestCase):
    def test_known_ids_and_display_names_resolve(self) -> None:
        self.assertEqual(targets.normalize_target_id("dsh"), targets.TARGET_DSH)
        self.assertEqual(targets.normalize_target_id("  DSH  "), targets.TARGET_DSH)
        self.assertEqual(
            targets.normalize_target_id("DeepSeek Harness"), targets.TARGET_DSH
        )

    def test_unknown_and_empty_values_resolve_to_none(self) -> None:
        for value in (None, "", "   ", "photoshop"):
            with self.subTest(value=value):
                self.assertIsNone(targets.normalize_target_id(value))

    def test_target_for_rejects_unknown(self) -> None:
        with self.assertRaises(targets.TargetUnknownError):
            targets.target_for("nope")


class OverrideTests(unittest.TestCase):
    def test_empty_override_is_identity(self) -> None:
        base = targets.target_for(targets.TARGET_DSH)
        self.assertIs(targets.apply_overrides(base, None), base)
        self.assertEqual(targets.apply_overrides(base, {}), base)

    def test_trigger_must_be_known(self) -> None:
        base = targets.target_for(targets.TARGET_DSH)
        self.assertEqual(
            targets.apply_overrides(base, {"trigger": "telepathy"}).trigger,
            targets.TRIGGER_CLICK,
        )

    def test_hotkey_control_names_and_launch_can_be_overridden(self) -> None:
        base = targets.target_for(targets.TARGET_WECHAT)
        patched = targets.apply_overrides(
            base,
            {
                "hotkey": " rctrl+rwin ",
                "control_names": [" 按住说话 ", ""],
                "launch": ["C:/apps/Weixin.exe"],
                "launch_timeout": 5,
            },
        )
        self.assertEqual(patched.hotkey, "rctrl+rwin")
        self.assertEqual(patched.control_names, ("按住说话",))
        self.assertEqual(patched.launch, ("C:/apps/Weixin.exe",))
        self.assertEqual(patched.launch_timeout, 5.0)

    def test_invalid_values_are_ignored(self) -> None:
        base = targets.target_for(targets.TARGET_QQ)
        patched = targets.apply_overrides(
            base,
            {"hotkey": "   ", "control_names": [], "launch": [], "launch_timeout": -1},
        )
        self.assertEqual(patched, base)


class ReleaseTests(unittest.TestCase):
    def test_release_action_matches_trigger(self) -> None:
        self.assertEqual(
            targets.release_action(targets.target_for(targets.TARGET_WECHAT)),
            "hotkey_up",
        )
        self.assertEqual(
            targets.release_action(targets.target_for(targets.TARGET_QQ)),
            "hotkey_up",
        )
        self.assertEqual(
            targets.release_action(targets.target_for(targets.TARGET_DSH)), "none"
        )

    def test_qq_uses_its_own_hold_chord_not_a_toolbar_click(self) -> None:
        # QQ 设置 → 快捷键: "语音输入文字：在 QQ 内按住 Win+Alt".  A chord beats
        # clicking the toolbar button, which has no hint and moves with the UI.
        qq = targets.target_for(targets.TARGET_QQ)
        self.assertEqual(qq.trigger, targets.TRIGGER_HOTKEY)
        self.assertEqual(targets.parse_hotkey(qq.hotkey), ("lwin", "lalt"))
        self.assertEqual(targets.release_action(qq), "hotkey_up")

    def test_qq_does_not_filter_windows_by_title(self) -> None:
        # QQ keeps two top-level windows: the 360 px panel (title "QQ", no
        # composer) and the chat window (title = conversation name).  A title
        # hint of "QQ" would always raise the panel and drop the chord.
        self.assertEqual(targets.target_for(targets.TARGET_QQ).window_title_hints, ())

    def test_session_without_press_releases_cleanly(self) -> None:
        session = targets.AppVoiceSession()
        self.assertTrue(session.release())
        self.assertIsNone(session.active_target)

    def test_extended_keys_are_released_with_the_extended_flag(self) -> None:
        # Sending RAlt down and up without KEYEVENTF_EXTENDEDKEY leaves RAlt
        # logically held: Notepad and Electron editors stop typing while WeChat
        # still looks fine.  Every extended key must carry the flag both ways.
        sent: list[int] = []
        original = targets._send_input
        targets._send_input = lambda event: sent.append(event.union.ki.dwFlags)  # type: ignore[assignment]
        try:
            targets._send_key(0xA5, up=False)  # RAlt
            targets._send_key(0xA5, up=True)
            targets._send_key(0x5B, up=True)  # LWin
            targets._send_key(0xA4, up=True)  # LAlt is *not* extended
        finally:
            targets._send_input = original  # type: ignore[assignment]
        # Down and up must agree on the extended flag, otherwise the key-up is
        # delivered for a different key identity and the press leaks.
        self.assertTrue(sent[0] & targets._KEYEVENTF_EXTENDEDKEY)
        self.assertFalse(sent[0] & targets._KEYEVENTF_KEYUP)
        self.assertTrue(sent[1] & targets._KEYEVENTF_EXTENDEDKEY)
        self.assertTrue(sent[1] & targets._KEYEVENTF_KEYUP)
        self.assertTrue(sent[2] & targets._KEYEVENTF_EXTENDEDKEY)
        self.assertFalse(sent[3] & targets._KEYEVENTF_EXTENDEDKEY)

    def test_release_sweeps_modifiers_even_without_an_active_target(self) -> None:
        # The release edge can arrive in a different process than the press
        # (probe CLI), and a crashed worker leaves _active empty: the sweep must
        # not depend on knowing which key was pressed.
        session = targets.AppVoiceSession()
        swept: list[tuple[int, bool]] = []
        original = targets._send_key
        targets._send_key = lambda vk, up: swept.append((vk, up))  # type: ignore[assignment]
        try:
            with unittest.mock.patch.object(targets, "os", SimpleNamespace(name="nt")):
                self.assertTrue(session.release())
        finally:
            targets._send_key = original  # type: ignore[assignment]
        self.assertEqual({vk for vk, up in swept if up}, set(targets._MODIFIER_VKS))

    def test_native_target_refuses_direct_drive(self) -> None:
        session = targets.AppVoiceSession()
        self.assertFalse(session.press(targets.TARGET_DOUBAO))
        self.assertIsInstance(session.last_error, targets.AppVoiceTargetError)


class _RecordingSession:
    """Stand-in session that records the order of press and release calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.release_gate: threading.Event | None = None

    def target(self, target_id: object):
        return targets.target_for(target_id)

    def press(self, target_id: object) -> bool:
        self.calls.append(f"press:{target_id}")
        gate = self.release_gate
        if gate is not None:
            gate.wait(2.0)
        return True

    def release(self) -> bool:
        self.calls.append("release")
        return True


class RouterTests(unittest.TestCase):
    def _router(self) -> tuple[targets.AppVoiceRouter, _RecordingSession]:
        router = targets.AppVoiceRouter()
        recorder = _RecordingSession()
        router.session = recorder  # type: ignore[assignment]
        return router, recorder

    def test_press_then_release_runs_in_order(self) -> None:
        router, recorder = self._router()
        self.assertTrue(router.request_press(targets.TARGET_WECHAT))
        for _ in range(100):
            if not router.busy:
                break
            time.sleep(0.01)
        router.request_release()
        self.assertEqual(recorder.calls, ["press:wechat", "release"])

    def test_release_during_press_is_applied_afterwards(self) -> None:
        router, recorder = self._router()
        recorder.release_gate = threading.Event()
        self.assertTrue(router.request_press(targets.TARGET_DSH))
        # The release edge arrives while the press worker is still locating
        # the target; it must not be lost and must not block the caller.
        started = time.monotonic()
        router.request_release()
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(recorder.calls, ["press:dsh"])
        recorder.release_gate.set()
        for _ in range(200):
            if len(recorder.calls) == 2:
                break
            time.sleep(0.01)
        self.assertEqual(recorder.calls, ["press:dsh", "release"])

    def test_second_press_is_rejected_while_one_is_running(self) -> None:
        router, recorder = self._router()
        recorder.release_gate = threading.Event()
        self.assertTrue(router.request_press(targets.TARGET_WECHAT))
        self.assertFalse(router.request_press(targets.TARGET_QQ))
        recorder.release_gate.set()
        for _ in range(200):
            if not router.busy:
                break
            time.sleep(0.01)

    def test_unknown_target_is_rejected_without_starting_work(self) -> None:
        router, recorder = self._router()
        self.assertFalse(router.request_press("photoshop"))
        self.assertEqual(recorder.calls, [])


class FocusTargetTests(unittest.TestCase):
    """TRIGGER_FOCUS only activates a window; the microphone pipeline speaks."""

    def test_focus_targets_are_registered_and_declare_a_band(self) -> None:
        for target_id in (targets.TARGET_DOUBAO_VOICE, targets.TARGET_CODEX):
            with self.subTest(target=target_id):
                target = targets.target_for(target_id)
                self.assertEqual(target.trigger, targets.TRIGGER_FOCUS)
                self.assertGreater(target.composer_band, 0)
                self.assertEqual(targets.release_action(target), "none")

    def test_focus_trigger_is_a_valid_shape(self) -> None:
        self.assertIn(targets.TRIGGER_FOCUS, targets.VALID_TRIGGERS)

    def test_activate_refuses_a_click_target(self) -> None:
        session = targets.AppVoiceSession()
        self.assertFalse(session.activate(targets.TARGET_HERMES))
        self.assertIsInstance(session.last_error, targets.AppVoiceTargetError)

    def test_activate_is_not_reachable_through_press(self) -> None:
        # A focus target must never be driven by the click/hotkey press path,
        # otherwise a second voice session would start behind the pipeline.
        session = targets.AppVoiceSession()
        session.target = lambda target_id: targets.target_for(targets.TARGET_DOUBAO_VOICE)  # type: ignore[assignment]
        self.assertFalse(session.press(targets.TARGET_DOUBAO_VOICE))


class MappingTests(unittest.TestCase):
    """The binding file must carry the chosen target without loosening the schema."""

    def test_round_trip_keeps_the_target(self) -> None:
        action = key_mapping.ButtonAction(
            key_mapping.ActionKind.APP_VOICE, voice_target="wechat"
        )
        data = action.to_dict()
        self.assertEqual(data["kind"], "app_voice")
        self.assertEqual(data["voice_target"], "wechat")
        self.assertEqual(key_mapping.ButtonAction.from_dict(data), action)

    def test_target_is_required(self) -> None:
        for value in ("", "   ", None, 7):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    key_mapping.ButtonAction.from_dict(
                        {"kind": "app_voice", "voice_target": value}
                    )

    def test_only_a_registry_slug_is_accepted(self) -> None:
        for value in ("we chat", " c:/windows/system32/cmd.exe ", "a" * 33, "微信"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    key_mapping.normalize_voice_target(value)

    def test_other_actions_may_not_carry_a_target(self) -> None:
        with self.assertRaises(ValueError):
            key_mapping.ButtonAction.from_dict(
                {"kind": "key_combo", "keys": ["a"], "voice_target": "wechat"}
            )

    def test_voice_action_set_keeps_the_mic_owned_by_the_provider(self) -> None:
        self.assertNotIn(key_mapping.ActionKind.APP_VOICE, key_mapping.VOICE_ACTION_KINDS)


if __name__ == "__main__":
    unittest.main()
