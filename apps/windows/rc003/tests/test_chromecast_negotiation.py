"""Google initialization against a deterministic, initially legacy peer."""
import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ovb_rc003 import chromecast_voice_receiver as adapter
from ovb_rc003.atvv_session import ATVVSession
from ovb_rc003.chromecast_channel import Channel, SessionIdentity
from ovb_rc003.chromecast_observation import Observation
from ovb_rc003.chromecast_voice import GET_CAPABILITIES
from tests.test_chromecast_voice import CAPS, PHYSICAL, RELEASE


class NegotiationTests(unittest.IsolatedAsyncioTestCase):
    def test_main_process_applies_caps_to_each_new_decoder(self):
        from ovb_rc003.chromecast_voice_host import VoiceHost
        host = VoiceHost(mock.Mock())
        for attempt in (1, 2):
            host.attempt, host.state = attempt, "starting"
            host.decoder = ATVVSession(gain_db=0)
            host.pending_pcm.clear()
            host.pending_samples = 0
            for kind, data in (("control", CAPS), ("control", PHYSICAL),
                               ("audio", bytes(120))):
                host._handle(dict(event=kind, attempt=attempt, data=data.hex()))
            self.assertEqual(host.pending_samples, 0)
            host._handle(dict(event="audio", attempt=attempt, data=bytes(40).hex()))
            self.assertEqual(host.pending_samples, 320)

    def receiver(self, *, detect=False):
        self.sent, self.rows = [], []
        self.device = SimpleNamespace(open_voice=mock.AsyncMock(), close_voice=mock.AsyncMock(),
                                      write_voice=mock.AsyncMock(),
                                      voice_attributes={0x3f: "control", 0x3c: "audio"})
        self.observation = Observation(self.rows.append)
        patcher = mock.patch.object(adapter.config, "load_config", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.target = adapter.VoiceReceiver(self.device, lambda *event: self.sent.append(event),
                                           detect_only=detect, observation=self.observation)
        return self.target

    def notify(self, payload, attribute=0x3f, stamp=None):
        self.target.notification(attribute, payload, time.monotonic() if stamp is None else stamp)

    def validate_journal(self):
        self.observation.flush(final=True)
        tx = Channel(SessionIdentity.create("a" * 64), commands=False)
        tx.encode("ready")
        for row in self.rows:
            tx.encode("evidence", record=row)
        for kind, attempt, data, stamp in self.sent:
            tx.encode("voice", event=kind, attempt=attempt, data=data, time=stamp)

    async def test_buffered_doubao_press_binds_original_window_even_without_a_child_field(self):
        keyboard = adapter.doubao_voice_keyboard
        original = keyboard.focus.InputTarget(10, 20, 30, 0, 0, 0)
        changed = keyboard.focus.InputTarget(10, 20, 30, 11, 20, 31)
        for field_changed in (False, True):
            with self.subTest(field_changed=field_changed):
                target = self.receiver()
                target.keyboard_host = SimpleNamespace(keyboard=object())
                with (mock.patch.object(adapter.config, "load_config", return_value={"voice_program": {"provider": "doubao_ime"}}),
                      mock.patch.object(keyboard, "installed_service", return_value=True),
                      mock.patch.object(keyboard, "service_pid", return_value=7),
                      mock.patch.object(keyboard.Session, "active", return_value=set()),
                      mock.patch.object(keyboard.hotkeys, "read_provider_hotkey", return_value=SimpleNamespace(ok=True, hotkey="ralt")),
                      mock.patch.object(keyboard.focus, "current_target", return_value=original) as current):
                    def negotiate(_):
                        self.notify(CAPS)
                        self.notify(PHYSICAL)
                        current.assert_called_once_with(allow_unfocused=True)
                        if field_changed:
                            current.return_value = changed
                    self.device.write_voice.side_effect = negotiate
                    await target.open()
                    self.assertEqual(target.keyboard_target, original)
                    target.host(dict(attempt=1, result="voice_keyboard_start"))
                    if field_changed:
                        self.assertIsNone(target.keyboard)
                        self.assertTrue(any(e[0] == "voice_keyboard_error" for e in self.sent))
                    else:
                        self.assertEqual(target.keyboard.arguments[2:], ["10", "0", "20", "0"])

    async def test_classic_link_recovers_after_five_failures_without_button_or_late_recording(self):
        for mode in ("hold", "toggle"):
            with self.subTest(mode=mode):
                target = self.receiver()
                target.direct_notifications = True
                device = self.device
                device.classic_input_model = (0x18d1, 0x9450, 0x011b)
                device.changed = threading.Event()
                device._connection_status = mock.Mock(return_value=1)
                device.voice_retryable = True
                device.open_voice.side_effect = [TimeoutError()] * 5 + [None]
                for attempt in range(1, 6):
                    await target.open()
                    self.assertFalse(target.available)
                    with mock.patch.object(adapter.time, "monotonic", return_value=target._open_finished + 5):
                        self.assertEqual(target.retry_ready(), attempt < 5)
                with mock.patch.object(adapter.time, "monotonic", return_value=target._open_finished + 30):
                    for state in (0, -1, 1):
                        device._connection_status.return_value = state
                        self.assertEqual(target.retry_ready(), state == 1)
                    device.changed.set()
                    self.assertFalse(target.retry_ready())
                    device.changed.clear()
                    device.voice_retryable = False
                    self.assertFalse(target.retry_ready())
                    device.voice_retryable = True

                def negotiate(_):
                    self.notify(CAPS)
                    self.notify(PHYSICAL)
                    self.notify(bytes(160), 0x3c)
                    self.notify(RELEASE)
                device.write_voice.side_effect = negotiate
                with mock.patch.object(adapter.config, "load_config", return_value={"remote_recording_mode": mode}):
                    await target.open()
                    self.assertTrue(target.available)
                    self.assertFalse(any(e[0] in ("host_start", "audio") for e in self.sent))
                    self.notify(PHYSICAL)
                    self.assertEqual(sum(e[0] == "host_start" for e in self.sent), 1)
                    self.assertEqual(target.gate.mode, mode)
                self.assertEqual(device.open_voice.await_count, 6)
                self.validate_journal()

    async def test_initially_legacy_peer_negotiates_then_decodes_first_hold_and_closes(self):
        target = self.receiver()
        async def write(command):
            if command == GET_CAPABILITIES:
                # Before the reply, legacy/startup data cannot start a host.
                self.notify(b"\x04")
                self.notify(bytes(20), 0x3c)
                self.notify(CAPS)
                # Real ETW batches can deliver these before write returns.
                self.notify(PHYSICAL)
                self.notify(bytes(160), 0x3c)
            elif command == b"\x0d\x01":
                self.notify(RELEASE)
        self.device.write_voice.side_effect = write
        await target.open()
        self.assertTrue(target.available)
        sequence = [(e[0], e[2]) for e in self.sent if e[0] in ("host_start", "control", "audio")]
        self.assertEqual(sequence, [("host_start", "epoch/0"), ("control", CAPS.hex()),
                                    ("control", PHYSICAL.hex()), ("audio", bytes(160).hex())])
        decoder = ATVVSession(gain_db=0)
        pcm = []
        for kind, data in sequence:
            if kind == "control":
                decoder.handle_control(bytes.fromhex(data))
            elif kind == "audio":
                pcm.extend(decoder.handle_audio(bytes.fromhex(data)))
        self.assertEqual(len(pcm), 320)  # Negotiated 160 bytes, not old default 120.
        target.host(dict(attempt=1, result="ready"))
        target.stop()
        await target.tick()
        await asyncio.sleep(0)
        await target.tick()
        self.assertIsNone(target.gate.stream)
        self.assertEqual(self.device.write_voice.await_args_list,
                         [mock.call(GET_CAPABILITIES), mock.call(b"\x0d\x01")])
        self.validate_journal()
        await target.close()

    async def test_cancel_during_negotiation_discards_pre_cancel_start_and_audio(self):
        target = self.receiver()

        async def write(command):
            self.notify(CAPS)
            self.notify(PHYSICAL)
            self.notify(bytes(160), 0x3c)
            self.assertTrue(target._startup)
            target.cancel_input(1)

        self.device.write_voice.side_effect = write
        await target.open()
        self.assertTrue(target.available)
        self.assertFalse(any(e[0] in ("host_start", "audio") for e in self.sent))
        self.notify(PHYSICAL)
        self.assertEqual([e[2] for e in self.sent if e[0] == "host_start"], ["epoch/1"])
        self.validate_journal()
        await target.close()

    async def test_unsupported_reply_never_opens_host_or_guesses_codec(self):
        for reply in (bytes((11, 0, 4, 0, 1, 0, 134, 0, 20)),
                      b"\x0b\x01", bytes((11, 1, 0, 1, 3, 0, 160, 0, 0)),
                      bytes((11, 1, 0, 2, 0, 0, 160, 0, 0)),
                      bytes((11, 1, 0, 2, 3, 0, 0, 0, 0))):
            with self.subTest(reply=reply.hex()):
                target = self.receiver()
                self.device.write_voice.side_effect = lambda _: self.notify(reply)
                await target.open()
                self.notify(PHYSICAL)
                self.assertFalse(target.available)
                self.assertFalse(any(e[0] == "host_start" for e in self.sent))
                self.assertIn("voice_caps_unsupported", [r.get("stage") for r in self.rows])
                self.device.write_voice.assert_awaited_once_with(GET_CAPABILITIES)
                self.validate_journal()

    async def test_only_missing_response_retries_and_stops_after_five_requests(self):
        for write_error, stage in ((OSError("private detail"), "voice_caps_write_failed"),
                                   (None, "voice_caps_timeout")):
            target = self.receiver()
            self.device.write_voice.side_effect = write_error
            with mock.patch.object(adapter, "CAPABILITIES_TIMEOUT", .01):
                await target.open()
            self.assertFalse(target.available)
            self.assertIn(stage, [r.get("stage") for r in self.rows])
            expected = 1 if write_error else 5
            self.assertEqual(self.device.write_voice.await_args_list,
                             [mock.call(GET_CAPABILITIES)] * expected)
            self.device.close_voice.assert_awaited_once()
            target.note_activity(time.monotonic())
            self.assertFalse(target.retry_ready())
            self.assertNotIn("private detail", str(self.rows))
            self.validate_journal()

    async def test_missing_caps_recovers_on_same_fifth_connection_without_replaying_old_press(self):
        for mode in ("hold", "toggle"):
            with self.subTest(mode=mode):
                target = self.receiver()
                target.direct_notifications = True
                target._open_attempts = 4
                async def write(_):
                    if self.device.write_voice.await_count == 1:
                        # The user log: valid button/audio before any CAPS reply.
                        for payload in (b"\x00\x02", b"\x04\x03\x02\x39", b"\x08"):
                            self.notify(payload)
                        self.notify(bytes(160), 0x3c)
                        self.notify(bytes(160), 0x3c)
                        self.notify(RELEASE)
                    else:
                        self.notify(CAPS)
                self.device.write_voice.side_effect = write
                with mock.patch.object(adapter, "CAPABILITIES_TIMEOUT", .01), \
                     mock.patch.object(adapter.config, "load_config",
                                       return_value={"remote_recording_mode": mode}):
                    await target.open()
                    self.assertTrue(target.available)
                    self.assertFalse(any(e[0] == "host_start" for e in self.sent))
                    self.notify(PHYSICAL)
                    self.notify(bytes(160), 0x3c)
                self.assertEqual(target.gate.mode, mode)
                self.assertEqual(sum(e[0] == "host_start" for e in self.sent), 1)
                self.assertEqual(sum(e[0] == "audio" for e in self.sent), 1)
                self.assertEqual(self.observation.counts["not_available"], 6)
                self.device.open_voice.assert_awaited_once_with(direct=True)
                self.device.close_voice.assert_not_awaited()
                self.assertEqual(self.device.write_voice.await_count, 2)
                self.assertEqual(target._open_attempts, 5)
                self.validate_journal()
                await target.close()

    async def test_last_caps_request_can_succeed_and_new_receiver_has_its_own_budget(self):
        for connection in range(2):
            with self.subTest(connection=connection):
                target = self.receiver()
                def write(_):
                    if self.device.write_voice.await_count == 5:
                        self.notify(CAPS)
                        self.notify(PHYSICAL)
                self.device.write_voice.side_effect = write
                with mock.patch.object(adapter, "CAPABILITIES_TIMEOUT", .01):
                    await target.open()
                self.assertTrue(target.available)
                self.assertEqual(self.device.write_voice.await_count, 5)
                self.assertEqual(sum(e[0] == "host_start" for e in self.sent), 1)
                self.device.open_voice.assert_awaited_once()
                self.device.close_voice.assert_not_awaited()
                self.validate_journal()
                await target.close()

    async def test_cancel_while_waiting_for_retry_reply_closes_without_further_writes(self):
        target = self.receiver()
        second = asyncio.Event()
        def write(_):
            if self.device.write_voice.await_count == 2:
                second.set()
        self.device.write_voice.side_effect = write
        with mock.patch.object(adapter, "CAPABILITIES_TIMEOUT", .02):
            task = asyncio.create_task(target.open())
            try:
                await asyncio.wait_for(second.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        target.stop()
        await target.close()
        self.assertEqual(self.device.write_voice.await_count, 2)
        self.device.close_voice.assert_awaited_once()
        self.assertFalse(target._caps_waiting)
        self.assertFalse(target.available)
        self.assertFalse(any(e[0] == "host_start" for e in self.sent))

    async def test_write_timeout_during_retry_is_not_treated_as_missing_reply(self):
        target = self.receiver()
        self.device.write_voice.side_effect = [None, TimeoutError()]
        with mock.patch.object(adapter, "CAPABILITIES_TIMEOUT", .01):
            await target.open()
        self.assertEqual(self.device.write_voice.await_count, 2)
        self.device.close_voice.assert_awaited_once()
        self.assertFalse(target.available)
        stages = [r.get("stage") for r in self.rows]
        self.assertEqual(stages.count("voice_caps_timeout"), 1)
        self.assertEqual(stages.count("voice_caps_write_failed"), 1)
        self.validate_journal()

    async def test_delayed_caps_from_first_request_remains_valid_during_retry(self):
        target = self.receiver()
        first_reply_stamp = None
        async def write(_):
            nonlocal first_reply_stamp
            if self.device.write_voice.await_count == 1:
                first_reply_stamp = time.monotonic()
            else:
                self.notify(CAPS, stamp=first_reply_stamp)
        self.device.write_voice.side_effect = write
        with mock.patch.object(adapter, "CAPABILITIES_TIMEOUT", .01):
            await target.open()
        self.assertTrue(target.available)
        self.assertEqual(self.device.write_voice.await_count, 2)
        self.device.close_voice.assert_not_awaited()
        self.validate_journal()

    async def test_stale_or_wrong_attribute_caps_cannot_complete_negotiation(self):
        target = self.receiver()
        def write(_):
            self.notify(CAPS, stamp=0)
            self.notify(CAPS, attribute=0x29)
        self.device.write_voice.side_effect = write
        with mock.patch.object(adapter, "CAPABILITIES_TIMEOUT", .01):
            await target.open()
        self.assertFalse(target.available)
        self.validate_journal()

    async def test_startup_buffer_is_bounded_and_overflow_is_not_ready(self):
        target = self.receiver()
        def write(_):
            self.notify(CAPS)
            for _ in range(300):
                self.notify(bytes(160), 0x3c)
            self.assertLessEqual(target._startup_bytes, 32768)
            self.assertLessEqual(len(target._startup), 256)
        self.device.write_voice.side_effect = write
        await target.open()
        self.assertFalse(target.available)
        self.assertFalse(target._startup)
        self.assertIn("voice_caps_overflow", [r.get("stage") for r in self.rows])
        self.validate_journal()

    async def test_cancel_during_negotiation_stays_passive_and_clears_memory(self):
        target = self.receiver()
        entered = asyncio.Event()
        async def write(_):
            self.notify(CAPS)
            self.notify(PHYSICAL)
            entered.set()
            await asyncio.Event().wait()
        self.device.write_voice.side_effect = write
        task = asyncio.create_task(target.open())
        await entered.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        target.stop()
        await target.close()
        self.assertFalse(target.available)
        self.assertFalse(target._caps_waiting)
        self.assertFalse(target._startup)
        self.assertFalse(any(e[0] == "host_start" for e in self.sent))

    async def test_passive_detection_rearms_on_legacy_release_without_writes(self):
        target = self.receiver(detect=True)
        await target.open()
        for payload in (b"\x04", b"\x08", b"\x08", b"\x00", b"\x04", b"\x08", b"\x00"):
            self.notify(payload)
        self.assertEqual(sum(e[0] == "mic" for e in self.sent), 2)
        self.device.write_voice.assert_not_called()
        self.validate_journal()

    async def test_device_command_allowlist_still_rejects_arbitrary_negotiations(self):
        from ovb_rc003.chromecast_device_windows import SelectedDevice
        from ovb_rc003.chromecast_pipe_windows import PipeError
        from winrt.windows.devices.bluetooth import BluetoothConnectionStatus
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattWriteOption
        device = SelectedDevice("a" * 64)
        device.device = SimpleNamespace(connection_status=BluetoothConnectionStatus.CONNECTED)
        device.voice_write_option = GattWriteOption.WRITE_WITHOUT_RESPONSE
        device.voice_tx = SimpleNamespace(write_value_with_result_and_option_async=mock.AsyncMock(
            return_value=SimpleNamespace(status=0)))
        await device.write_voice(GET_CAPABILITIES)
        for bad in (b"\x0a", GET_CAPABILITIES[:-1] + b"\x00", bytearray(GET_CAPABILITIES),
                    b"\x0c\x01", b"\x0d\xff", b"\x0d"):
            with self.assertRaises(PipeError):
                await device.write_voice(bad)
        device.changed.set()
        with self.assertRaises(PipeError):
            await device.write_voice(GET_CAPABILITIES)
        self.assertEqual(device.voice_tx.write_value_with_result_and_option_async.await_count, 1)


if __name__ == "__main__":
    unittest.main()
