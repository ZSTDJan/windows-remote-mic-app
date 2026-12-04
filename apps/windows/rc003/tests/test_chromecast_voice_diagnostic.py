import asyncio
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

from ovb_rc003 import chromecast_voice_trace as trace, diagnostic_trace, log_export
from ovb_rc003.app import RC003App
from ovb_rc003.chromecast_etw_windows import Capture
from ovb_rc003.chromecast_channel import Channel, SessionIdentity
from ovb_rc003.chromecast_client import Client
from ovb_rc003.chromecast_device_windows import SelectedDevice
from ovb_rc003.chromecast_observation import Observation, valid_record
from ovb_rc003.chromecast_pipe_windows import PipeError
from ovb_rc003.chromecast_voice import Recording
from ovb_rc003.chromecast_voice_receiver import VoiceReceiver


class StopRepairTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(sys.platform == "win32", "requires WinRT buffer APIs")
    async def test_extended_classic_stream_reaches_gatt_and_command_log(self):
        from winrt.windows.devices.bluetooth import BluetoothConnectionStatus
        from winrt.windows.storage.streams import DataReader

        written = []

        async def write(buffer, _option):
            reader = DataReader.from_buffer(buffer)
            try:
                written.append(bytes(reader.read_byte() for _ in range(buffer.length)))
            finally:
                reader.close()
            return SimpleNamespace(status=0)

        target = SimpleNamespace(changed=threading.Event(), voice_codec=2, voice_write_option=None,
                                 device=SimpleNamespace(connection_status=BluetoothConnectionStatus.CONNECTED),
                                 voice_tx=SimpleNamespace(write_value_with_result_and_option_async=write))
        gate = Recording()
        gate.control(bytes((4, 3, 2, 254)), 1)
        gate.host_result(1, True, 1.1)
        gate.audio(bytes(128), 22)
        extend = gate.tick(22.1)[0]
        self.assertTrue(gate.command_valid(extend))
        await SelectedDevice.write_voice(target, extend.value)
        close = next(e for e in gate.finish(22.2) if e.kind == "device")
        self.assertTrue(gate.command_valid(close))
        await SelectedDevice.write_voice(target, close.value)
        for command in (b"\x0c\xfe", b"\x0d\xff", b"\x0e\xff"):
            with self.assertRaisesRegex(PipeError, "invalid_voice_command"):
                await SelectedDevice.write_voice(target, command)
        self.assertEqual(written, [b"\x0e\xfe", b"\x0d\xfe"])

        records = []
        observation = Observation(records.append)
        with mock.patch("ovb_rc003.chromecast_voice_receiver.config.load_config", return_value={}):
            receiver = VoiceReceiver(target, mock.Mock(), observation=observation)
        for command in written:
            receiver._observe_command(command, 1, "written", time.monotonic())
        self.assertEqual([(row["opcode"], row["stream"]) for row in records], [(14, 254), (13, 254)])

    def blocked_receiver(self):
        device = SimpleNamespace(close_voice=mock.AsyncMock(), open_voice=mock.AsyncMock(),
                                 write_voice=mock.AsyncMock(), voice_attributes={60: "audio", 63: "control"})
        device.cleanup_pending = device._voice_cleanup_failed = device.voice_retryable = False
        device.voice_session, device._voice_services, device.voice_evidence = None, [], {}
        device.can_retry_voice_reopen = SelectedDevice.can_retry_voice_reopen.__get__(device)
        with mock.patch("ovb_rc003.chromecast_voice_receiver.config.load_config", return_value={}):
            voice = VoiceReceiver(device, mock.Mock(), direct_notifications=True)
        voice.available = True
        gate = voice.gate
        t = time.monotonic() - 10
        gate.control(bytes((4, 3, 2, 1)), t)
        gate.host_result(1, True, t + .1)
        close = next(e for e in gate.finish(t + 1, "host_stop") if e.kind == "device")
        gate.command_result(close, False, t + 1.1)
        gate.host_stopped(1, True, t + 1.2)
        return voice

    async def test_reopens_once_and_requires_positive_stop_before_next_start(self):
        voice = self.blocked_receiver()
        gate, device = voice.gate, voice.device
        self.assertIsNone(gate.pending_stop_stream(gate.phase_at + 4.99))
        await voice.tick()
        await voice._stop_repair
        await voice.tick()
        await voice.pending[1]
        await voice.tick()
        for _ in range(3):
            await voice.tick()
        device.close_voice.assert_awaited_once()
        device.open_voice.assert_awaited_once_with(direct=True)
        device.write_voice.assert_awaited_once_with(b"\x0d\x01")
        self.assertEqual(gate.state, "blocked")
        now = time.monotonic()
        voice.notification(63, bytes((0, 0)), now)
        self.assertEqual(gate.state, "blocked")
        gate.tick(now + .31)
        self.assertEqual(gate.state, "idle")
        self.assertTrue(any(e.kind == "host_start" for e in gate.control(bytes((4, 3, 2, 1)), now + .32)))

    async def test_close_failure_and_exit_never_open_a_second_session(self):
        voice = self.blocked_receiver()
        voice.device.close_voice.side_effect = OSError()
        await voice.tick()
        await asyncio.sleep(0)
        await voice.tick()
        await voice.tick()
        self.assertEqual(voice.gate.state, "blocked")
        voice.device.close_voice.assert_awaited_once()
        voice.device.open_voice.assert_not_awaited()
        voice = self.blocked_receiver()
        started = asyncio.Event()
        async def hold_close():
            started.set()
            await asyncio.Future()
        voice.device.close_voice.side_effect = hold_close
        await voice.tick()
        await started.wait()
        voice.stop()
        await voice.close()
        voice.device.open_voice.assert_not_awaited()

    async def test_host_pending_or_late_stop_does_not_reopen(self):
        voice = self.blocked_receiver()
        voice.gate.host_released = False
        await voice.tick()
        self.assertIsNone(voice._stop_repair)
        voice.notification(63, bytes((0, 0)), time.monotonic())
        voice.gate.host_stopped(1, True, time.monotonic())
        await voice.tick()
        voice.device.close_voice.assert_not_awaited()

    async def test_failed_reopen_can_retry_without_losing_original_stop(self):
        voice = self.blocked_receiver()
        device = voice.device
        device.open_voice.side_effect = [TimeoutError(), None]
        await voice.tick()
        await voice._stop_repair
        self.assertFalse(voice.available)
        self.assertFalse(voice.hardware_stopped)
        self.assertFalse(voice.retry_ready())
        await voice.tick()
        voice.note_activity(time.monotonic())
        self.assertTrue(voice.retry_ready())
        await voice.open()
        await voice.tick()
        await voice.pending[1]
        await voice.tick()
        device.close_voice.assert_awaited_once()
        device.write_voice.assert_awaited_once_with(b"\x0d\x01")
        self.assertEqual(voice.gate.state, "blocked")
        voice.notification(63, b"\0\0", time.monotonic())
        now = time.monotonic() + .31
        voice.gate.tick(now)
        voice.gate.control(bytes((4, 3, 2, 1)), now + .01)
        voice.gate.host_result(2, True, now + .02)
        self.assertEqual(voice.gate.state, "recording")

    async def test_reopen_attempt_ceiling_and_unreleased_native_owners(self):
        voice = self.blocked_receiver()
        device = voice.device
        device.open_voice.side_effect = ConnectionError()
        await voice.tick()
        await voice._stop_repair
        await voice.tick()
        for _ in range(4):
            voice.note_activity(time.monotonic())
            self.assertTrue(voice.retry_ready())
            await voice.open()
        voice.note_activity(time.monotonic())
        self.assertFalse(voice.retry_ready())
        self.assertEqual(device.open_voice.await_count, 5)
        self.assertFalse(voice.hardware_stopped)
        voice.stop()
        await voice.close()
        self.assertFalse(voice.retry_ready())
        device.write_voice.assert_not_awaited()
        for field, value in (("cleanup_pending", True), ("_voice_cleanup_failed", True),
                             ("voice_session", object()), ("_voice_services", [object()])):
            with mock.patch.object(device, field, value):
                self.assertFalse(device.can_retry_voice_reopen(TimeoutError()))
        self.assertFalse(device.can_retry_voice_reopen(PermissionError()))

    async def test_stop_delivered_during_resubscription_is_retained(self):
        voice = self.blocked_receiver()
        async def subscribe(**_):
            voice.notification(63, b"\0\0", time.monotonic())
        voice.device.open_voice.side_effect = subscribe
        await voice.tick()
        await voice._stop_repair
        await voice.tick()
        self.assertFalse(voice.queue)
        voice.device.write_voice.assert_not_awaited()
        self.assertEqual(voice.gate.tick(time.monotonic() + .31)[-1].value, "idle")

    async def test_exit_during_retry_does_not_announce_ready_or_send_another_command(self):
        voice = self.blocked_receiver()
        async def finish_during_exit(**_):
            voice.stop()
        voice.device.open_voice.side_effect = finish_during_exit
        await voice.tick()
        await voice._stop_repair
        await voice.tick()
        self.assertFalse(voice.retry_ready())
        self.assertFalse(voice.hardware_stopped)
        voice.device.write_voice.assert_not_awaited()
        self.assertFalse(any(c.args[:3] == ("available", 0, "ready") for c in voice.send.call_args_list))

    async def test_stop_between_scheduling_and_reopen_leaves_live_connection_alone(self):
        voice = self.blocked_receiver()
        await voice.tick()
        voice.notification(63, bytes((0, 0)), time.monotonic())
        await voice._stop_repair
        await voice.tick()
        voice.device.close_voice.assert_not_awaited()
        voice.device.write_voice.assert_not_awaited()


