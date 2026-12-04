"""Exercise the optional RC003 switch without changing a real device binding."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from ovb_rc003 import xiaomi_button_driver as driver
from ovb_rc003.xiaomi_input_recovery_windows import KeyboardBinding

KEY = "a" * 64
STOCK = KeyboardBinding("selected-instance", False, True, True)
ENHANCED = KeyboardBinding("selected-instance", True, True, False)


class DriverChangeTests(unittest.TestCase):
    def run_change(self, enable, states, *, code=0, record=None, selected=KEY, chromecast=False):
        def run(argv, **kwargs):
            self.assertEqual(argv[1:3], ["--install" if enable else "--uninstall", STOCK.instance])
            if record is not None:
                Path(argv[-1]).write_text(json.dumps(record), encoding="utf-8")
            return subprocess.CompletedProcess(argv, code)
        with patch.object(driver, "copy_originals"), patch.object(
            driver, "current_binding", side_effect=states
        ), patch.object(driver.remote_selection, "saved_active_key", return_value=selected), patch.object(
            driver.subprocess, "run", side_effect=run
        ) as launch, patch.object(driver.time, "sleep"):
            self.launch = launch
            return driver.change(KEY, enable, chromecast=chromecast)

    def test_google_results_use_the_backup_driver_name(self):
        result = self.run_change(True, [STOCK, ENHANCED], chromecast=True,
                                record={"action": "install", "exitCode": 0, "outcome": "success"})
        self.assertEqual(result.message, "已开启备用按键驱动。")
        result = self.run_change(True, [STOCK], chromecast=True, code=3010,
                                record={"action": "install", "exitCode": 3010,
                                        "rebootRequired": True, "installationState": "restart_before_install"})
        self.assertIn("备用按键驱动", result.message)

    def test_enable_and_restore_confirm_live_binding(self):
        for enable, before, after, action in [(True, STOCK, ENHANCED, "install"),
                                                (False, ENHANCED, STOCK, "uninstall")]:
            with self.subTest(enable=enable):
                result = self.run_change(enable, [before, None, after], record={
                    "action": action, "exitCode": 0, "outcome": "success"})
                self.assertEqual(result.code, "changed")
                self.launch.assert_called_once()

    def test_do_not_reinstall_or_modify_another_or_offline_device(self):
        self.run_change(True, [ENHANCED])
        self.launch.assert_not_called()
        for binding, key in [(STOCK, "other"), (None, KEY),
                             (KeyboardBinding("offline", True, False, False), KEY),
                             (KeyboardBinding("third-party", False, True, False), KEY)]:
            with self.subTest(binding=binding), self.assertRaises(ValueError):
                self.run_change(True, [binding], selected=key)
            self.launch.assert_not_called()

    def test_result_codes_and_unchanged_or_unknown_binding(self):
        self.assertEqual(self.run_change(True, [STOCK], code=1223).code, "cancelled")
        reboot = self.run_change(True, [STOCK], code=3010, record={
            "action":"install","exitCode":3010,"rebootRequired":True,"installationState":"restart_before_install"})
        self.assertEqual(reboot.code, "restart_before_install")
        for code, record in [(87, None), (0, {}), (0, {"action":"uninstall","exitCode":0})]:
            with self.subTest(record=record), self.assertRaises(ValueError):
                self.run_change(True, [STOCK] * 17, code=code, record=record)
        unconfirmed = self.run_change(True, [STOCK] * 17, record={
            "action": "install", "exitCode": 0, "outcome": "success"})
        self.assertEqual(unconfirmed.code, "unconfirmed")

    def test_failure_stages_and_native_return_code_are_kept(self):
        for stage, code, record in (
            ("installer_result_read", 87, None),
            ("installer_result_mismatch", 0, {"exitCode": 0, "action": "uninstall"}),
            ("installer_failed", 87, {"exitCode": 87, "action": "install", "outcome": "failed"}),
        ):
            with self.subTest(stage=stage), self.assertRaises(driver.DriverChangeError) as failure:
                self.run_change(True, [STOCK], code=code, record=record)
            self.assertEqual((failure.exception.stage, failure.exception.installer_exit_code), (stage, code))

    def test_wrong_vendor_file_is_never_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / driver.INSTALLER).write_bytes(b"changed")
            with patch.object(driver, "bundle_directory", return_value=path), patch.object(
                driver.subprocess, "run"
            ) as launch, self.assertRaisesRegex(ValueError, "校验失败"):
                driver.change(KEY, True)
            launch.assert_not_called()


class BackupPackageTests(unittest.TestCase):
    def setUp(self):
        self.binding = self.stub(driver, "current_binding", return_value=ENHANCED)
        self.packages = self.stub(driver, "installed_backup_packages")
        self.users = self.stub(driver.devices, "keyboard_driver_instances", return_value={ENHANCED.instance})
        self.restore = self.stub(driver, "change", return_value=driver.DriverChange("changed"))
        self.elevated = self.stub(driver.hid_elevation_windows, "_run_elevated_and_wait", return_value=0)
        self.stub(driver.remote_selection, "saved_active_key", return_value=KEY)
        self.windows = Path("Windows")
        self.stub(driver, "_windows_directory", return_value=self.windows)

    def stub(self, owner, name, **kwargs):
        mocked = patch.object(owner, name, **kwargs)
        self.addCleanup(mocked.stop)
        return mocked.start()

    def test_restores_selected_google_before_removing_only_its_package(self):
        self.packages.side_effect = [("oem40.inf",), ("oem40.inf",), ()]

        def delete(*args):
            self.restore.assert_called_once_with(KEY, False, chromecast=True)
            self.assertEqual(args, (self.windows / "System32" / "pnputil.exe", "/delete-driver oem40.inf", 45))
            return 0

        self.elevated.side_effect = delete
        self.assertEqual(driver.uninstall_chromecast_backup(KEY).code, "changed")
        self.elevated.assert_called_once()

    def test_removes_a_leftover_package_even_without_a_live_google_binding(self):
        self.binding.return_value = None
        self.packages.side_effect = [("oem40.inf",), ("oem40.inf",), ()]
        self.users.return_value = set()
        self.assertEqual(driver.uninstall_chromecast_backup(KEY).code, "changed")
        self.restore.assert_not_called()
        self.elevated.assert_called_once()

    def test_another_devices_binding_prevents_any_changes(self):
        self.packages.return_value = ("oem40.inf",)
        self.users.return_value = {ENHANCED.instance, "other-device"}
        with self.assertRaisesRegex(driver.DriverChangeError, "其他设备仍在使用"):
            driver.uninstall_chromecast_backup(KEY)
        self.restore.assert_not_called()
        self.elevated.assert_not_called()

    def test_unconfirmed_restore_or_changed_package_stops_removal(self):
        self.packages.return_value = ("oem40.inf",)
        self.restore.return_value = driver.DriverChange("unconfirmed")
        self.assertEqual(driver.uninstall_chromecast_backup(KEY).code, "unconfirmed")
        self.elevated.assert_not_called()
        self.restore.return_value = driver.DriverChange("changed")
        self.packages.side_effect = [("oem40.inf",), ("oem45.inf",)]
        with self.assertRaisesRegex(driver.DriverChangeError, "驱动包状态已改变"):
            driver.uninstall_chromecast_backup(KEY)
        self.elevated.assert_not_called()

    def test_package_still_present_never_reports_success(self):
        self.packages.return_value = ("oem40.inf",)
        with self.assertRaisesRegex(driver.DriverChangeError, "Windows 未能移除"):
            driver.uninstall_chromecast_backup(KEY)

    def test_cancellation_or_restart_is_visible_and_retriable(self):
        self.packages.return_value = ("oem40.inf",)
        self.elevated.side_effect = driver.hid_elevation_windows.HidElevationError("uac_cancelled")
        self.restore.return_value = driver.DriverChange("cancelled")
        cancelled = driver.uninstall_chromecast_backup(KEY)
        self.assertEqual(cancelled.code, "cancelled")
        self.assertFalse(cancelled.binding_changed)
        self.elevated.assert_not_called()
        self.restore.return_value = driver.DriverChange("changed")
        cancelled = driver.uninstall_chromecast_backup(KEY)
        self.assertEqual(cancelled.code, "cancelled")
        self.assertTrue(cancelled.binding_changed)
        self.assertIn("谷歌已切回 Windows 原驱动", cancelled.message)
        self.assertIn("驱动包仍保留", cancelled.message)
        self.elevated.side_effect = None
        self.elevated.return_value = 3010
        self.assertEqual(driver.uninstall_chromecast_backup(KEY).code, "restart_required")


class BackupPackageInventoryTests(unittest.TestCase):
    def test_only_published_inf_with_the_bundled_hash_is_identified(self):
        original = b"known wireless mic driver"
        with tempfile.TemporaryDirectory() as tmp:
            documents = Path(tmp) / "INF"
            documents.mkdir()
            (documents / "oem42.inf").write_bytes(original)
            (documents / "oem43.inf").write_bytes(b"x" * len(original))
            (documents / "oem44.inf").write_bytes(b"wrong size")
            (documents / "hidbthle.inf").write_bytes(original)
            with (patch.object(driver.sys, "platform", "win32"),
                  patch.object(driver, "_windows_directory", return_value=Path(tmp)),
                  patch.object(driver, "DRIVER_INF_SIZE", len(original)),
                  patch.dict(driver.FILES, {driver.DRIVER_INF: hashlib.sha256(original).hexdigest()})):
                self.assertEqual(driver.installed_backup_packages(), ("oem42.inf",))


class ButtonDriverControllerTests(unittest.TestCase):
    def setUp(self):
        from tests.test_qt_settings_app import SettingsControllerTests, _HAS_PYSIDE6
        if not _HAS_PYSIDE6:
            self.skipTest("Qt unavailable")
        fixture = SettingsControllerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        self.controller, _ = fixture._make_controller(selected_remote=True)
        self.state = STOCK
        self.mocked("ovb_rc003.xiaomi_button_driver.current_binding",
                    side_effect=lambda key, **_: self.state if key == KEY else None)
        self.mocked("ovb_rc003.xiaomi_button_driver.installed_backup_packages", return_value=())
        self.change = self.mocked("ovb_rc003.xiaomi_button_driver.change", side_effect=self._change)
        self.resume = self.mocked_controller("startBridge")
        self.remote_refresh = self.mocked_controller("refreshRemoteDevices")
        self.running = self.mocked_controller("_refresh_bridge_status", return_value=False)
        self.controller.refreshXiaomiButtonDriver()

    def mocked(self, path, **kwargs):
        p = patch(path, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def mocked_controller(self, name, **kwargs):
        p = patch.object(self.controller, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def _change(self, key, enabled):
        self.assertTrue(self.controller.remoteSelectionBusy)
        self.controller.setXiaomiEnhancedKeys(enabled)  # ignore repeated click
        self.state = ENHANCED if enabled else STOCK
        return driver.DriverChange("changed")

    def test_both_directions_follow_os_and_keep_stopped_service_stopped(self):
        for enabled in (True, False):
            self.controller.setXiaomiEnhancedKeys(enabled)
            self.assertEqual(self.controller.xiaomiEnhancedKeys, enabled)
            self.assertFalse(self.controller.remoteSelectionBusy)
        self.assertEqual(self.change.call_count, 2)
        self.resume.assert_not_called()

    def test_running_service_resumes_even_after_cancel(self):
        self.running.return_value = True
        self.change.side_effect = lambda *_: driver.DriverChange("cancelled")
        self.mocked("ovb_rc003.bridge_control_windows.request_bridge_exit", return_value=Mock(stopped=True))
        self.controller.setXiaomiEnhancedKeys(True)
        self.assertFalse(self.controller.xiaomiEnhancedKeys)
        self.resume.assert_called_once()

    def test_unknown_binding_does_not_restart_a_stopped_service(self):
        self.running.return_value = True

        def unresolved(*_):
            self.state = None
            return driver.DriverChange("unconfirmed")

        self.change.side_effect = unresolved
        self.mocked("ovb_rc003.bridge_control_windows.request_bridge_exit", return_value=Mock(stopped=True))
        self.controller.setXiaomiEnhancedKeys(True)
        self.assertFalse(self.controller.xiaomiEnhancedKeys)
        self.resume.assert_not_called()

    def test_reconnect_is_blocked_only_while_switching_driver(self):
        self.running.return_value = True
        self.controller._bridge_connected = False
        self.controller._bridge_reconnect_available = True
        request = self.mocked("ovb_rc003.bridge_launcher.reconnect_in_process_bridge_now", return_value=True)

        def stop(**_):
            self.controller.reconnectBridgeNow()
            request.assert_not_called()
            return Mock(stopped=True)

        self.mocked("ovb_rc003.bridge_control_windows.request_bridge_exit", side_effect=stop)
        self.controller.setXiaomiEnhancedKeys(True)
        self.controller.reconnectBridgeNow()
        request.assert_called_once()

    def test_installer_failure_has_a_safe_stage_and_code_in_the_log(self):
        self.change.side_effect = driver.DriverChangeError(
            "installer_failed", "private vendor result text", installer_exit_code=87)
        logger = Mock()
        self.mocked("ovb_rc003.logging_setup.get_logger", return_value=logger)
        self.controller.setXiaomiEnhancedKeys(True)
        records = [call.kwargs["extra"]["diagnostic_event"] for call in logger.log.call_args_list
                   if call.kwargs.get("extra", {}).get("diagnostic_event", {}).get("event") == "xiaomi_button_driver"]
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["stage"], records[0]["installer_exit_code"]), ("installer_failed", 87))
        self.assertNotIn("private vendor result text", str(records[0]))

    def test_recording_or_unknown_service_state_is_never_interrupted(self):
        stop = self.mocked("ovb_rc003.bridge_control_windows.request_bridge_exit")
        for running, state in [(True, "receiving_audio"), (None, "idle")]:
            with self.subTest(running=running, voice=state):
                self.running.return_value = running
                self.controller._voice_runtime_state = state
                self.controller.setXiaomiEnhancedKeys(True)
                stop.assert_not_called()
                self.change.assert_not_called()
                self.resume.assert_not_called()

    def test_busy_and_failed_stop_never_change_either_device_driver(self):
        self.controller._remote_selection_busy = True
        self.controller.setXiaomiEnhancedKeys(True)
        self.controller._remote_selection_busy = False
        self.running.return_value = True
        self.mocked("ovb_rc003.bridge_control_windows.request_bridge_exit", return_value=Mock(stopped=False))
        self.controller.setXiaomiEnhancedKeys(True)
        self.controller._config["remote_selection"]["devices"][0]["profile"] = "chromecast-remote"
        self.controller.setXiaomiEnhancedKeys(True)
        self.change.assert_not_called()
        self.resume.assert_not_called()

    def test_google_can_enable_without_input_failure_or_development_flag_and_restore(self):
        from ovb_rc003 import qt_settings_app
        self.controller._config["remote_selection"]["devices"][0]["profile"] = "chromecast-remote"
        lookup = self.mocked("ovb_rc003.xiaomi_button_driver.current_binding",
                             side_effect=lambda key, **_: self.state if key == KEY else None)

        def change(_, enabled, *, chromecast):
            self.assertTrue(chromecast)
            self.state = ENHANCED if enabled else STOCK
            return driver.DriverChange("changed")

        def uninstall(_):
            self.state = STOCK
            return driver.DriverChange("changed", "已卸载备用按键驱动。")

        self.change.side_effect = change
        uninstall_call = self.mocked("ovb_rc003.xiaomi_button_driver.uninstall_chromecast_backup", side_effect=uninstall)
        feedback = self.mocked_controller("_set_page_feedback", wraps=self.controller._set_page_feedback)
        for frozen in (False, True):
            for state in ("chromecast_ready", "chromecast_input_payload_unavailable"):
                with self.subTest(frozen=frozen, input=state), \
                        patch.object(qt_settings_app.sys, "frozen", frozen, create=True), \
                        patch("ovb_rc003.dev_session.is_active", return_value=False):
                    self.controller._raw_input_state = state
                    self.controller.refreshXiaomiButtonDriver()
                    self.assertTrue(self.controller.chromecastEnhancedKeysOption)
                    self.controller.setXiaomiEnhancedKeys(True)
                    self.assertTrue(self.controller.xiaomiEnhancedKeys)
                    self.controller.setXiaomiEnhancedKeys(False)
                    self.assertFalse(self.controller.xiaomiEnhancedKeys)
        self.assertEqual(self.change.call_count, 4)
        self.assertEqual(uninstall_call.call_count, 4)
        self.assertEqual(self.remote_refresh.call_count, 4)
        self.assertTrue(all(call.args[0] == self.controller._SUPPORT_PAGE_INDEX for call in feedback.call_args_list))
        lookup.assert_called_with(KEY, chromecast=True)

    def test_google_refreshes_paired_devices_after_binding_change_or_package_removal(self):
        self.controller._config["remote_selection"]["devices"][0]["profile"] = "chromecast-remote"
        self.mocked("ovb_rc003.xiaomi_button_driver.installed_backup_packages", return_value=("oem40.inf",))
        uninstall = self.mocked("ovb_rc003.xiaomi_button_driver.uninstall_chromecast_backup")
        for outcome in ("cancelled", "unconfirmed", "restart_required"):
            uninstall.return_value = driver.DriverChange(outcome)
            self.controller.setXiaomiEnhancedKeys(False)
            self.remote_refresh.assert_not_called()
        uninstall.return_value = driver.DriverChange("changed")
        self.controller.setXiaomiEnhancedKeys(False)
        self.remote_refresh.assert_called_once_with()
        self.remote_refresh.reset_mock()
        uninstall.return_value = driver.DriverChange("cancelled", binding_changed=True)
        self.controller.setXiaomiEnhancedKeys(False)
        self.remote_refresh.assert_called_once_with()
        self.remote_refresh.reset_mock()
        uninstall.side_effect = driver.DriverChangeError("package_delete", "删除失败", binding_changed=True)
        self.controller.setXiaomiEnhancedKeys(False)
        self.remote_refresh.assert_called_once_with()
        self.resume.assert_not_called()

    def test_google_option_stays_visible_but_queries_do_not_install(self):
        self.controller._config["remote_selection"]["devices"][0]["profile"] = "chromecast-remote"
        for state in (STOCK, ENHANCED, None, KeyboardBinding("offline", True, False, False)):
            with self.subTest(binding=state):
                self.state = state
                self.controller.refreshXiaomiButtonDriver()
                self.assertTrue(self.controller.chromecastEnhancedKeysOption)
                self.assertEqual(self.controller.xiaomiEnhancedKeys, bool(state and state.enhanced))
                self.assertEqual(self.controller.xiaomiButtonDriverAvailable, bool(state and state.present))
        self.change.assert_not_called()

    def test_switching_device_does_not_borrow_the_previous_driver_binding(self):
        self.state = ENHANCED
        self.controller.refreshXiaomiButtonDriver()
        self.assertTrue(self.controller.xiaomiEnhancedKeys)
        selection = self.controller._config["remote_selection"]
        other = "b" * 64
        selection["devices"].append({"key": other, "profile": "chromecast-remote"})
        selection["active"] = other
        self.assertTrue(self.controller.chromecastEnhancedKeysOption)
        self.assertFalse(self.controller.xiaomiEnhancedKeys)
        self.assertFalse(self.controller.xiaomiButtonDriverAvailable)
        self.controller.setXiaomiEnhancedKeys(True)
        self.change.assert_not_called()

    def test_xiaomi_feedback_remains_on_the_buttons_page(self):
        feedback = self.mocked_controller("_set_page_feedback", wraps=self.controller._set_page_feedback)
        self.controller.setXiaomiEnhancedKeys(True)
        self.assertTrue(all(call.args[0] == self.controller._BUTTONS_PAGE_INDEX for call in feedback.call_args_list))
