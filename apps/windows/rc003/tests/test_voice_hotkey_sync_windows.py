import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from ovb_rc003 import voice_hotkey_sync_windows


class VoiceHotkeyDefaultsTests(unittest.TestCase):
    def test_all_providers_reject_non_replayable_keys_with_a_specific_reason(self):
        for provider in ("sogou", "wetype", "doubao_ime", "custom"):
            for token, reason in (("numpad_left", "NumLock"), ("vk_00", "无效"),
                                  ("vk_e7", "文字输入"), ("vk_01", "鼠标")):
                with self.subTest(provider=provider, token=token):
                    result = voice_hotkey_sync_windows.validate_provider_hotkey(provider, "lctrl+" + token)
                    self.assertFalse(result.ok)
                    self.assertIn(reason, result.message)

    def test_defaults_match_each_supported_provider_shortcut(self):
        self.assertEqual(voice_hotkey_sync_windows.default_hotkey("sogou"), "rctrl")
        self.assertEqual(
            voice_hotkey_sync_windows.default_hotkey("wetype"), "lctrl+lwin"
        )
        self.assertEqual(
            voice_hotkey_sync_windows.default_hotkey("doubao_ime"), "ralt"
        )
        self.assertEqual(voice_hotkey_sync_windows.default_hotkey("custom"), "ralt")

    def test_removed_windows_dictation_provider_is_not_read(self):
        result = voice_hotkey_sync_windows.read_provider_hotkey(
            "windows_dictation", platform="win32"
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "unsupported_provider")


class ChatterflyVoiceHotkeyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "ChatterflyPY.users" / "00000001" / "env.ini"
        self.path.parent.mkdir(parents=True)
        self.write_config()
        patcher = mock.patch.object(
            voice_hotkey_sync_windows, "_chatterfly_scan_token",
            side_effect=lambda scan: {0x0B: "0", 0x1E: "a", 0x39: "space"}[scan],
        )
        self.scan = patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, shortcut="0000140B", active="1", *, encoding="utf-16"):
        self.path.write_text(
            "[Setting]\nYbVoiceInputHotkey=" + shortcut
            + "\nYbVoiceInputHotkeyActive=" + active
            + "\nYbVoiceCmdHotkey=00001426\n[Unrelated]\nKeep=100%\n",
            encoding=encoding,
        )

    def read(self, **kwargs):
        return voice_hotkey_sync_windows.read_provider_hotkey(
            "chatterfly", platform="win32", appdata=self.root, **kwargs
        )

    def test_reads_voice_input_for_both_modes_without_modifying_provider(self):
        original = self.path.read_bytes()
        for trigger in ("hold", "toggle"):
            with self.subTest(trigger=trigger):
                result = self.read(trigger=trigger)
                self.assertTrue(result.ok, result.message)
                self.assertEqual(result.hotkey, "rctrl+rshift+0")
                self.assertEqual(self.path.read_bytes(), original)

    def test_preserves_each_modifier_side_and_modifier_only_chords(self):
        expected = {
            "00000200": "lctrl", "00000400": "rctrl",
            "00000800": "lshift", "00001000": "rshift",
            "00002000": "lalt", "00004000": "ralt",
            "00008000": "lwin", "00010000": "rwin",
            "00000A1E": "lctrl+lshift+a", "00004439": "rctrl+ralt+space",
        }
        for raw, shortcut in expected.items():
            with self.subTest(raw=raw):
                self.write_config(raw, encoding="utf-8-sig")
                self.assertEqual(self.read().hotkey, shortcut)

    def test_rejects_sequences_unknown_flags_empty_and_invalid_encoding(self):
        for raw in ("00000400,00000400", "0002010B", "00000000", "140B", "G000140B"):
            with self.subTest(raw=raw):
                self.write_config(raw)
                result = self.read()
                self.assertFalse(result.ok)
                self.assertEqual(result.hotkey, "")
        self.path.write_bytes(b"\xff\xfe\xff")
        self.assertEqual(self.read().code, "read_failed")

    def test_disabled_and_missing_activation_are_not_guessed(self):
        self.write_config(active="0")
        self.assertEqual(self.read().code, "disabled")
        self.path.write_text("[Setting]\nYbVoiceInputHotkey=0000140B\n", encoding="utf-16")
        self.assertEqual(self.read().code, "read_failed")

    def test_does_not_choose_a_profile_by_age_or_account_number(self):
        second = self.path.parent.parent / "00000002" / "env.ini"
        second.parent.mkdir()
        second.write_bytes(self.path.read_bytes())
        self.assertEqual(self.read().code, "ambiguous_profile")

    def test_missing_unreadable_and_unsupported_scan_keep_no_result(self):
        self.path.unlink()
        self.assertEqual(self.read().code, "not_found")
        self.write_config()
        with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
            self.assertEqual(self.read().code, "read_failed")
        self.scan.side_effect = ValueError("unknown scan")
        self.assertEqual(self.read().code, "read_failed")

    def test_non_windows_does_not_resolve_windows_profile(self):
        with mock.patch.object(voice_hotkey_sync_windows, "_chatterfly_local_low") as resolve:
            result = voice_hotkey_sync_windows.read_provider_hotkey("chatterfly", platform="linux")
        self.assertEqual(result.code, "unsupported_platform")
        resolve.assert_not_called()


class SogouVoiceHotkeyTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.appdata = Path(self._tmpdir.name)
        self.path = (
            self.appdata / "sogou_voice_assistant_pc" / "config.json"
        )
        self.path.parent.mkdir(parents=True)
        self.document = {
            "setting": {
                "shortcutKeysPress": ["LeftCtrl", "LeftShift", "F7"],
                "shortcutKeysFree": [],
                "longPressEnabled": True,
                "freespeakEnabled": False,
            },
            "unrelated": {"keep": True},
        }
        self.path.write_text(
            json.dumps(self.document, ensure_ascii=False),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_reads_sogou_current_hold_shortcut(self):
        result = voice_hotkey_sync_windows.read_provider_hotkey(
            "sogou", platform="win32", appdata=self.appdata
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.hotkey, "lctrl+lshift+f7")

    def test_accepts_sogou_single_right_ctrl(self):
        result = voice_hotkey_sync_windows.validate_provider_hotkey(
            "sogou", "rctrl"
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.hotkey, "rctrl")

    def test_rejects_sogou_single_letter(self):
        result = voice_hotkey_sync_windows.validate_provider_hotkey("sogou", "a")

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "unsupported_single_key")
        self.assertIn("单键", result.message)

    def test_rejects_sogou_shortcut_longer_than_three_keys(self):
        result = voice_hotkey_sync_windows.validate_provider_hotkey(
            "sogou", "lctrl+lshift+lalt+f9"
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "too_many_keys")

    def test_rejects_key_not_supported_by_sogou(self):
        before = self.path.read_bytes()
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
        ) as process_check:
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "lctrl+volume_up",
                platform="win32",
                appdata=self.appdata,
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "unsupported_key")
        self.assertEqual(self.path.read_bytes(), before)
        process_check.assert_not_called()

    def test_converts_sogou_win_direction_and_punctuation_names(self):
        self.assertEqual(
            voice_hotkey_sync_windows._hotkey_to_provider_tokens(
                "lctrl+lwin+up"
            ),
            ["LeftCtrl", "LeftMeta", "Up"],
        )
        self.assertEqual(
            voice_hotkey_sync_windows._provider_tokens_to_hotkey(
                ["RightMeta", "BracketLeft"]
            ),
            "rwin+left_bracket",
        )

    def test_reads_sogou_generic_modifier_names_from_existing_config(self):
        self.assertEqual(
            voice_hotkey_sync_windows._provider_tokens_to_hotkey(
                ["Ctrl", "Meta", "F8"]
            ),
            "ctrl+win+f8",
        )

    def test_reports_unrepresentable_sogou_numpad_enter(self):
        with self.assertRaisesRegex(ValueError, "不能区分数字键盘 Enter"):
            voice_hotkey_sync_windows._provider_tokens_to_hotkey(
                ["LeftCtrl", "NumpadEnter"]
            )

    def test_writes_and_verifies_sogou_without_changing_other_settings(self):
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ):
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "lctrl+lshift+f9",
                platform="win32",
                appdata=self.appdata,
            )

        self.assertTrue(result.ok)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["setting"]["shortcutKeysPress"],
            ["LeftCtrl", "LeftShift", "F9"],
        )
        self.assertTrue(saved["setting"]["longPressEnabled"])
        self.assertEqual(saved["unrelated"], {"keep": True})
        self.assertIsNotNone(result.write_receipt)

    def test_guarded_restore_recovers_exact_original_provider_document(self):
        original = {
            "setting": {
                "shortcutKeysPress": ["LeftCtrl", "LeftShift", "F7"],
                "longPressEnabled": False,
                "freespeakEnabled": True,
            },
            "unrelated": {"keep": "original"},
        }
        self.path.write_text(
            json.dumps(original, ensure_ascii=False, indent="\t") + "\n",
            encoding="utf-8",
        )
        original_bytes = self.path.read_bytes()
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ):
            written = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "lctrl+lshift+f9",
                platform="win32",
                appdata=self.appdata,
            )
            restored = voice_hotkey_sync_windows.restore_provider_write(
                "sogou",
                written.write_receipt,
                platform="win32",
                appdata=self.appdata,
            )

        self.assertTrue(written.ok)
        self.assertTrue(restored.ok)
        self.assertEqual(restored.hotkey, "lctrl+lshift+f7")
        self.assertEqual(self.path.read_bytes(), original_bytes)

    def test_guarded_restore_preserves_newer_external_document(self):
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ):
            written = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "lctrl+lshift+f9",
                platform="win32",
                appdata=self.appdata,
            )
            newer = {
                "setting": {
                    "shortcutKeysPress": ["RightCtrl"],
                    "longPressEnabled": False,
                    "freespeakEnabled": True,
                },
                "unrelated": {"keep": "external"},
            }
            self.path.write_text(
                json.dumps(newer, ensure_ascii=False),
                encoding="utf-8",
            )
            newer_bytes = self.path.read_bytes()
            restored = voice_hotkey_sync_windows.restore_provider_write(
                "sogou",
                written.write_receipt,
                platform="win32",
                appdata=self.appdata,
            )

        self.assertFalse(restored.ok)
        self.assertEqual(restored.code, "conflict")
        self.assertEqual(self.path.read_bytes(), newer_bytes)

    def test_writes_sogou_with_its_native_win_and_direction_names(self):
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ):
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "lctrl+lwin+up",
                platform="win32",
                appdata=self.appdata,
            )

        self.assertTrue(result.ok)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["setting"]["shortcutKeysPress"],
            ["LeftCtrl", "LeftMeta", "Up"],
        )

    def test_refuses_to_rewrite_a_running_sogou_assistant(self):
        before = self.path.read_bytes()
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=True,
        ):
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "rctrl",
                platform="win32",
                appdata=self.appdata,
            )

        self.assertTrue(result.ok)
        self.assertEqual((result.code, result.hotkey), ("local_only", "rctrl"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_refuses_to_write_when_sogou_process_state_cannot_be_checked(self):
        before = self.path.read_bytes()
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=None,
        ):
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "rctrl",
                platform="win32",
                appdata=self.appdata,
            )

        self.assertTrue(result.ok)
        self.assertEqual((result.code, result.hotkey), ("local_only", "rctrl"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_cancelled_sogou_sync_does_not_replace_the_provider_file(self):
        before = self.path.read_bytes()
        cancellation = threading.Event()
        cancellation.set()
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ), mock.patch.object(
            voice_hotkey_sync_windows,
            "_replace_bytes_atomically",
        ) as replace:
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "lctrl+lshift+f9",
                platform="win32",
                appdata=self.appdata,
                cancel_event=cancellation,
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "cancelled")
        self.assertEqual(self.path.read_bytes(), before)
        replace.assert_not_called()

    def test_sogou_sync_rechecks_cancellation_immediately_before_replace(self):
        before = self.path.read_bytes()
        cancellation = threading.Event()
        cancellation.set()
        with mock.patch.object(os, "replace") as replace:
            with self.assertRaises(
                voice_hotkey_sync_windows._ProviderWriteCancelled
            ):
                voice_hotkey_sync_windows._replace_bytes_atomically(
                    self.path,
                    b"replacement",
                    cancel_event=cancellation,
                )

        self.assertEqual(self.path.read_bytes(), before)
        replace.assert_not_called()

    def test_sogou_rollback_rejects_a_newer_file_receipt(self):
        before = self.path.read_bytes()
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ), mock.patch.object(
            voice_hotkey_sync_windows,
            "_replace_bytes_atomically",
        ) as replace:
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "rctrl",
                platform="win32",
                appdata=self.appdata,
                expected_current_sha256="not-the-current-file",
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "conflict")
        self.assertEqual(self.path.read_bytes(), before)
        replace.assert_not_called()

    def test_sogou_rollback_rejects_a_newer_external_shortcut(self):
        before = self.path.read_bytes()
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ), mock.patch.object(
            voice_hotkey_sync_windows,
            "_replace_bytes_atomically",
        ) as replace:
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "rctrl",
                platform="win32",
                appdata=self.appdata,
                expected_current="lctrl+lshift+f9",
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "conflict")
        self.assertEqual(result.hotkey, "lctrl+lshift+f7")
        self.assertEqual(self.path.read_bytes(), before)
        replace.assert_not_called()

    def test_read_permission_error_leaves_sogou_untouched_and_allows_local_save(self):
        before = self.path.read_bytes()
        with mock.patch.object(
            Path,
            "read_bytes",
            side_effect=PermissionError("access denied"),
        ), mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ):
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "rctrl",
                platform="win32",
                appdata=self.appdata,
            )

        self.assertTrue(result.ok)
        self.assertEqual((result.code, result.hotkey), ("local_only", "rctrl"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_reports_actual_sogou_hotkey_when_rollback_fails(self):
        real_read = voice_hotkey_sync_windows._read_sogou_hotkey
        real_replace = voice_hotkey_sync_windows._replace_bytes_atomically
        read_count = 0
        replace_count = 0

        def read_with_first_verification_failure(*, appdata):
            nonlocal read_count
            read_count += 1
            if read_count == 1:
                return voice_hotkey_sync_windows.VoiceHotkeySyncResult(
                    "sogou", False, "read_failed", message="verification failed"
                )
            return real_read(appdata=appdata)

        def replace_with_rollback_failure(path, content, **kwargs):
            nonlocal replace_count
            replace_count += 1
            if replace_count == 2:
                raise OSError("rollback locked")
            real_replace(path, content, **kwargs)

        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ), mock.patch.object(
            voice_hotkey_sync_windows,
            "_read_sogou_hotkey",
            side_effect=read_with_first_verification_failure,
        ), mock.patch.object(
            voice_hotkey_sync_windows,
            "_replace_bytes_atomically",
            side_effect=replace_with_rollback_failure,
        ):
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "lctrl+lshift+f9",
                platform="win32",
                appdata=self.appdata,
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "rollback_failed")
        self.assertEqual(result.hotkey, "lctrl+lshift+f9")

    def test_failed_write_does_not_overwrite_a_newer_external_change(self):
        real_read = voice_hotkey_sync_windows._read_sogou_hotkey
        external_document = dict(self.document)
        external_document["setting"] = dict(self.document["setting"])
        external_document["setting"]["shortcutKeysPress"] = ["LeftCtrl", "F11"]
        read_count = 0

        def read_with_external_change(*, appdata):
            nonlocal read_count
            read_count += 1
            if read_count == 1:
                self.path.write_text(
                    json.dumps(external_document, ensure_ascii=False),
                    encoding="utf-8",
                )
                return voice_hotkey_sync_windows.VoiceHotkeySyncResult(
                    "sogou", False, "read_failed", message="verification failed"
                )
            return real_read(appdata=appdata)

        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_sogou_voice_process_running",
            return_value=False,
        ), mock.patch.object(
            voice_hotkey_sync_windows,
            "_read_sogou_hotkey",
            side_effect=read_with_external_change,
        ):
            result = voice_hotkey_sync_windows.sync_provider_hotkey(
                "sogou",
                "lctrl+lshift+f9",
                platform="win32",
                appdata=self.appdata,
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "rollback_failed")
        self.assertEqual(result.hotkey, "lctrl+f11")
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8"))["setting"][
                "shortcutKeysPress"
            ],
            ["LeftCtrl", "F11"],
        )


