from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ovb_rc003 import device_mic_test, windows_diagnostics
from ovb_rc003.chromecast_voice_receiver import VoiceReceiver


class DeviceMicrophoneCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_google_hold_with_no_host_and_no_audio_endpoint(self):
        for codec, capabilities, audio in (
            (2, bytes.fromhex("0b0100020300a00000"), bytes(160)),
            (1, bytes.fromhex("0b0100010300860000"), bytes(134)),
        ):
            with self.subTest(codec=codec), TemporaryDirectory() as directory:
                root = Path(directory)
                device = SimpleNamespace(voice_codec=codec, voice_attributes={1: "control", 2: "audio"},
                                         write_voice=AsyncMock())
                host = Mock()
                with patch("ovb_rc003.chromecast_voice_receiver.config.config_root", return_value=root), patch(
                    "ovb_rc003.chromecast_voice_receiver.config.load_config",
                    return_value={"remote_recording_mode": "toggle"},
                ):
                    receiver = VoiceReceiver(device, host, selected_key="selected-remote")
                    receiver.available = True
                    receiver.capabilities = capabilities
                    request = device_mic_test.begin(root, "selected-remote")
                    receiver.notification(1, bytes((4, 3, codec, 1)), time.monotonic())
                    receiver.notification(2, audio, time.monotonic())
                    self.assertEqual(receiver.gate.mode, "hold")
                    self.assertTrue(receiver._test_received)
                    self.assertIsNone(device_mic_test.poll(root, request))
                    receiver.notification(1, bytes((0, 2)), time.monotonic())
                    await receiver.tick()
                    await receiver.tick()
                    receiver.effects(receiver.gate.tick(time.monotonic() + 1.0))
                    self.assertTrue(device_mic_test.poll(root, request))
                    device.write_voice.assert_not_awaited()
                    voice = [call.args[0] for call in host.call_args_list]
                    self.assertFalse(set(voice) & {"host_start", "host_stop", "audio", "control"})

    async def test_google_late_press_stays_in_the_test_until_ui_times_out(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            device = SimpleNamespace(voice_codec=2, voice_attributes={1: "control", 2: "audio"},
                                     write_voice=AsyncMock())
            host = Mock()
            with patch("ovb_rc003.chromecast_voice_receiver.config.config_root", return_value=root), patch(
                "ovb_rc003.device_mic_test.time.monotonic", return_value=100.0,
            ) as clock:
                receiver = VoiceReceiver(device, host, selected_key="selected")
                receiver.available = True
                receiver.capabilities = bytes.fromhex("0b0100020300a00000")
                request = device_mic_test.begin(root, "selected")
                clock.return_value = 116.0
                self.assertFalse(request.result_due())
                receiver.notification(1, b"\x04\x03\x02\x01", clock())
                receiver.notification(2, bytes(160), clock())
                self.assertFalse(receiver._test_received)
                await receiver.tick()
                receiver.notification(1, b"\x00\x02", clock())
                clock.return_value = 117.0
                receiver.effects(receiver.gate.tick(clock()))
                self.assertTrue(request.result_due())
                self.assertIs(device_mic_test.poll(root, request), False)
                self.assertFalse({call.args[0] for call in host.call_args_list}
                                 & {"host_start", "host_stop", "audio", "control"})
                device_mic_test.cancel(root, request)
                self.assertIsNone(receiver._test_request)
                with patch("ovb_rc003.chromecast_voice_receiver.config.load_config", return_value={}):
                    receiver.notification(1, b"\x04\x03\x02\x01", clock())
                self.assertIn("host_start", {call.args[0] for call in host.call_args_list})

    async def test_google_second_press_during_cancelled_test_cleanup_stays_separate(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            device = SimpleNamespace(voice_codec=2, voice_attributes={1: "control", 2: "audio"},
                                     write_voice=AsyncMock())
            host = Mock()
            with patch("ovb_rc003.chromecast_voice_receiver.config.config_root", return_value=root), patch(
                "ovb_rc003.device_mic_test.time.monotonic", return_value=100.0,
            ) as clock:
                receiver = VoiceReceiver(device, host, selected_key="selected")
                receiver.available = True
                receiver.capabilities = bytes.fromhex("0b0100020300a00000")
                request = device_mic_test.begin(root, "selected")
                receiver.notification(1, b"\x04\x03\x02\x01", clock())
                receiver.notification(1, b"\x00\x02", clock())
                device_mic_test.cancel(root, request)
                clock.return_value = 100.01
                receiver.notification(1, b"\x04\x03\x02\x02", clock())
                await receiver.tick()
                clock.return_value = 101.0
                receiver.effects(receiver.gate.tick(clock()))
                self.assertNotIn("host_start", {call.args[0] for call in host.call_args_list})
                # The stop acknowledgement belongs to the second stream.
                receiver.notification(1, b"\x00\x02", clock())
                clock.return_value = 102.0
                receiver.effects(receiver.gate.tick(clock()))
                self.assertEqual(receiver.gate.state, "idle")
                self.assertIsNone(device_mic_test.poll(root, request))
                self.assertNotIn("host_start", {call.args[0] for call in host.call_args_list})

    def test_xiaomi_receives_audio_without_opening_the_normal_voice_host(self):
        from ovb_rc003.app import RC003App
        from ovb_rc003.atvv_session import AudioStarted, AudioStopped, MicButtonPressed

        with TemporaryDirectory() as directory:
            bridge = RC003App.__new__(RC003App)
            bridge._voice_shortcut = SimpleNamespace(lock=threading.RLock())
            bridge._config_root = Path(directory)
            bridge._selected_remote_key = "xiaomi"
            bridge._device_mic_connected_at = time.monotonic()
            bridge._runtime_voice_active = False
            bridge._voice_mic_gesture_active = False
            bridge._ble_session = Mock()
            bridge._ble_session.session.mic_open = False
            bridge._accepts_ble_callback = Mock(return_value=True)
            bridge._device_mic_capture = None
            bridge._finish_device_mic_capture(publish=False)

            request = device_mic_test.begin(bridge._config_root, "xiaomi")
            bridge._on_control_event(MicButtonPressed())
            bridge._ble_session.send_mic_open_threadsafe.assert_called_once()
            bridge._on_control_event(AudioStarted(session_id=1, reason=3, codec=2))
            bridge._on_pcm_frame([0, 0, 0])
            self.assertTrue(bridge._device_mic_event("release"))
            bridge._ble_session.send_mic_close_threadsafe.assert_called_once()
            bridge._on_control_event(AudioStopped(reason=2))
            self.assertTrue(device_mic_test.poll(bridge._config_root, request))
            self.assertIsNone(bridge._device_mic_capture)
            self.assertTrue(bridge._device_mic_event("release"))

            with patch("ovb_rc003.device_mic_test.time.monotonic", return_value=time.monotonic()) as clock:
                request = device_mic_test.begin(bridge._config_root, "xiaomi")
                clock.return_value += device_mic_test.WAIT_SECONDS + 1
                bridge._ble_session.reset_mock()
                bridge._on_control_event(MicButtonPressed())
                bridge._on_control_event(AudioStarted(session_id=2, reason=3, codec=2))
                bridge._ble_session.send_mic_open_threadsafe.assert_not_called()
                bridge._ble_session.send_mic_close_threadsafe.assert_called_once()
                bridge._on_pcm_frame([0, 0, 0])
                bridge._on_control_event(AudioStopped(reason=2))
                self.assertIs(device_mic_test.poll(bridge._config_root, request), False)

    def test_requests_only_accept_the_selected_remote_and_current_connection(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            request = device_mic_test.begin(root, "selected")
            self.assertEqual(device_mic_test.pending(root, "selected", request.started), request)
            self.assertIsNone(device_mic_test.pending(root, "different", 0.0))
            self.assertIsNone(device_mic_test.pending(root, "selected", request.started + 0.01))
            device_mic_test.finish(root, request, False)
            device_mic_test.finish(root, request, True)
            self.assertIs(device_mic_test.poll(root, request), False)
            device_mic_test.cancel(root, request)
            self.assertIsNone(device_mic_test.poll(root, request))
            request = device_mic_test.begin(root, "selected")
            with patch("ovb_rc003.device_mic_test.time.monotonic",
                       return_value=request.started + device_mic_test.WAIT_SECONDS + 4):
                self.assertIsNone(device_mic_test.pending(root, "selected", 0.0))

    def test_missing_audio_devices_are_not_proof_the_driver_is_uninstalled(self):
        diagnostic = windows_diagnostics
        endpoints = diagnostic.check_vb_cable_endpoints(list_playback=list, list_recording=list)
        for driver_code, expected in (
            ("unknown", "missing_endpoints"),
            ("installed", "installed_endpoints_missing"),
            ("not_installed", "not_installed"),
        ):
            with self.subTest(driver_code=driver_code), patch.object(
                diagnostic, "check_vb_cable_endpoints", return_value=endpoints,
            ), patch.object(diagnostic, "check_vb_cable_driver", return_value=SimpleNamespace(result_code=driver_code)):
                self.assertEqual(diagnostic._check_virtual_cable_for_device_page().result_code, expected)
