import asyncio
from collections import deque
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ovb_rc003 import chromecast_classic_input as source
from ovb_rc003 import chromecast_device_windows as devices
from ovb_rc003 import chromecast_hid_worker as worker
from ovb_rc003.chromecast_channel import Channel, SessionIdentity
from ovb_rc003.chromecast_client import Client
from ovb_rc003.chromecast_etw_windows import Capture as NativeCapture
from ovb_rc003.chromecast_observation import Observation
from tests.test_chromecast_buttons import CAPTURE_DETAILS, ENTITY, RADIO, acl, incomplete_notification, notification
from tests.test_diagnostic_failure_export import exported, journal


class ChromecastClassicInputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device = NS(classic_input_model=source._A_MODEL, radio=RADIO, changed=asyncio.Event(), device=object(),
                         _connection_status=lambda: 1, voice_session=NS(session_status=1),
                         _start_voice_session=AsyncMock(), reopen_classic_connection=AsyncMock())
        self.tap = source.ChromecastClassicInput(self.device, SessionIdentity.create(ENTITY))
        self.addCleanup(self.tap.close)
        self.capture = Mock()
        self.rows = []
        def poll():
            rows, self.rows = self.rows, []
            return rows
        self.capture.poll.side_effect = poll
        def packet(kind, att, handle=0x31):
            return kind, acl(att, handle), time.monotonic()
        self.packet = packet
        async def probe(marker):
            self.rows.extend([packet(4, b"\x06\x01\x00\xff\xff\x00\x28" + marker.bytes[::-1]),
                              packet(3, b"\x01\x06\x01\x00\x0a")])
            return True, 0
        self.device.probe = probe
        self.enterContext(patch.object(source, "Capture", return_value=self.capture))
        self.enterContext(patch.object(source, "sensitive_logging_enabled", return_value=True))
        self.enterContext(patch("ovb_rc003.xiaomi_input_recovery_windows.chromecast_keyboard_binding", return_value=None))

    async def test_bound_driver_is_selected_in_standard_and_frozen_modes(self):
        for frozen in (False, True):
            for enhanced, present in ((False, True), (True, True), (True, False)):
                with self.subTest(frozen=frozen, enhanced=enhanced, present=present):
                    identity = SessionIdentity.create(ENTITY)
                    commands, reader = Channel(identity, commands=True), Channel(identity, commands=False)
                    inbox = deque([commands.encode("start", mode="run")])
                    rows = []
                    device = NS(classic_input_model=source._B_MODEL, changed=asyncio.Event(),
                                open=AsyncMock(), close_voice=AsyncMock(), close=Mock())
                    stamp = time.monotonic()
                    tap = Mock(start=AsyncMock(), source_alive=lambda: True, waiting_for_link=False,
                               poll_startup=Mock(return_value=[]), close=Mock(return_value=True),
                               poll=Mock(return_value=[("hook_ready", "", stamp),
                                   ("report", "0300000000000000", stamp),
                                   ("report", "0000000000000000", stamp)]))

                    def write(raw):
                        event = reader.decode(raw)
                        rows.append(event)
                        if event["type"] == "edge" and event["action"] == "up":
                            inbox.append(commands.encode("stop"))

                    pipe = NS(read=lambda: inbox.popleft() if inbox else None, write=write)
                    with (patch.object(worker, "_selected", return_value=True),
                          patch.object(worker, "SelectedDevice", return_value=device),
                          patch.object(worker, "inspect_peer"), patch.object(worker, "verify_peer"),
                          patch.object(worker, "enable_sensitive_logging") as enable,
                          patch.object(worker.sys, "frozen", frozen, create=True),
                          patch("ovb_rc003.dev_session.is_active", return_value=False),
                          patch("ovb_rc003.xiaomi_input_recovery_windows.chromecast_keyboard_binding",
                                return_value=NS(enhanced=enhanced, present=present, instance="selected-only")) as lookup,
                          patch.object(source, "ChromecastClassicInput", return_value=tap) as create):
                        self.assertEqual(await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 3), 0)
                    lookup.assert_called_once_with(ENTITY)
                    self.assertEqual(create.call_args.kwargs.get("bound_keyboard"), "selected-only" if enhanced else None)
                    self.assertEqual(enable.call_count, 0 if enhanced else 1)
                    self.assertEqual([row["action"] for row in rows if row["type"] == "edge"], ["down", "up"])
                    self.assertEqual(rows[-1]["type"], "stopped")

    async def test_start_prepares_capture_after_identifying_classic_device(self):
        for model, mode, repair_error in (
            (source._A_MODEL, "run", None),
            (source._B_MODEL, "run", PermissionError()),
            (source._A_MODEL, "detect", None),
            (None, "run", None),
        ):
            with self.subTest(model=model, mode=mode, repair_error=repair_error):
                identity = SessionIdentity.create(ENTITY)
                commands = Channel(identity, commands=True)
                events = Channel(identity, commands=False)
                inbox = deque([commands.encode("start", mode=mode)])
                rows = []
                device = NS(classic_input_model=None, google_tv_input=model is None,
                            changed=asyncio.Event(), close_voice=AsyncMock(), close=Mock())

                async def open_device(**_kwargs):
                    device.classic_input_model = model

                device.open = open_device
                prepared = False

                def enable():
                    nonlocal prepared
                    self.assertIs(device.classic_input_model, model)
                    if repair_error:
                        raise repair_error
                    prepared = True

                async def start_input():
                    self.assertEqual(prepared, model is not None and mode == "run")
                    if mode == "detect":
                        raise source.PipeError("sensitive_logging_disabled")

                def poll_input():
                    stamp = time.monotonic()
                    return [("hook_ready", "", stamp),
                            ("report", "0300000000000000", stamp),
                            ("report", "0000000000000000", stamp)]

                def write(raw):
                    event = events.decode(raw)
                    rows.append(event)
                    if event["type"] == "edge" and event["action"] == "up":
                        inbox.append(commands.encode("stop"))

                def google_tv_start():
                    self.assertFalse(prepared)
                    raise source.PipeError("capture_failed")

                tap = Mock(start=start_input, poll=poll_input, waiting_for_link=False,
                           poll_startup=Mock(return_value=[]), close=Mock(return_value=True))
                tv = Mock(start=google_tv_start, poll_startup=Mock(return_value=[]),
                          close=Mock(return_value=True))
                pipe = NS(read=lambda: inbox.popleft() if inbox else None, write=write)
                with (
                    patch.object(worker, "_selected", return_value=True),
                    patch.object(worker, "SelectedDevice", return_value=device),
                    patch.object(worker, "inspect_peer"),
                    patch.object(worker, "verify_peer"),
                    patch.object(worker, "enable_sensitive_logging", side_effect=enable) as configure,
                    patch.object(worker, "GoogleTvInput", return_value=tv),
                    patch.object(source, "ChromecastClassicInput", return_value=tap) as classic,
                ):
                    await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 3)
                self.assertEqual(configure.call_count, int(model is not None and mode == "run"))
                if repair_error:
                    classic.assert_not_called()
                    self.assertEqual(rows[-1]["reason"], "sensitive_logging_enable_failed")
                elif mode == "detect":
                    self.assertEqual(rows[-1]["reason"], "sensitive_logging_disabled")
                elif model is None:
                    self.assertEqual(rows[-1]["reason"], "hid_capture_failed")
                else:
                    self.assertTrue(any(row["type"] == "ready" for row in rows))
                    self.assertEqual([row["action"] for row in rows if row["type"] == "edge"], ["down", "up"])
                    self.assertEqual(rows[-1]["type"], "stopped")

    async def test_win10_arms_only_the_current_probe_and_reduces_trace_after_ready(self):
        with patch.object(source.sys, "getwindowsversion", return_value=NS(build=19045), create=True), \
                patch.object(source.sys, "platform", "win32"), \
                patch.object(source, "live_input_attribute", AsyncMock(return_value=0x29)), \
                patch.object(source, "Capture", return_value=self.capture) as create_capture:
            await self.tap.start()
        create_capture.assert_called_once_with(
            self.tap.identity.generation, acl_write_probe=self.tap.source.probe_request)
        self.capture.finish_source_probe.assert_called_once_with()
        self.assertEqual(self.tap.poll()[0][0], "hook_ready")

    async def test_bound_driver_uses_paired_winrt_link_without_starting_bluetooth_trace(self):
        self.tap.bound_keyboard = "selected"
        reader = Mock(start=Mock(return_value=False), poll=Mock(return_value=[
            ("input_payload_unavailable", {}, time.monotonic())]), close=Mock(return_value=True))
        with patch.object(source, "live_input_attribute", AsyncMock(return_value=0x29)) as identify, \
                patch("ovb_rc003.chromecast_quarbor_input.ChromecastQuarborInput", return_value=reader), \
                patch.object(source, "sensitive_logging_enabled", return_value=False) as capture_settings:
            await self.tap.start()
        identify.assert_awaited_once()
        capture_settings.assert_not_called()
        self.capture.start.assert_not_called()
        self.assertEqual([row[0] for row in self.tap.poll()], ["hook_ready", "input_payload_unavailable"])
        reader.abort_start.assert_not_called()
        self.assertTrue(self.tap.close())

    async def test_wait_for_real_connection_then_prove_reports_and_reject_other_handle(self):
        self.device._connection_status = Mock(side_effect=[0, 1, 1])
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)) as live:
            await self.tap.start()
            live.assert_awaited_once()
        self.rows.extend([self.packet(3, notification(3, 0x29), 0x32),
                          self.packet(3, notification(3, 0x29)), self.packet(3, notification(0, 0x29))])
        self.assertEqual([(kind, data[:2]) for kind, data, _ in self.tap.poll()],
                         [("hook_ready", ""), ("report", "03"), ("report", "00")])
        self.tap.close()
        self.capture.stop.assert_called_once()

    async def test_b_converts_two_byte_keys_from_the_verified_attribute(self):
        self.device.classic_input_model = source._B_MODEL
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x2B)) as live:
            await self.tap.start()
            live.assert_awaited_once()
            self.assertEqual(live.await_args.args[:2], (self.device.device, source._B_MODEL))
        def consumer(usage, attribute=0x2B):
            return self.packet(3, b"\x1b" + attribute.to_bytes(2, "little") + usage.to_bytes(2, "little"))
        self.rows.append(consumer(0x0042, attribute=0x29))
        for usage in (0x0042, 0x0224, 0x00E9, 0x00EA):
            self.rows.extend((consumer(usage), consumer(0)))
        self.assertEqual([data[:2] for _, data, _ in self.tap.poll()],
                         ["", "03", "00", "0b", "00", "0c", "00", "0d", "00"])
        self.rows.append(consumer(0x1234))
        with self.assertRaisesRegex(source.PipeError, "unknown_key_report"):
            self.tap.poll()

    async def test_unreachable_refreshes_only_selected_endpoint_before_capture(self):
        clock = Mock(wraps=time.monotonic)
        ticks = iter([0, 16, 16])
        clock.side_effect = lambda: next(ticks, time.monotonic())
        with patch.object(source, "time", NS(monotonic=clock)), patch.object(
                source, "live_input_attribute", new=AsyncMock(side_effect=[None, 0x29])):
            await self.tap.start()
        self.device.reopen_classic_connection.assert_awaited_once()

    async def test_rejected_identity_reads_report_device_info_failure_with_the_original_gatt_status(self):
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattCommunicationStatus as Status

        for connected, step, status, reason in (
            (1, "service", Status.ACCESS_DENIED, "classic_device_info_unavailable"),
            (1, "characteristic", Status.PROTOCOL_ERROR, "classic_device_info_unavailable"),
            (1, "identity_value", Status.ACCESS_DENIED, "classic_device_info_unavailable"),
            (0, "service", Status.ACCESS_DENIED, "classic_link_unconfirmed"),
        ):
            with self.subTest(connected=connected, step=step, status=status):
                characteristic = NS(read_value_with_cache_mode_async=AsyncMock(return_value=NS(status=status)))
                service = NS(close=Mock(), get_characteristics_for_uuid_with_cache_mode_async=AsyncMock(
                    return_value=NS(status=status if step == "characteristic" else Status.SUCCESS,
                                    characteristics=[characteristic])))
                self.device.device = NS(get_gatt_services_for_uuid_with_cache_mode_async=AsyncMock(
                    return_value=NS(status=status if step == "service" else Status.SUCCESS,
                                    services=[] if step == "service" else [service])))
                self.device._connection_status = Mock(return_value=connected)
                self.device.voice_session.session_status = connected
                records = []
                self.tap.observation = Observation(records.append)

                with self.assertRaisesRegex(source.PipeError, reason):
                    await self.tap.start()

                self.assertEqual(records[-1]["state"], "failed")
                self.assertEqual(records[-1]["phase"], step)
                self.assertEqual(records[-1]["connected"], connected)
                self.assertEqual(records[-1]["status"], int(status))
                self.device.reopen_classic_connection.assert_not_awaited()
                self.capture.start.assert_not_called()

    async def test_sleep_keeps_link_open_and_connected_read_failure_reaches_zip(self):
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattCommunicationStatus as Status

        identity = self.tap.identity
        tx, rx = Channel(identity, commands=False), Channel(identity, commands=False)
        client = Client(identity.entity, mode="run", on_edge=Mock())
        client.identity = identity
        client.on_wake_wait_changed = Mock()
        events = []
        self.tap.observation = Observation(
            lambda row: events.append(rx.decode(tx.encode("evidence", record=row))))
        ticks = [0.0]
        self.device._connection_status = lambda: int(ticks[0] >= 120)
        self.device.voice_session.session_status = 0
        service = NS(close=Mock(), get_characteristics_for_uuid_with_cache_mode_async=AsyncMock(
            return_value=NS(status=Status.UNREACHABLE)))
        self.device.device = NS(get_gatt_services_for_uuid_with_cache_mode_async=AsyncMock(
            return_value=NS(status=Status.SUCCESS, services=[service])))

        async def advance(delay):
            ticks[0] += delay
            self.device.voice_session.session_status = self.device._connection_status()
            if ticks[0] < 120:
                self.device.reopen_classic_connection.assert_not_awaited()
                self.assertEqual(service.get_characteristics_for_uuid_with_cache_mode_async.await_count, 1)

        clock = NS(monotonic=lambda: ticks[0])
        async_api = NS(create_task=asyncio.create_task, CancelledError=asyncio.CancelledError, sleep=advance)
        with patch.object(source, "time", clock), patch.object(source, "asyncio", async_api):
            with self.assertRaisesRegex(source.PipeError, "classic_device_info_unavailable"):
                await self.tap._wait_for_link()
        self.assertEqual(self.device.reopen_classic_connection.await_count, 2)
        self.assertLess(service.get_characteristics_for_uuid_with_cache_mode_async.await_count, 30)
        self.capture.start.assert_not_called()

        with tempfile.TemporaryDirectory() as folder, journal(Path(folder)) as (logger, _):
            with patch("ovb_rc003.chromecast_client.logging.getLogger", return_value=logger):
                for event in events:
                    client._observe_evidence(event)
                for stage in ("waiting_classic_wake", "waiting_classic_wake", "checking_classic_link",
                              "checking_classic_link"):
                    client._observe_evidence(rx.decode(tx.encode("evidence", record={
                        "kind": "stage", "stage": stage, "elapsed_ms": 0})))
                client._log_input_flow()
                client._last_input_log -= 3
                client._log_input_flow()
                client._count_input("received")
                client._log_input_flow()
                client._log_input_flow(final=True)
            _, manifest, files = exported(Path(folder))
        self.assertFalse(manifest["incomplete"])
        log = files["app.log"]
        rows = [json.loads(line.split(" record=", 1)[1]) for line in log.splitlines() if " record=" in line]
        self.assertTrue(any(r.get("state") == "waiting" and r["connected"] == r["session"] == 0 for r in rows))
        self.assertTrue(any(r.get("state") == "probe" and r["connected"] == r["status"] == 1
                            and r["phase"] == "characteristic" for r in rows))
        self.assertTrue(any(r.get("state") == "failed" and r["reopens"] == 2
                            and r["outcome"] == "retries_exhausted" for r in rows))
        self.assertEqual(log.count('"stage":"waiting_classic_wake"'), 1)
        self.assertEqual(log.count('"stage":"checking_classic_link"'), 1)
        self.assertEqual(log.count("Chromecast input delivery"), 3)
        self.assertEqual([call.args for call in client.on_wake_wait_changed.call_args_list], [(True,), (False,)])

    async def test_next_clock_tick_preserves_both_key_edges_in_order(self):
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)):
            await self.tap.start()
        now = time.monotonic()
        self.rows.extend((3, acl(notification(code, 0x29), 0x31), now + .008)
                         for code in (3, 0))
        with patch.object(source, "_CLOCK_TICK", .015625), patch.object(
                source, "time", NS(monotonic=lambda: now)):
            self.assertEqual([kind for kind, _, _ in self.tap.poll()], ["hook_ready"])
            now += .016
            self.assertEqual([data[:2] for _, data, _ in self.tap.poll()], ["03", "00"])
            self.assertEqual(self.tap.poll(), [])

    async def test_late_unrelated_controller_event_does_not_end_selected_input(self):
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)):
            await self.tap.start()
        late = time.monotonic() - 2
        other_disconnect = bytes.fromhex("050400320013")
        selected_disconnect = bytes.fromhex("050400310013")
        self.rows.extend([(2, other_disconnect, late), (2, bytes.fromhex("0e00"), late),
                          self.packet(3, notification(3, 0x29))])
        self.assertEqual([kind for kind, _, _ in self.tap.poll()], ["hook_ready", "report"])
        self.rows.append((2, selected_disconnect, late))
        with self.assertRaisesRegex(source.PipeError, "stale_source_packet"):
            self.tap.poll()
        self.assertFalse(self.tap.source.ready)

    async def test_voice_notification_does_not_advance_or_invalidate_button_time(self):
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)):
            await self.tap.start()
        self.rows.extend([
            (3, acl(b"\x1b\x3f\x00test", 0x31), time.monotonic() - 3),
            (3, acl(b"\x1b\x3c\x00data", 0x31), time.monotonic() + 2),
            self.packet(3, notification(3, 0x29)), self.packet(3, notification(0, 0x29)),
        ])
        self.assertEqual([data[:2] for _, data, _ in self.tap.poll()], ["", "03", "00"])
        self.rows.append((3, acl(notification(3, 0x29), 0x31), time.monotonic() - 3))
        with self.assertRaisesRegex(source.PipeError, "stale_source_packet"):
            self.tap.poll()

    async def test_existing_capture_counts_only_the_proven_voice_source(self):
        from ovb_rc003.chromecast_observation import Observation
        from ovb_rc003.chromecast_voice_trace import WindowsVoiceSummary

        records = []
        self.tap.voice_summary = summary = WindowsVoiceSummary(Observation(records.append))
        start = b"\x1b\x3f\x00\x04\x03\x02\x01"
        audio = b"\x1b\x3c\x00abcdef"
        stop = b"\x1b\x3f\x00\x00\x02"
        summary._attributes = {0x3c: "audio", 0x3f: "control"}
        # Before proof, voice packets from even the eventual owned handle are ignored.
        self.capture.start.side_effect = lambda: self.rows.extend([
            self.packet(3, start), self.packet(3, audio), self.packet(3, stop)])
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)):
            await self.tap.start()
        self.assertEqual(records, [])
        self.rows.extend([
            self.packet(3, start), self.packet(3, audio, handle=0x38),
            self.packet(3, audio), self.packet(3, notification(3, 0x29)),
            self.packet(3, notification(0, 0x29)), self.packet(3, stop),
        ])
        self.assertEqual([data[:2] for _, data, _ in self.tap.poll()], ["", "03", "00"])
        self.assertEqual([(row["outcome"], row["audio_packets"], row["audio_bytes"], row["stop_code"])
                          for row in records], [("device_stop", 1, 6, 2)])

    @unittest.skipUnless(sys.platform == "win32", "uses the Windows session owner mutex")
    async def test_capture_mutex_is_released_by_owner_during_worker_cleanup(self):
        from ovb_rc003.single_instance import BridgeInstanceGuard
        guard = BridgeInstanceGuard(name="Local\\RemoteMic-CaptureTest-" + self.tap.identity.generation)
        self.capture.start.side_effect = guard.__enter__
        self.capture.stop.side_effect = lambda: guard.__exit__(None, None, None)
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)):
            await self.tap.start()
        self.assertTrue(await asyncio.to_thread(self.tap.close))

    async def test_malformed_b_report_preserves_capture_details_and_ends_with_exact_reason(self):
        identity = SessionIdentity.create(ENTITY)
        commands = Channel(identity, commands=True)
        reader = Channel(identity, commands=False)
        inbox = deque([commands.encode("start", mode="run", recover=True)])
        events = []

        def write(raw):
            event = reader.decode(raw)
            events.append(event)
            if event["type"] == "ready":
                packet = acl(b"\x1b\x2b\x00\x42\x00")[:-1]
                capture = CAPTURE_DETAILS | dict(capture_user_data_length=len(packet) + 8,
                                                 capture_property_length=len(packet),
                                                 capture_extracted_length=len(packet))
                self.rows.append((3, packet, time.monotonic(), capture))

        self.device.classic_input_model = source._B_MODEL
        self.device.open = self.device.close_voice = AsyncMock()
        self.device.close = Mock()
        self.enterContext(patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x2B)))
        self.enterContext(patch.multiple(worker, SelectedDevice=Mock(return_value=self.device),
                                         inspect_peer=Mock(), verify_peer=Mock(),
                                         _selected=Mock(return_value=True)))
        pipe = NS(read=lambda: inbox.popleft() if inbox else None, write=write)
        self.assertEqual(await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 3), 0)

        failed = next(event for event in events if event.get("phase") == "failed")
        self.assertEqual(failed["stage"], "receive")
        self.assertEqual(failed["reason"], "invalid_acl_length")
        self.assertEqual(failed["acl_length_relation"], "short")
        self.assertEqual((failed["acl_declared_length"], failed["acl_actual_length"]), (9, 8))
        self.assertEqual((failed["capture_event_id"], failed["capture_extracted_length"]), (402, 12))
        self.assertEqual(failed["att_attribute"], 0x2B)
        self.assertEqual((events[-1]["type"], events[-1]["reason"]), ("error", "invalid_acl_length"))
        self.assertFalse(any(event["type"] in ("edge", "retry") for event in events))
        self.device.close.assert_called_once()

    async def test_header_only_a_report_cancels_ordinary_key_and_keeps_voice_alive(self):
        await self._check_header_only_report(
            source._A_MODEL, 0x29, notification(3, 0x29), notification(0, 0x29), 8,
        )

    async def test_header_only_compact_a_report_recovers_without_stopping_voice(self):
        await self._check_header_only_report(
            source._A_MODEL, 0x29, notification(3, 0x29)[:4], notification(0, 0x29)[:4], 1,
        )

    async def test_header_only_b_report_cancels_ordinary_key_and_keeps_voice_alive(self):
        await self._check_header_only_report(
            source._B_MODEL, 0x2B, b"\x1b\x2b\x00\x42\x00", b"\x1b\x2b\x00\x00\x00", 2,
        )

    async def _check_header_only_report(self, model, attribute, down, neutral, missing):
        identity = SessionIdentity.create(ENTITY)
        commands = Channel(identity, commands=True)
        reader = Channel(identity, commands=False)
        inbox = deque([commands.encode("start", mode="run", recover=True, voice=True)])
        events, voice_rows = [], []

        def voice_notification(*_):
            self.rows.extend(self.packet(3, att) for att in (neutral, down, neutral))

        live_voice = NS(open=AsyncMock(), close=AsyncMock(), stop=Mock(), tick=AsyncMock(),
                        notification=Mock(side_effect=voice_notification), note_activity=Mock(),
                        retry_ready=lambda: False, hardware_stopped=True, available=False)

        def write(raw):
            event = reader.decode(raw)
            events.append(event)
            if event["type"] == "ready":
                self.rows.append(self.packet(3, down))
            if event["type"] == "edge" and event["action"] == "down" and not live_voice.notification.called:
                stamp = time.monotonic()
                unrelated = (3, incomplete_notification(0x3c), stamp, CAPTURE_DETAILS)
                packet = (3, acl(down)[:-missing], stamp, CAPTURE_DETAILS)
                self.rows.extend((unrelated, packet, packet, self.packet(3, down)))
            if event.get("stage") == "ordinary_input" and event["phase"] == "failed":
                self.assertFalse(live_voice.stop.called)
                voice_rows.append((0x53, b"test", time.monotonic()))
            if event["type"] == "edge" and event["action"] == "up":
                inbox.append(commands.encode("stop"))

        def poll_voice():
            pending = voice_rows[:]
            voice_rows.clear()
            return pending

        self.device.classic_input_model = model
        self.device.open = self.device.close_voice = AsyncMock()
        self.device.close = Mock()
        self.device.poll_voice = poll_voice
        self.enterContext(patch.object(source, "live_input_attribute", new=AsyncMock(return_value=attribute)))
        self.enterContext(patch.multiple(worker, SelectedDevice=Mock(return_value=self.device),
                                         inspect_peer=Mock(), verify_peer=Mock(),
                                         _selected=Mock(return_value=True)))
        self.enterContext(patch("ovb_rc003.chromecast_voice_receiver.VoiceReceiver", return_value=live_voice))
        pipe = NS(read=lambda: inbox.popleft() if inbox else None, write=write)
        self.assertEqual(await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 3), 0)

        lifecycle = []
        for event in events:
            if event["type"] == "edge":
                lifecycle.append(event["action"])
            elif event.get("stage") == "ordinary_input":
                lifecycle.append(event["phase"])
        self.assertEqual(lifecycle, ["down", "cancel", "failed", "done", "down", "up"])
        failed = next(event for event in events if event.get("phase") == "failed")
        self.assertEqual(failed["reason"], "input_payload_unavailable")
        self.assertEqual((failed["acl_declared_length"], failed["acl_actual_length"]), (7 + missing, 7))
        self.assertEqual(failed["att_missing_length"], missing)
        self.assertEqual((events[-1]["type"], events[-1]["reason"]), ("stopped", "stopped"))
        live_voice.notification.assert_called_once()
        live_voice.close.assert_awaited_once()

    async def test_full_summary_writes_do_not_interrupt_two_hold_or_toggle_rounds(self):
        from ovb_rc003.chromecast_pipe_windows import PipeFull
        from ovb_rc003.chromecast_voice import GET_CAPABILITIES
        from tests.test_chromecast_voice import CAPS, RELEASE, SOFTWARE, STOP

        self.device.open = self.device.close_voice = AsyncMock()
        self.device.close = Mock()
        self.device.open_voice = AsyncMock()
        self.device.voice_attributes = {0x53: "audio", 0x56: "control"}
        self.enterContext(patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)))
        self.enterContext(patch.multiple(worker, SelectedDevice=Mock(return_value=self.device),
                                         inspect_peer=Mock(), verify_peer=Mock(),
                                         _selected=Mock(return_value=True)))
        for mode in ("hold", "toggle"):
            with self.subTest(mode=mode):
                identity = SessionIdentity.create(ENTITY)
                commands, reader = Channel(identity, commands=True), Channel(identity, commands=False)
                inbox = deque([commands.encode("start", mode="run", voice=True)])
                notifications, received, dropped, dropped_logs = [], [], [], []

                def notify(value, attribute=0x56):
                    notifications.append((attribute, value, time.monotonic()))

                async def write_voice(command):
                    notify(CAPS if command == GET_CAPABILITIES else SOFTWARE if command == b"\x0c\x00" else STOP)

                def poll_voice():
                    rows = notifications[:]
                    notifications.clear()
                    return rows

                def write(raw):
                    decoded = json.loads(raw)
                    record = decoded.get("record", {})
                    if record.get("kind") == "voice_round":
                        if record["layer"] == "receiver":
                            self.assertEqual([e["attempt"] for e in received if e.get("event") == "host_stop"],
                                             list(range(1, len(dropped) + 2)))
                            dropped.append(record["attempt"])
                        raise PipeFull("pipe_write_failed")
                    if decoded.get("event") == "lifecycle":
                        dropped_logs.append(decoded["data"].split("/", 1)[0])
                        raise PipeFull("pipe_write_failed")
                    event = reader.decode(raw)
                    received.append(event)
                    kind, attempt = event.get("event"), event.get("attempt")
                    if kind == "available" and event["data"] == "ready":
                        notify(bytes((4, 3, 2, 1)))
                    elif kind == "host_start":
                        inbox.append(commands.encode("voice_host", attempt=attempt, result="ready"))
                        if mode == "toggle":
                            notify(RELEASE)
                    elif kind == "state" and event["data"] == "recording":
                        notify(b"test", attribute=0x53)
                        notify(RELEASE if mode == "hold" else b"\x08")
                    elif kind == "host_stop":
                        inbox.append(commands.encode("voice_host", attempt=attempt, result="released"))
                    elif kind == "state" and event["data"] == "idle":
                        if attempt == 1:
                            notify(bytes((4, 3, 2, 2)))
                        else:
                            inbox.append(commands.encode("stop"))

                self.device.poll_voice, self.device.write_voice = poll_voice, write_voice
                pipe = NS(read=lambda: inbox.popleft() if inbox else None, write=write)
                with patch.object(worker.config, "load_config", return_value={"remote_recording_mode": mode}):
                    outcome = await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 5)
                self.assertEqual(outcome, 0)
                self.assertEqual(dropped, [1, 2])
                self.assertEqual(dropped_logs.count("stopping"), 2)
                self.assertEqual(dropped_logs.count("idle"), 2)
                self.assertEqual([e["attempt"] for e in received if e.get("event") == "audio"], [1, 2])
                self.assertEqual([e["attempt"] for e in received
                                  if e.get("event") == "state" and e["data"] == "idle"], [1, 2])
                self.assertEqual(received[-1]["type"], "stopped")

    async def test_captured_proof_is_read_before_slow_api_completion(self):
        probe = self.device.probe

        async def delayed_probe(marker):
            self.rows.append((3, incomplete_notification(0x29), time.monotonic(), CAPTURE_DETAILS))
            result = await probe(marker)
            await asyncio.sleep(1.1)
            self.assertTrue(self.tap.source.response)
            self.assertFalse(self.tap.source.ready)
            return result

        self.device.probe = delayed_probe
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)):
            await self.tap.start()
        self.assertTrue(self.tap.source.ready)
        self.assertEqual([kind for kind, _, _ in self.tap.poll()], ["hook_ready"])

    async def test_source_timeout_preserves_probe_and_terminal_reason(self):
        identity = SessionIdentity.create(ENTITY)
        commands = Channel(identity, commands=True)
        reader = Channel(identity, commands=False)
        inbox = deque([commands.encode("start", mode="run", recover=True)])
        events = []
        self.capture.start.side_effect = lambda: self.capture.observe({
            "kind": "capture", "operation": "enable", "result": 0, "attempt": 1, "owner_ref": "a" * 32,
        })
        self.capture.report_flow.side_effect = NativeCapture(identity.generation).report_flow

        async def probe_without_response(marker):
            self.rows.append(self.packet(4, b"\x06\x01\x00\xff\xff\x00\x28" + marker.bytes[::-1]))
            return True, 0

        self.device.probe = probe_without_response
        self.device.probe_status = 0
        self.device.open = self.device.close_voice = AsyncMock()
        self.device.close = Mock()
        self.enterContext(patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)))
        self.enterContext(patch.multiple(worker, SelectedDevice=Mock(return_value=self.device),
                                         inspect_peer=Mock(), verify_peer=Mock(),
                                         _selected=Mock(return_value=True)))
        self.enterContext(patch("ovb_rc003.chromecast_buttons._PROOF_SECONDS", .2))
        pipe = NS(read=lambda: inbox.popleft() if inbox else None,
                  write=lambda raw: events.append(reader.decode(raw)))
        self.assertEqual(await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 3), 0)

        records = [event["record"] for event in events if event["type"] == "evidence"]
        startup = [row["kind"] for row in records if row["kind"] in ("capture", "source_probe")]
        self.assertEqual(startup, ["capture", "source_probe", "source_probe"])
        self.assertEqual([row["state"] for row in records if row["kind"] == "source_probe"],
                         ["begin", "completed"])
        proof = next(row for row in records if row["kind"] == "source_state")
        self.assertEqual((proof["phase"], proof["reason"]), ("stop", "source_timeout"))
        self.assertTrue(proof["api_ok"])
        self.assertTrue(proof["request_seen"])
        self.assertFalse(proof["response_seen"])
        self.assertEqual((events[-1]["type"], events[-1]["reason"]), ("error", "source_timeout"))
        self.assertFalse(any(event["type"] in ("edge", "retry", "ready") for event in events))
        self.capture.stop.assert_called_once_with()
        self.capture.report_flow.assert_called_once()
        self.device.close.assert_called_once()
        self.assertEqual(sum(row["kind"] == "capture_flow" for row in records), 1)
        client = Client(identity.entity, mode="run", on_edge=Mock())
        client.identity = identity
        with tempfile.TemporaryDirectory() as folder, journal(Path(folder)) as (logger, _):
            with patch("ovb_rc003.chromecast_client.logging.getLogger", return_value=logger):
                for event in events:
                    if event["type"] == "evidence":
                        client._observe_evidence(event)
            _, manifest, files = exported(Path(folder))
            self.assertFalse(manifest["incomplete"])
            exported_records = [json.loads(line.split(" record=", 1)[1])
                                for line in files["app.log"].splitlines()
                                if "Chromecast evidence run=" in line]
            self.assertEqual(exported_records, records)

    async def test_old_release_retires_input_and_worker_accepts_fresh_key_after_neutral(self):
        identity = SessionIdentity.create(ENTITY)
        channel = Channel(identity, commands=True)
        commands = deque([channel.encode("start", mode="run", recover=True)])
        generations, downs, ups, retries = [], [], [], []
        def write(raw):
            nonlocal channel
            msg = json.loads(raw)
            if msg["type"] == "ready":
                generations.append(msg["generation"])
                codes = (3,) if len(generations) == 1 else (3, 0, 3, 0)
                self.rows.extend(self.packet(3, notification(code, 0x29)) for code in codes)
            elif msg["type"] == "edge" and msg["action"] == "down":
                downs.append(msg["generation"])
                if len(generations) == 1:
                    self.rows.append((3, acl(notification(0, 0x29), 0x31), time.monotonic() - 2))
            elif msg["type"] == "edge" and msg["action"] == "up":
                ups.append(msg["generation"])
                commands.append(channel.encode("stop"))
            elif msg["type"] == "retry":
                retries.append(msg["reason"])
                generation = SessionIdentity.create(ENTITY).generation
                commands.append(channel.encode("restart", next_generation=generation))
                channel = Channel(SessionIdentity(ENTITY, generation, identity.token), commands=True)
                commands.append(channel.encode("start", mode="run", recover=True))

        self.device.classic_input_model = source._A_MODEL
        self.device.open = self.device.close_voice = AsyncMock()
        self.device.close = Mock()
        self.enterContext(patch.object(source, "live_input_attribute", new=AsyncMock(return_value=0x29)))
        self.enterContext(patch.object(worker, "SelectedDevice", return_value=self.device))
        self.enterContext(patch.object(worker, "inspect_peer"))
        self.enterContext(patch.object(worker, "verify_peer"))
        self.enterContext(patch.object(worker, "_selected", return_value=True))
        pipe = NS(read=lambda: commands.popleft() if commands else None, write=write)
        self.assertEqual(await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 4), 0)
        self.assertEqual(retries, ["capture_lost"])
        self.assertEqual(len(set(generations)), 2)
        self.assertEqual(downs, generations)
        self.assertEqual(ups, generations[1:])

    async def test_stop_while_asleep_never_opens_capture(self):
        self.device._connection_status = lambda: 0
        self.device.voice_session.session_status = 0
        with patch.object(source, "live_input_attribute", new=AsyncMock(return_value=None)):
            task = asyncio.create_task(self.tap.start())
            await asyncio.sleep(.02)
            self.assertTrue(self.tap.waiting_for_link)
            self.tap.abort_start()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.capture.start.assert_not_called()
        self.assertTrue(self.tap.close())

    async def test_live_model_mismatch_stops_before_capture(self):
        with patch.object(source, "live_input_attribute", new=AsyncMock(
                side_effect=source.PipeError("input_identity_unconfirmed"))):
            with self.assertRaisesRegex(source.PipeError, "input_identity_unconfirmed"):
                await self.tap.start()
        self.capture.start.assert_not_called()

    async def test_no_refresh_while_voice_owns_resources(self):
        d = devices.SelectedDevice(ENTITY)
        d.classic_input_model, d._voice_open = source._A_MODEL, True
        d.device = Mock()
        with self.assertRaisesRegex(source.PipeError, "source_unconfirmed"):
            await d.reopen_classic_connection()
        d.device.close.assert_not_called()

    async def test_five_wakes_rebind_the_same_worker_without_legacy_input(self):
        initial = SessionIdentity.create(ENTITY)
        channel = Channel(initial, commands=True)
        commands = deque([channel.encode("start", mode="run", recover=True)])
        ready, waiting, closed, presses = [], [], [], []

        def write(raw):
            nonlocal channel
            msg = json.loads(raw)
            if msg["type"] == "ready":
                ready.append(msg["generation"])
                if len(ready) == 6:
                    commands.append(channel.encode("stop"))
            elif msg["type"] == "retry":
                fresh = SessionIdentity.create(ENTITY).generation
                commands.append(channel.encode("restart", next_generation=fresh))
                channel = Channel(SessionIdentity(ENTITY, fresh, initial.token), commands=True)
                commands.append(channel.encode("start", mode="run", recover=True))
            elif msg["type"] == "evidence" and msg["record"].get("stage") == "waiting_classic_wake":
                waiting.append(msg["generation"])
            elif msg["type"] == "edge" and msg["action"] == "down":
                presses.append(msg["generation"])

        device = NS(classic_input_model=source._A_MODEL, changed=asyncio.Event(), open=AsyncMock(),
                    close_voice=AsyncMock(), close=Mock(), _connection_status=lambda: 0)
        class Input:
            def __init__(self, device, identity, *, observation):
                self.generation = identity.generation
                self.waiting_for_link = True
                self.sent = False
            async def start(self):
                await asyncio.sleep(.07)
                self.waiting_for_link = False
            def poll(self):
                if self.sent:
                    raise source.PipeError("capture_lost")
                self.sent = True
                now = time.monotonic()
                return [("hook_ready", "", now), ("report", "0300000000000000", now),
                        ("report", "0000000000000000", now)]
            def source_alive(self):
                return True
            def abort_start(self):
                pass
            def close(self, **kw):
                closed.append(self.generation)
                return True

        self.enterContext(patch.object(source, "ChromecastClassicInput", Input))
        self.enterContext(patch.object(worker, "SelectedDevice", return_value=device))
        self.enterContext(patch.object(worker, "inspect_peer"))
        self.enterContext(patch.object(worker, "verify_peer"))
        self.enterContext(patch.object(worker, "_selected", return_value=True))
        configure = self.enterContext(patch.object(worker, "enable_sensitive_logging"))
        legacy = self.enterContext(patch.object(worker, "HidTap", side_effect=AssertionError("unexpected input")))
        pipe = NS(read=lambda: commands.popleft() if commands else None, write=write)
        self.assertEqual(await asyncio.wait_for(worker.receive(initial, NS(pid=1), pipe), 4), 0)
        self.assertEqual(len(set(ready)), 6)
        self.assertEqual(waiting, ready)
        self.assertEqual(closed, ready)
        self.assertEqual(presses, ready)
        configure.assert_called_once_with()
        legacy.assert_not_called()