class WeTypeVoiceHotkeyTests(unittest.TestCase):
    def test_explicit_read_dispatches_to_the_settings_reader(self):
        expected = voice_hotkey_sync_windows.VoiceHotkeySyncResult(
            "wetype",
            True,
            "read",
            "lctrl+lshift+f9",
            "已读取微信输入法的按住型快捷键。",
        )
        with mock.patch.object(
            voice_hotkey_sync_windows,
            "_read_wetype_hotkey",
            return_value=expected,
        ) as reader:
            result = voice_hotkey_sync_windows.read_provider_hotkey(
                "wetype", platform="win32", allow_settings_window=True
            )

        self.assertEqual(result, expected)
        reader.assert_called_once_with(cancel_event=None)

    def test_parses_the_hold_shortcut_text_from_wetype_settings(self):
        for text, expected in {
            "左Ctrl + [": "lctrl+left_bracket",
            "左Ctrl+PageUp": "lctrl+page_up",
            "左Ctrl+Tab": "lctrl+tab",
            "左Ctrl+小键盘加号": "lctrl+numpad_add",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(voice_hotkey_sync_windows._parse_wetype_settings_shortcut(text), expected)
        self.assertEqual(
            voice_hotkey_sync_windows._parse_wetype_settings_shortcut(
                "左 Ctrl 左 Shift F9"
            ),
            "lctrl+lshift+f9",
        )

    def test_rejects_old_statusbar_hint_as_a_settings_value(self):
        with self.assertRaises(ValueError):
            voice_hotkey_sync_windows._parse_wetype_settings_shortcut(
                "长按 左Ctrl+左Shift+F9 可使用语音输入"
            )

    def test_silent_read_does_not_open_or_read_wetype_ui(self):
        with mock.patch.object(voice_hotkey_sync_windows, "_read_wetype_hotkey") as reader:
            result = voice_hotkey_sync_windows.read_provider_hotkey("wetype", platform="win32")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "local_only")
        reader.assert_not_called()

    def test_settings_read_failure_never_returns_an_old_shortcut(self):
        from ovb_rc003 import wetype_settings_hotkey_windows as reader

        with mock.patch.object(reader, "read_hold_shortcut", side_effect=reader.SettingsReadError("open_failed", "无法打开")):
            result = voice_hotkey_sync_windows.read_provider_hotkey("wetype", platform="win32", allow_settings_window=True)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "open_failed")
        self.assertEqual(result.hotkey, "")

    def test_settings_value_preserves_modifier_sides(self):
        self.assertEqual(voice_hotkey_sync_windows._parse_wetype_settings_shortcut("左 Ctrl 左 Win"), "lctrl+lwin")
        self.assertEqual(voice_hotkey_sync_windows._parse_wetype_settings_shortcut("右 Alt"), "ralt")

    def test_sync_validates_and_returns_the_locally_saved_wetype_shortcut(self):
        result = voice_hotkey_sync_windows.sync_provider_hotkey(
            "wetype", "lctrl+lshift+f9", platform="win32"
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.code, "local_only")
        self.assertEqual(result.hotkey, "lctrl+lshift+f9")
        self.assertIn("与微信输入法中的按住型快捷键一致", result.message)

    def test_validation_accepts_supported_wetype_shortcuts(self):
        for shortcut in ("lctrl+lwin", "lctrl+lshift+f9", "ralt"):
            with self.subTest(shortcut=shortcut):
                result = voice_hotkey_sync_windows.validate_provider_hotkey(
                    "wetype", shortcut
                )

                self.assertTrue(result.ok)
                self.assertEqual(result.code, "valid")

    def test_validation_rejects_an_empty_wetype_shortcut(self):
        result = voice_hotkey_sync_windows.validate_provider_hotkey("wetype", "")

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "invalid_hotkey")

    def test_validation_rejects_a_wetype_letter_without_a_modifier(self):
        result = voice_hotkey_sync_windows.validate_provider_hotkey("wetype", "a")

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "missing_modifier")

    def test_validation_rejects_a_wetype_shortcut_longer_than_three_keys(self):
        result = voice_hotkey_sync_windows.validate_provider_hotkey(
            "wetype", "lctrl+lshift+lalt+f9"
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "too_many_keys")

    def test_validation_rejects_wetype_blocked_function_keys(self):
        for shortcut in ("lctrl+volume_up", "lctrl+vk_5f", "lctrl+vk_b4"):
            with self.subTest(shortcut=shortcut):
                result = voice_hotkey_sync_windows.validate_provider_hotkey(
                    "wetype", shortcut
                )

                self.assertFalse(result.ok)
                self.assertEqual(result.code, "unsupported_key")

    def test_validation_rejects_equivalent_wetype_modifiers(self):
        result = voice_hotkey_sync_windows.validate_provider_hotkey(
            "wetype", "lctrl+rctrl"
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "duplicate_modifier")

    def test_validation_rejects_wetype_input_method_switch_chords(self):
        result = voice_hotkey_sync_windows.validate_provider_hotkey(
            "wetype", "lctrl+lshift"
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "reserved_hotkey")

    def test_custom_program_keeps_unrestricted_single_key_support(self):
        result = voice_hotkey_sync_windows.sync_provider_hotkey(
            "custom", "a", platform="win32"
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.hotkey, "a")


class DoubaoVoiceHotkeyTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.appdata = Path(self._tmpdir.name)
        self.path = self.appdata / "DoubaoIme" / "conf" / "config.json"
        self.path.parent.mkdir(parents=True)

    def tearDown(self):
        self._tmpdir.cleanup()

    def _write_shortcut(self, modifier_flags, key_code):
        self.path.write_text(
            json.dumps(
                {
                    "voice": {
                        "voiceLongPressShortcut": {
                            "modifierFlags": modifier_flags,
                            "keyCode": key_code,
                        }
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def test_reads_the_current_doubao_right_alt_hold_shortcut(self):
        self._write_shortcut(2049, 0)

        result = voice_hotkey_sync_windows.read_provider_hotkey(
            "doubao_ime",
            platform="win32",
            appdata=self.appdata,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.code, "read")
        self.assertEqual(result.hotkey, "ralt")

    def test_reads_doubao_handsfree_shortcut_without_reusing_hold(self):
        self.path.write_text(
            json.dumps(
                {
                    "voice": {
                        "voiceLongPressShortcut": {
                            "modifierFlags": 2049,
                            "keyCode": 0,
                        },
                        "voiceShortcut": {
                            "modifierFlags": 0x1004,
                            "keyCode": 0x78,
                        },
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        hold = voice_hotkey_sync_windows.read_provider_hotkey(
            "doubao_ime", platform="win32", appdata=self.appdata
        )
        toggle = voice_hotkey_sync_windows.read_provider_hotkey(
            "doubao_ime", platform="win32", appdata=self.appdata, trigger="toggle"
        )

        self.assertEqual(hold.hotkey, "ralt")
        self.assertEqual(toggle.hotkey, "lshift+f9")
        self.assertIn("免按模式", toggle.message)

    def test_factory_modes_have_shortcuts_with_zero_custom_codes(self):
        empty = {"keyCode": 0, "modifierFlags": 0}
        voice = {
            "enableVoiceShortcut": True,
            "voiceShortcutMode": "right_alt_space", "voiceShortcut": empty,
            "voiceLongPressShortcutMode": "right_alt", "voiceLongPressShortcut": empty,
        }
        for enabled, mode, hold, toggle in (
            (True, "right_alt", "ralt", "ralt+space"),
            (True, "custom", "", "ralt+space"),
            (False, "right_alt", "", ""),
        ):
            with self.subTest(enabled=enabled, mode=mode):
                voice.update(enableVoiceShortcut=enabled, voiceLongPressShortcutMode=mode)
                self.path.write_text(json.dumps({"voice": voice}), encoding="utf-8")
                for trigger, expected in (("hold", hold), ("toggle", toggle)):
                    result = voice_hotkey_sync_windows.read_provider_hotkey(
                        "doubao_ime", platform="win32", appdata=self.appdata, trigger=trigger
                    )
                    self.assertEqual((result.ok, result.hotkey), (bool(expected), expected))

    def test_reads_every_sided_doubao_modifier(self):
        cases = (
            (0x0102, "lctrl"),
            (0x0202, "rctrl"),
            (0x0401, "lalt"),
            (0x0801, "ralt"),
            (0x1004, "lshift"),
            (0x2004, "rshift"),
            (0x4008, "lwin"),
            (0x8008, "rwin"),
        )

        for modifier_flags, expected in cases:
            with self.subTest(expected=expected):
                self._write_shortcut(modifier_flags, 0)
                result = voice_hotkey_sync_windows.read_provider_hotkey(
                    "doubao_ime",
                    platform="win32",
                    appdata=self.appdata,
                )

                self.assertTrue(result.ok)
                self.assertEqual(result.hotkey, expected)

    def test_reads_a_doubao_modifier_and_function_key_shortcut(self):
        self._write_shortcut(0x1106, 0x78)

        result = voice_hotkey_sync_windows.read_provider_hotkey(
            "doubao_ime",
            platform="win32",
            appdata=self.appdata,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.hotkey, "lctrl+lshift+f9")

    def test_unknown_doubao_modifier_flags_fall_back_to_manual_entry(self):
        self._write_shortcut(0x10000, 0)

        result = voice_hotkey_sync_windows.read_provider_hotkey(
            "doubao_ime",
            platform="win32",
            appdata=self.appdata,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "read_failed")
        self.assertIn("暂不识别豆包修饰键标记", result.message)

    def test_inconsistent_doubao_modifier_flags_fall_back_to_manual_entry(self):
        self._write_shortcut(0x0101, 0)

        result = voice_hotkey_sync_windows.read_provider_hotkey(
            "doubao_ime",
            platform="win32",
            appdata=self.appdata,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "read_failed")
        self.assertIn("修饰键标记不一致", result.message)

    def test_doubao_shortcut_comparison_uses_actual_keys_and_preserves_side(self):
        match = voice_hotkey_sync_windows.doubao_shortcuts_match
        self.assertTrue(match("lctrl+vk_a5", "lctrl+ralt"))
        self.assertTrue(match("ralt+vk_49", "ralt+i"))
        self.assertTrue(match("lctrl+rctrl+i", "ctrl+lctrl+i"))
        self.assertTrue(match("lctrl+ralt", "lctrl+vk_12"))
        self.assertFalse(match("lctrl+vk_a4", "lctrl+ralt"))
        self.assertFalse(match("ralt+lctrl", "lctrl+ralt"))  # Modifier-only trigger order.
        self.assertFalse(match("ctrl+vk_a2", "ctrl+lctrl"))  # Duplicate physical key.

    def test_old_shortcut_is_preserved_even_when_the_bundled_keyboard_cannot_send_it(self):
        from ovb_rc003 import config

        settings = config.default_config()
        settings["voice_program"] = {"provider": "doubao_ime"}
        shortcut = "ralt+volume_down"
        config.set_voice_hotkey_for_provider(settings, "doubao_ime", shortcut)
        config._normalize_voice_hotkey(settings)
        self.assertEqual(config.voice_hotkey_for_provider(settings, "doubao_ime"), shortcut)
        result = voice_hotkey_sync_windows.sync_provider_hotkey("doubao_ime", shortcut, platform="win32")
        self.assertEqual(result.code, "unsupported_key")

    def test_manual_doubao_shortcut_is_saved_only_in_remote_mic(self):
        result = voice_hotkey_sync_windows.sync_provider_hotkey(
            "doubao_ime",
            "lctrl+lshift+f9",
            platform="win32",
            appdata=self.appdata,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.code, "local_only")
        self.assertEqual(result.hotkey, "lctrl+lshift+f9")
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