def acl(handle, att):
    pdu = struct.pack("<HH", len(att), 4) + att
    return struct.pack("<HH", 0x2000 | handle, len(pdu)) + pdu


class BluetoothTraceTests(unittest.TestCase):
    def test_windows_declarations_match_value_handles_without_assuming_adjacency(self):
        # A, the user's B declarations, and a layout with gaps between attributes.
        for service, declarations, values in (
                (0x38, (0x39, 0x3B, 0x3E), (0x3A, 0x3C, 0x3F)),
                (0x50, (0x51, 0x53, 0x56), (0x52, 0x54, 0x57)),
                (0x64, (0x65, 0x69, 0x72), (0x66, 0x6B, 0x76))):
            rows = []
            for uid, declared, value in zip(trace._VOICE_UUIDS, declarations, values, strict=True):
                row = trace._GattCharacteristic()
                row.service_handle = service
                row.declaration_handle = declared
                row.value_handle = value
                row.characteristic_uuid.value[:] = struct.unpack("<4I", uid)
                row.properties[5] = 1
                rows.append(row)
            self.assertEqual(trace._match_notification_handles(rows, service, declarations),
                             {values[1]: "audio", values[2]: "control"})
            self.assertIsNone(trace._match_notification_handles(rows, service + 1, declarations))
            self.assertIsNone(trace._match_notification_handles(rows + rows[:1], service, declarations))
            self.assertIsNone(trace._match_notification_handles(rows[:-1], service, declarations))

    def test_native_loss_or_cancelled_consumer_invalidates_final_batch(self):
        for stop, consumer, lost, failure, expected in (
                (0, 0, 0, "", True), (234, 0, 0, "", False), (0, 1223, 0, "", False),
                (0, 0, 1, "", False), (0, 0, 0, "capture_lost", False)):
            with self.subTest(stop=stop, consumer=consumer, lost=lost, failure=failure):
                capture = Capture("test")
                capture.session, capture.consumer, capture.storage = 11, 22, b"fake"
                capture.properties = SimpleNamespace(events_lost=lost, log_lost=0, realtime_lost=0)
                capture.adv, capture.worker = mock.Mock(), mock.Mock()
                capture.adv.ControlTraceW.return_value = stop
                capture.adv.CloseTrace.return_value = 0
                capture.worker.is_alive.return_value = False
                capture._consumer_result, capture.failure = consumer, failure
                capture.queue.append("last")
                self.assertEqual(capture.stop(drain=True), (["last"], expected))
                self.assertFalse(capture.queue)

    def configured(self, observation):
        summary = trace.WindowsVoiceSummary(observation)
        self.configure(summary, result={0x54: "audio", 0x57: "control"})
        return summary

    def configure(self, summary, **mock_options):
        service = SimpleNamespace(device_id="isolated-service", attribute_handle=0x50)
        device = SimpleNamespace(
            voice_service=service,
            voice_evidence=dict(tx_handle=0x51, audio_handle=0x53, control_handle=0x56),
            voice_attributes={0x53: "audio", 0x56: "control"},
        )
        options = {"return_value": mock_options["result"]} if "result" in mock_options else mock_options
        with mock.patch.object(trace, "_notification_handles", **options) as query:
            summary.configure(device)
            summary.configure(device)
            self.assertEqual(summary.state, "layout_pending")
            summary._layout.result(timeout=2)
            summary.accept_layout()
            query.assert_called_once_with("isolated-service", 0x50, (0x51, 0x53, 0x56))

    def test_layout_failure_is_explicit_and_cannot_report_zero_windows_packets(self):
        for value, expected in ((None, "layout_mismatch"), (OSError(), "layout_failed")):
            rows = []
            obs = Observation(rows.append, clock=lambda: 10.)
            windows = trace.WindowsVoiceSummary(obs)
            opts = {"result": value} if value is None else {"side_effect": value}
            self.configure(windows, **opts)
            self.assertEqual(windows.state, expected)
            windows.feed(7, 3, acl(7, bytes.fromhex("1b570004030201")), 10.1)
            windows.finish("capture_lost", 10.5)
            self.assertEqual(rows, [])
            receiver = trace.ReceiverVoiceSummary(obs, windows)
            receiver.start(1, 10.1)
            receiver.finish("receiver_failed", 10.5, reason="receiver_stop")
            self.assertEqual(rows[0]["windows_state"], expected)

    @unittest.skipUnless(sys.platform == "win32", "calls Windows GATT APIs")
    def test_real_windows_lookup_failure_records_native_error(self):
        obs = Observation(lambda row: None)
        windows = trace.WindowsVoiceSummary(obs)
        with tempfile.TemporaryDirectory() as temp:
            device = SimpleNamespace(
                voice_service=SimpleNamespace(device_id=str(Path(temp, "missing-gatt")), attribute_handle=0x50),
                voice_evidence=dict(tx_handle=0x51, audio_handle=0x53, control_handle=0x56),
                voice_attributes={0x53: "audio", 0x56: "control"},
            )
            windows.configure(device)
            windows._layout.result(timeout=2)
            windows.accept_layout()
            self.assertEqual((windows.state, windows.native_error), ("layout_failed", 2))

    def test_fragmented_audio_disconnect_and_capture_loss(self):
        rows = []
        obs = Observation(rows.append, clock=lambda: 10.)
        summary = self.configured(obs)
        start = acl(7, bytes.fromhex("1b570004030201"))
        full = acl(7, b"\x1b\x54\x00abcdef")
        initial = full[4:13]
        rest = full[13:]
        summary.feed(7, 3, start, 10.1)
        summary.feed(7, 3, struct.pack("<HH", 0x2007, len(initial)) + initial, 10.12)
        summary.feed(7, 3, struct.pack("<HH", 0x1007, len(rest)) + rest, 10.13)
        summary.feed(7, 2, bytes.fromhex("050400080008"), 10.14)
        self.assertEqual(rows, [])
        summary.feed(7, 2, bytes.fromhex("050400070008"), 10.15)
        self.assertEqual((rows[0]["outcome"], rows[0]["disconnect_reason"],
                          rows[0]["audio_packets"], rows[0]["audio_bytes"]), ("disconnected", 8, 1, 6))
        summary.finish("service_stopped", 10.2)
        self.assertEqual(len(rows), 1)
        summary = self.configured(obs)
        summary.feed(7, 3, start, 10.2)
        summary.feed(7, 3, b"\x07\x20\x03\x00\x00", 10.21)
        summary.finish("capture_lost", 10.22)
        self.assertEqual((rows[-1]["outcome"], rows[-1]["parse_errors"]), ("capture_lost", 1))

    def test_selected_windows_and_receiver_rounds_reach_standard_export(self):
        identity = SessionIdentity.create("a" * 64)
        events, reader = Channel(identity, commands=False), Channel(identity, commands=False)
        rows = []
        obs = Observation(rows.append, clock=lambda: 10.)
        windows = self.configured(obs)
        device = SimpleNamespace(voice_attributes={0x53: "audio", 0x56: "control"})
        receiver = VoiceReceiver(device, lambda *args: None, observation=obs, direct_notifications=True)
        receiver.available = True
        receiver.voice_summary = trace.ReceiverVoiceSummary(obs, windows)
        sentinel = b"PRIVATE-AUDIO-SENTINEL"
        from ovb_rc003 import config
        with mock.patch.object(config, "load_config", return_value={"remote_recording_mode": "hold"}), \
             mock.patch("ovb_rc003.chromecast_voice_receiver.time.monotonic") as clock:
            for attempt in (1, 2):
                clock.return_value = 10. + attempt
                start = bytes((4, 3, 2, attempt))
                windows.feed(7, 3, acl(7, b"\x1b\x57\x00" + start), clock.return_value)
                receiver.notification(0x56, start, clock.return_value)
                receiver.effects(receiver.gate.host_result(attempt, True, clock.return_value))
                # A different handle's audio must never appear in selected-device metrics.
                windows.feed(7, 3, acl(8, b"\x1b\x54\x00" + sentinel), clock.return_value + .01)
                windows.feed(7, 3, acl(7, b"\x1b\x54\x00" + sentinel), clock.return_value + .02)
                if attempt == 1:
                    clock.return_value += .03
                    receiver.notification(0x53, sentinel, clock.return_value)
                clock.return_value += .1
                stop = b"\x00\x02"
                windows.feed(7, 3, acl(7, b"\x1b\x57\x00" + stop), clock.return_value)
                receiver.notification(0x56, stop, clock.return_value)
                receiver.effects(receiver.gate.host_stopped(attempt, True, clock.return_value + .4))
                receiver.effects(receiver.gate.tick(clock.return_value + .5))
        expected = [("windows", 1, None), ("receiver", 1, 1), ("windows", 1, None), ("receiver", 0, 0)]
        summaries = [row for row in rows if row["kind"] == "voice_round"]
        self.assertEqual([(row["layer"], row["audio_packets"], row.get("forwarded_frames"))
                          for row in summaries if row["layer"] != "comparison"], expected)
        comparisons = [row for row in summaries if row["layer"] == "comparison"]
        self.assertEqual([(row["outcome"], row["audio_packets"], row["receiver_packets"])
                          for row in comparisons], [("awaiting_idle", 1, 1), ("matched_segment", 1, 1),
                                                     ("awaiting_idle", 1, 0), ("matched_segment", 1, 0)])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            diagnostics = diagnostic_trace.DiagnosticTrace(root, enabled=True)
            self.addCleanup(diagnostics.close)
            app = SimpleNamespace(_selected_remote_key=identity.entity, _diagnostic_trace=diagnostics)
            client = Client(identity.entity, mode="run", on_edge=None)
            client.identity = identity
            client.on_voice_round = lambda source, row: RC003App._record_chromecast_voice_round(app, source, row)
            for row in summaries:
                message = reader.decode(events.encode("evidence", record=row))
                client._observe_evidence(message)
            app._selected_remote_key = "b" * 64
            client._observe_evidence(message)
            diagnostics.set_enabled(False)
            app._selected_remote_key = identity.entity
            client._observe_evidence(message)
            dest = root / "trace.zip"
            self.assertEqual(log_export.export_logs(dest, root=root).outcome, "exported")
            with zipfile.ZipFile(dest) as archive:
                data = archive.read("diagnostic-trace.jsonl")
                records = [row for line in data.splitlines() if (row := json.loads(line))["event"]
                           == "chromecast_voice_round"]
                self.assertEqual([row["record"] for row in records], summaries)
                self.assertEqual(records[-1]["operation_id"], f"{identity.generation[:12]}:voice:2")
                self.assertEqual(records[-1]["selected_ref"], identity.entity[:12])
                self.assertNotIn(sentinel, data)
                self.assertNotIn(identity.entity.encode(), data)
                self.assertFalse(json.loads(archive.read("export-info.json"))["includes_recordings"])
        self.assertFalse(valid_record(dict(summaries[0], payload="x")))

    def test_stop_pending_exports_observed_segment_and_settles_on_confirmed_idle(self):
        rows = []
        obs = Observation(rows.append, clock=lambda: 10.)
        windows = self.configured(obs)
        receiver = trace.ReceiverVoiceSummary(obs, windows)
        for value, stamp in ((b"\x04\x03\x02\x01", 11.), (b"\x00\x02", 11.04),
                             (b"\x04\x00\x02\x00", 11.08)):
            windows.feed(7, 3, acl(7, b"\x1b\x57\x00" + value), stamp)
            receiver.control(value, stamp + .03)
            if stamp == 11.:
                receiver.start(1, stamp + .03, mode="toggle")
        # A packet can reach ETW before WinRT even sees START. Match by
        # the markers observed by each side, not the WinRT callback time.
        for stamp in (11.09, 11.2):
            windows.feed(7, 3, acl(7, b"\x1b\x54\x00frame"), stamp)
            receiver.packet(5)
            receiver.forwarded(1)
        receiver.finish("attempt_finished", 11.3, reason="second_press")
        snapshot = rows[-1]
        self.assertEqual((snapshot["outcome"], snapshot["audio_packets"], snapshot["receiver_packets"]),
                         ("stop_unconfirmed", 2, 2))
        windows.feed(7, 3, acl(7, b"\x1b\x54\x00later"), 11.4)
        receiver.packet(5)
        receiver.forwarded(1)
        windows.feed(7, 3, acl(7, bytes.fromhex("1b57000000")), 11.5)
        receiver.control(b"\x00\x00", 11.53)
        receiver.settle(1)
        confirmed = rows[-1]
        self.assertEqual((confirmed["outcome"], confirmed["revision"], confirmed["audio_packets"],
                          confirmed["receiver_packets"], confirmed["stream_mode"]),
                         ("matched_segment", 1, 3, 3, "software"))
        for field in ("attempt", "started_ms", "application_ended_ms"):
            self.assertEqual(snapshot[field], confirmed[field])
        self.assertGreater(confirmed["ended_ms"], confirmed["application_ended_ms"])
        self.assertEqual(next(r for r in rows if r["layer"] == "receiver")["forwarded_frames"], 2)

    def test_missing_software_start_cannot_use_the_earlier_physical_stop(self):
        rows = []
        obs = Observation(rows.append, clock=lambda: 10.)
        windows = self.configured(obs)
        receiver = trace.ReceiverVoiceSummary(obs, windows)
        for value, stamp in ((b"\x04\x03\x02\x01", 11.), (b"\x00\x02", 11.05)):
            windows.feed(7, 3, acl(7, b"\x1b\x57\x00" + value), stamp)
            receiver.control(value, stamp)
            if stamp == 11.:
                receiver.start(1, stamp, mode="toggle")
        receiver.control(b"\x04\x00\x02\x00", 11.1)
        windows.feed(7, 3, acl(7, b"\x1b\x54\x00test"), 11.2)
        receiver.packet(4)
        receiver.finish("attempt_finished", 11.3, reason="second_press")
        receiver.control(b"\x00\x00", 11.4)
        receiver.settle(1)
        self.assertEqual([(r["outcome"], r["windows_seen"], r["receiver_packets"])
                          for r in rows if r["layer"] == "comparison"],
                         [("unmatched_segment", False, 1)] * 2)

    def test_late_audio_after_a_stop_is_not_a_comparable_segment(self):
        rows = []
        obs = Observation(rows.append, clock=lambda: 10.)
        windows = self.configured(obs)
        receiver = trace.ReceiverVoiceSummary(obs, windows)
        start, stop = b"\x04\x03\x02\x01", b"\x00\x02"
        windows.feed(7, 3, acl(7, b"\x1b\x57\x00" + start), 11.)
        receiver.control(start, 11.01)
        receiver.start(1, 11.01)
        windows.feed(7, 3, acl(7, b"\x1b\x54\x00test"), 11.2)
        windows.feed(7, 3, acl(7, b"\x1b\x57\x00" + stop), 11.22)
        receiver.control(stop, 11.24)
        receiver.finish("attempt_finished", 11.24, reason="released")
        receiver.packet(4)  # This callback arrived after the receiver's STOP.
        receiver.settle(1)
        self.assertEqual(rows[-1]["outcome"], "incomplete_capture")

    def test_fast_hold_handoff_counts_buffered_audio_once(self):
        rows = []
        obs = Observation(rows.append, clock=lambda: 10.)
        device = SimpleNamespace(voice_attributes={0x53: "audio", 0x56: "control"})
        receiver = VoiceReceiver(device, lambda *args: None, observation=obs, direct_notifications=True)
        receiver.available = True
        receiver.voice_summary = trace.ReceiverVoiceSummary(obs)
        from ovb_rc003 import config
        with mock.patch.object(config, "load_config", return_value={"remote_recording_mode": "hold"}), \
             mock.patch("ovb_rc003.chromecast_voice_receiver.time.monotonic") as clock:
            def notify(t, attr, data):
                clock.return_value = t
                receiver.notification(attr, data, t)

            notify(11., 0x56, bytes((4, 3, 2, 1)))
            receiver.effects(receiver.gate.host_result(1, True, 11.01))
            notify(11.02, 0x53, b"first")
            notify(11.2, 0x56, bytes((0, 2)))
            notify(11.21, 0x56, bytes((4, 3, 2, 2)))
            notify(11.22, 0x53, b"early1")
            notify(11.23, 0x53, b"early2")
            clock.return_value = 11.64
            receiver.effects(receiver.gate.host_stopped(1, True, 11.64))
            receiver.effects(receiver.gate.host_result(2, True, 11.65))
            notify(11.8, 0x56, bytes((0, 2)))
            clock.return_value = 12.3
            receiver.effects(receiver.gate.host_stopped(2, True, 12.3))
            self.assertEqual(receiver.gate.state, "idle")
        self.assertEqual([(r["attempt"], r["audio_packets"], r["forwarded_frames"]) for r in rows
                          if r["kind"] == "voice_round"], [(1, 1, 1), (2, 2, 2)])

    @unittest.skipUnless(sys.platform == "win32", "uses a local Windows message pipe")
    def test_full_diagnostic_pipe_cannot_skip_the_next_stop_sequence(self):
        from ovb_rc003.chromecast_channel import MAX_MESSAGE_BYTES
        from ovb_rc003.chromecast_hid_worker import _write_evidence
        from ovb_rc003.chromecast_pipe_windows import Pipe, PipeFull, write_optional

        identity = SessionIdentity.create("a" * 64)
        server = Pipe(identity, server=True)
        self.addCleanup(server.close)
        worker = Pipe(identity, server=False)
        self.addCleanup(worker.close)
        deadline = time.monotonic() + 3.
        worker.connect(deadline, threading.Event())
        server.connect(deadline, threading.Event())
        incoming, outgoing = Channel(identity, commands=False), Channel(identity, commands=False)
        worker.write(outgoing.encode("ready"))
        incoming.decode(server.read())
        filler = 0
        for size in (MAX_MESSAGE_BYTES, 35, 1):
            for _ in range(500):
                try:
                    worker.write(b"x" * size)
                except PipeFull:
                    break
                filler += 1
            else:
                self.fail("pipe did not reach quota")
        obs = Observation(lambda row: _write_evidence(outgoing, worker, row), clock=lambda: 10.)
        summary = trace.ReceiverVoiceSummary(obs)
        summary.start(1, 10.)
        summary.finish("attempt_finished", 11., reason="released")
        self.assertEqual(obs.counts["send_failed"], 1)
        self.assertEqual(outgoing.sequence, incoming.sequence)
        with self.assertRaises(PipeFull):
            write_optional(worker, outgoing, "voice", event="lifecycle", attempt=1,
                           data="stopping/hold/120/1000/released", time=11.)
        self.assertEqual(outgoing.sequence, incoming.sequence)
        for _ in range(filler):
            self.assertTrue(server.read().startswith(b"x"))
        worker.write(outgoing.encode("voice", event="lifecycle", attempt=1,
                                     data="stopping/hold/120/1000/released", time=11.))
        self.assertEqual(incoming.decode(server.read())["event"], "lifecycle")
