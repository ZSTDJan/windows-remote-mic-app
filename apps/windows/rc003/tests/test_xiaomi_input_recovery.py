"""Selected-device recovery gates. These tests never change a real device."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ovb_rc003 import xiaomi_input_recovery_windows as recovery
from ovb_rc003.app import RC003App


class RecoveryConditions(unittest.TestCase):
    def test_stable_empty_and_one_attempt_until_working_hid(self):
        state = recovery.MissingServices()
        self.assertFalse(state.due("empty", 0))
        self.assertFalse(state.due("unknown", 4))
        self.assertFalse(state.due("empty", 5))
        self.assertTrue(state.due("empty", 10))
        state.attempted = True
        self.assertFalse(state.due("unknown", 15))
        self.assertFalse(state.due("empty", 16))
        self.assertFalse(state.due("empty", 100))
        self.assertFalse(state.due("ready", 120))
        self.assertFalse(state.due("empty", 121))
        self.assertTrue(state.due("empty", 126))

    def test_worker_skips_changed_selection_and_healthy_device(self):
        with patch.object(recovery, "selected_target", return_value=object()), \
             patch.object(recovery.remote_selection, "saved_active_key", return_value="other"), \
             patch.object(recovery, "service_state", return_value="ready") as status, \
             patch.object(recovery, "_reachable") as link:
            self.assertEqual(recovery.run_worker("selected"), 2)
            status.assert_not_called()
            with patch.object(recovery.remote_selection, "saved_active_key", return_value="selected"):
                self.assertEqual(recovery.run_worker("selected"), 2)
            link.assert_not_called()


    def test_worker_reenables_same_node_if_interrupted_after_disable(self):
        target = recovery.Target("TEST-SELECTED-DEVICE", 17)
        cm = Mock()
        cm.CM_Disable_DevNode.return_value = cm.CM_Enable_DevNode.return_value = 0
        with patch.object(recovery, "selected_target", return_value=target), \
             patch.object(recovery.remote_selection, "saved_active_key", return_value="selected"), \
             patch.object(recovery, "service_state", return_value="empty"), \
             patch.object(recovery, "reachable", return_value=True), \
             patch.object(recovery, "_locate", side_effect=[41, 42]) as locate, \
             patch.object(recovery.ctypes, "windll", SimpleNamespace(cfgmgr32=cm), create=True), \
             patch.object(recovery.time, "sleep", side_effect=OSError("interrupted")):
            self.assertEqual(recovery.run_worker("selected"), 6)
        self.assertEqual([call.args for call in locate.call_args_list], [(target,), (target,)])
        cm.CM_Disable_DevNode.assert_called_once_with(41, 4)
        cm.CM_Enable_DevNode.assert_called_once_with(42, 0)


class VoiceGuard(unittest.IsolatedAsyncioTestCase):
    async def test_system_keys_never_request_enhanced_driver_recovery(self):
        app = SimpleNamespace(_supervisor=SimpleNamespace(stopping=False),
                              _runtime_raw_input_state="no_device")
        with patch("ovb_rc003.app.os.name", "nt"), patch.object(recovery, "selected_target") as lookup:
            self.assertFalse(await RC003App._xiaomi_input_recovery_due(app))
            lookup.assert_not_called()

    async def test_busy_recording_defers_but_does_not_spend_attempt(self):
        app = SimpleNamespace(_ble_session=object(), _xiaomi_recovery_target=object(),
                              _runtime_raw_input_state="quarbor",
                              _supervisor=SimpleNamespace(stopping=False),
                              _xiaomi_missing_services=recovery.MissingServices(),
                              _voice_shortcut=SimpleNamespace(lock=threading.RLock()),
                              _runtime_voice_active=True, _voice_settings_idle_locked=Mock(return_value=True))
        app._xiaomi_missing_services.due("empty", 0)
        with patch.object(recovery, "service_state", return_value="empty"), \
             patch.object(recovery, "reachable", return_value=True) as link, \
             patch("ovb_rc003.app.os.name", "nt"):
            self.assertFalse(await RC003App._xiaomi_input_recovery_due(app))
            link.assert_not_awaited()

            self.assertFalse(app._xiaomi_missing_services.attempted)
            app._runtime_voice_active = False
            app._voice_settings_idle_locked.return_value = False
            self.assertFalse(await RC003App._xiaomi_input_recovery_due(app))
            app._voice_settings_idle_locked.return_value = True
            self.assertTrue(await RC003App._xiaomi_input_recovery_due(app))
            app._supervisor.stopping = True
            self.assertFalse(await RC003App._xiaomi_input_recovery_due(app))
            app._supervisor.stopping = False
            link.return_value = False
            self.assertFalse(await RC003App._xiaomi_input_recovery_due(app))
