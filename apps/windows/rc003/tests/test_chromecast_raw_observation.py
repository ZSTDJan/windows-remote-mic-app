"""The A/B probe observes only the selected remote and never routes actions."""
import struct
import ctypes
import json
import logging
from pathlib import Path
import tempfile
import threading
import time
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ovb_rc003 import chromecast_raw_observation as probe, chromecast_runtime, raw_input_windows
from ovb_rc003 import log_export, logging_setup
from ovb_rc003.chromecast_buttons import ButtonEdge
from tests.test_raw_input_pure import _FakeRawInputUser32


B = r"\\?\hid#dev_vid&0218d1_pid&9450_rev&011b#selected-source"
OTHER_B = B.replace("selected-source", "other-source")
A = B.replace("0218d1", "0118d1").replace("011b", "0110")
KEY = "a" * 64


class RawObservationTests(unittest.TestCase):
    def setUp(self):
        self.callback = Mock()
        self.observer = probe.ChromecastRawInputObserver(KEY, Mock(), 7)
        self.observer.start_connection("verified-run")
        self.listener = raw_input_windows.RawInputButtonListener(self.callback)
        self.listener.set_button_observer(self.observer)
        self.resolve = Mock(side_effect=lambda path: KEY if path == B else "b" * 64)
        identity = patch.object(probe.remote_selection, "raw_path_key", self.resolve)
        identity.start()
        self.addCleanup(identity.stop)

    def send(self, path, body, *, packet_type=1, **fault):
        user32 = _FakeRawInputUser32(body, device_path=path, packet_type=packet_type, **fault)
        self.listener._handle_raw_input(1, _user32=user32)

    def discover(self, entries):
        def enumerate_paths(*, diagnostic, matches, on_collection):
            for path, usage in entries:
                if matches(path):
                    on_collection(path, usage)
            diagnostic["reason"] = "enumerated"

        return patch.object(probe.raw_input_windows, "enumerate_matching_device_paths",
                            side_effect=enumerate_paths)

    def test_selected_keyboard_edges_are_recorded_without_dispatch(self):
        for path in (A, OTHER_B, r"\\?\hid#ordinary-keyboard", B):
            for flags, message in ((0, 0x100), (1, 0x101)):
                self.send(path, struct.pack("<HHHHII", 0x48, flags, 0, 0x26, message, 0))
        self.assertEqual([(row["vkey"], row["edge"]) for row in self.observer.recent],
                         [(0x26, "down"), (0x26, "up")])
        self.assertEqual([call.args for call in self.resolve.call_args_list], [(A,), (OTHER_B,), (B,)])
        self.callback.assert_not_called()

    def test_reenum_preserves_same_interface_but_replacement_cancels_held_backup_key(self):
        services = SimpleNamespace(selected_key=lambda: KEY, route_edge=Mock(), set_input_state=Mock(),
                                   observe_input_fault=Mock())
        runtime = chromecast_runtime.ChromecastRuntime(services)
        runtime._allow_raw = True
        runtime.client = SimpleNamespace(identity=SimpleNamespace(entity=KEY, generation="verified-run"))
        self.observer.on_private_report = runtime.raw_button_report
        self.resolve.side_effect = lambda path: KEY if path in (B, OTHER_B) else "b" * 64
        runtime.ordinary_input_changed(False)

        def register(path):
            with self.discover([(path, (0xff12, 1))]):
                collections, enumeration = self.observer.discover()
            self.observer.registered("device_change", collections, enumeration, {(0xff12, 1)},
                                     registration="unchanged")

        down = struct.pack("<II", 3, 1) + bytes.fromhex("024200")
        up = struct.pack("<II", 3, 1) + bytes.fromhex("020000")
        register(B)
        self.send(B, down, packet_type=2)
        register(B)
        self.send(B, up, packet_type=2)
        self.send(B, down, packet_type=2)
        self.send(B, up, packet_type=2, written_result=0)
        self.send(B, up, packet_type=2)
        self.send(B, down, packet_type=2)
        register(OTHER_B)
        self.send(OTHER_B, up, packet_type=2)
        self.send(OTHER_B, down, packet_type=2)
        self.send(OTHER_B, up, packet_type=2)
        self.assertEqual([call.args[0].action for call in services.route_edge.call_args_list],
                         ["down", "up", "down", "cancel", "down", "cancel", "down", "up"])

    def test_same_revision_matches_both_windows_path_prefixes(self):
        self.assertEqual(probe.classic_model(B), "b")
        self.assertEqual(probe.classic_model(B.replace("#dev_vid", "#vid")), "b")
        self.assertIsNone(probe.classic_model(B.replace("011b", "011bb")))
        self.assertEqual(probe.classic_model(A), "a")

    def test_switch_between_two_connected_devices_and_recheck_identity_on_reconnect(self):
        body = struct.pack("<II", 3, 1) + bytes.fromhex("024200")
        self.send(A, body, packet_type=2)
        self.send(B, body, packet_type=2)
        self.assertEqual([row["model"] for row in self.observer.recent], ["b"])
        selected_a = probe.ChromecastRawInputObserver("b" * 64, Mock(), 8)
        selected_a.start_connection("a-run")
        self.listener.set_button_observer(selected_a)
        # A matches the new selected identity. This B remains attached
        # under its previous owner, so no B samples follow the selection.
        self.send(B, body, packet_type=2)
        self.send(A, body, packet_type=2)
        self.assertEqual([row["model"] for row in selected_a.recent], ["a"])
        self.resolve.side_effect = lambda path: "c" * 64
        with patch.object(probe.raw_input_windows, "enumerate_matching_device_paths",
                          side_effect=lambda **kw: kw["on_collection"](A, (1, 5))):
            selected_a.discover()
        self.send(A, body, packet_type=2)
        self.assertEqual(selected_a.total, 1)

    def test_selected_hid_reports_and_bad_packet_are_observed_without_breaking_tracker(self):
        body = struct.pack("<II", 3, 2) + bytes.fromhex("024200020000")
        with patch.object(self.listener, "_reject_physical_keyboard_tracking") as lost:
            self.send(B, body, packet_type=2)
            self.send(B, body, packet_type=2, written_result=0)
            self.send(OTHER_B, body, packet_type=2)
        self.assertEqual([row["kind"] for row in self.observer.recent],
                         ["hid", "hid", "packet_truncated"])
        self.assertEqual([row["report"] for row in list(self.observer.recent)[:2]], ["024200", "020000"])
        lost.assert_not_called()
        self.callback.assert_not_called()

    def test_fault_includes_recent_reports_and_keeps_next_edge_even_when_sampled(self):
        with patch.object(self.observer, "_log") as log:
            for _ in range(40):
                self.observer.record((1, "b"), "hid", run="verified-run", report="024200")
            self.assertEqual(len(self.observer.recent), 32)
            self.observer.snapshot("receiver_fault", "verified-run")
            self.observer.record((1, "b"), "hid", run="verified-run", report="020000")
            recent = [call.kwargs for call in log.call_args_list if call.args == ("recent",)]
            self.assertEqual([row["sample"] for row in recent], list(range(33, 41)))
            self.assertTrue(all(row["receiver_run"] == "verified-run" for row in recent))
            self.assertEqual(log.call_args.kwargs["report"], "020000")
            self.assertEqual(log.call_args.kwargs["receiver_run"], "verified-run")

    def test_reconnect_does_not_reuse_an_old_release_or_samples_before_ready(self):
        down = struct.pack("<II", 3, 1) + bytes.fromhex("024200")
        up = struct.pack("<II", 3, 1) + bytes.fromhex("020000")
        self.send(B, down, packet_type=2)
        self.send(B, up, packet_type=2)
        with patch.object(self.observer, "_log") as log:
            self.observer.snapshot("receiver_fault", "verified-run", end_connection=True)
            self.send(B, up, packet_type=2)
            self.observer.snapshot("receiver_fault", "before-ready")
            self.listener.start_button_observation("second-run")
            self.send(B, down, packet_type=2)
            self.listener.start_button_observation("second-run")
            self.observer.snapshot("receiver_fault", "verified-run", end_connection=True)
            self.observer.snapshot("receiver_fault", "second-run")
        summaries = [call.kwargs for call in log.call_args_list if call.args == ("receiver_fault",)]
        self.assertEqual([(r["connection_confirmed"], r["down"], r["up"]) for r in summaries], [
            (True, 1, 1), (False, 0, 1), (False, 0, 0), (True, 1, 0),
        ])
        new_samples = [call.kwargs for call in log.call_args_list
                       if call.args == ("recent",) and call.kwargs["receiver_run"] == "second-run"]
        self.assertEqual([r["edge"] for r in new_samples], ["down"])
        unbound = [call.kwargs for call in log.call_args_list
                   if call.args == ("sample",) and call.kwargs["receiver_run"] is None]
        self.assertEqual([r["edge"] for r in unbound], ["up"])

    def test_report_already_being_read_cannot_move_to_a_new_connection(self):
        original_collection = self.observer.collection

        def reconnect_during_read(path):
            self.listener.start_button_observation("second-run")
            return original_collection(path)

        with patch.object(self.observer, "collection", side_effect=reconnect_during_read):
            self.send(B, struct.pack("<II", 3, 1) + bytes.fromhex("020000"), packet_type=2)
        self.assertEqual(self.observer.receiver_run, "second-run")
        self.assertEqual(self.observer.total, 0)

    def test_hardware_message_time_rejects_earlier_equal_and_wrapped_old_packets(self):
        report = struct.pack("<II", 3, 1) + bytes.fromhex("020000")
        for boundary, message_time in ((100, 99), (100, 100), (2, 0xfffffffe)):
            with self.subTest(boundary=boundary, message_time=message_time):
                self.observer.start_connection(str(boundary))
                self.listener._observation_boundary_time = boundary
                self.listener._message_time = message_time
                self.send(B, report, packet_type=2)
                self.assertEqual(self.observer.up, 0)
                self.assertEqual(self.observer.recent[-1]["kind"], "connection_boundary_packet")
        self.listener._message_time = 3
        self.send(B, report, packet_type=2)
        self.assertEqual(self.observer.up, 1)

    def test_failed_connection_message_preserves_old_summary_and_removes_attribution(self):
        self.observer.record((1, "b"), "hid", run="verified-run", edge="down")
        self.listener._thread = Mock()
        self.listener._thread.is_alive.return_value = True
        self.listener._hwnd = 10
        with patch.object(self.listener, "_post_window_message", return_value=False), patch.object(
            self.observer, "_log",
        ) as log:
            self.listener.start_button_observation("second-run")
        self.assertIsNone(self.observer.receiver_run)
        self.assertFalse(self.listener._observation_commands)
        old, = [c.kwargs for c in log.call_args_list if c.args == ("connection_ended",)]
        self.assertEqual((old["receiver_run"], old["down"]), ("verified-run", 1))

    def test_status_distinguishes_identity_and_missing_registration(self):
        with self.discover([(B, (1, 5)), (OTHER_B, (1, 6))]), patch.object(
            raw_input_windows, "_register_raw_input", return_value=False,
        ):
            self.listener._sync_button_observation("registered", Mock())
        coverage = self.observer.coverage
        self.assertEqual((coverage["selected_collections"], coverage["covered_collections"]), (1, 0))
        self.assertEqual(coverage["registration"], "batch_failed")

    def test_all_five_selected_collections_register_in_one_batch(self):
        usages = [(1, 6), (1, 5), (1, 0x80), (0x0c, 1), (0xff12, 1)]
        entries = [(B + str(index), usage) for index, usage in enumerate(usages)]
        self.resolve.side_effect = lambda path: KEY if path.startswith(B) else "b" * 64
        self.listener._hwnd = 10
        user32 = Mock()
        with self.discover(entries + [(OTHER_B, (0xff99, 1))]), patch.object(
            raw_input_windows, "_register_raw_input", return_value=True,
        ) as register:
            self.listener._sync_button_observation("registered", user32)
            self.listener._sync_button_observation("receiver_ready", user32)
            register.assert_called_once_with(user32, [
                (page, usage, 0x2100, 10) for page, usage in sorted(usages[1:])
            ])
        coverage = self.observer.coverage
        self.assertEqual((coverage["selected_collections"], coverage["covered_collections"]), (5, 5))
        self.assertEqual(coverage["registration"], "unchanged")

    def test_receiver_ready_replaces_old_registration_and_reports_unknown_usage(self):
        user32 = Mock()
        self.listener._hwnd = 10
        self.listener._observed_usages = {(1, 5)}
        entries = [(B, (0xff12, 1)), (B + "-unknown", None)]
        self.resolve.side_effect = lambda _path: KEY
        with self.discover(entries), patch.object(raw_input_windows.ctypes, "windll",
                                                  SimpleNamespace(user32=user32)), patch.object(
            raw_input_windows, "_register_raw_input", side_effect=[False, True, True],
        ) as register:
            message = raw_input_windows._WM_REFRESH_BUTTON_OBSERVATION
            self.listener._wndproc(10, message, 0, 0)
            self.assertEqual(self.listener._observed_usages, {(1, 5)})
            self.listener._wndproc(10, message, 0, 0)
            self.assertEqual(self.listener._observed_usages, {(1, 5), (0xff12, 1)})
            coverage = self.observer.coverage
            self.assertEqual((coverage["selected_collections"], coverage["covered_collections"],
                              coverage["unknown_collections"]), (2, 1, 1))
            entries.pop()
            self.listener._wndproc(10, message, 0, 0)
            self.assertEqual(register.call_args.args, (user32, [(0xff12, 1, 0x2100, 10), (1, 5, 1, None)]))
        self.assertEqual(self.listener._observed_usages, {(0xff12, 1)})

    def test_unrecognized_selected_hid_payload_is_counted_without_logging_bytes(self):
        self.send(B, struct.pack("<II", 3, 1) + bytes.fromhex("800102"), packet_type=2)
        row, = self.observer.recent
        self.assertEqual((row["kind"], row["report_size"]), ("hid_unrecognized", 3))
        self.assertNotIn("report", row)
        with patch.object(self.observer, "_log") as log:
            self.observer.snapshot("receiver_fault", "verified-run")
        self.assertEqual(log.call_args_list[0].kwargs["unrecognized"], 1)

    def test_unknown_keyboard_release_does_not_count_as_a_known_release(self):
        self.send(B, struct.pack("<HHHHII", 0x76, 1, 0, 0x87, 0x101, 0))
        row, = self.observer.recent
        self.assertEqual((row["kind"], row["observed_edge"]), ("keyboard_other", "up"))
        self.assertEqual((self.observer.up, self.observer.unrecognized), (0, 1))

    def test_identity_failure_supplies_no_device_samples(self):
        self.resolve.side_effect = OSError("private device path")
        self.send(B, struct.pack("<HHHHII", 0x48, 0, 0, 0x26, 0x100, 0))
        self.assertEqual(self.observer.identity_failures, 1)
        self.assertEqual(self.observer.total, 0)

    def test_ordinary_input_pause_reports_the_current_receiver_run(self):
        services = Mock()
        runtime = chromecast_runtime.ChromecastRuntime(services)
        runtime.client = SimpleNamespace(identity=SimpleNamespace(generation="0123456789abcdef"))
        runtime.ordinary_input_changed(True)
        services.observe_input_fault.assert_not_called()
        runtime.ordinary_input_changed(False)
        services.observe_input_fault.assert_called_once_with("0123456789abcdef")

    def test_connection_ready_and_disconnect_pass_the_receiver_generation(self):
        services = Mock()
        runtime = chromecast_runtime.ChromecastRuntime(services)
        runtime.client = SimpleNamespace(identity=SimpleNamespace(generation="ready-connection"),
                                         reason="capture_lost")
        runtime.receiver_ready()
        services.resume_input.assert_called_once_with("ready-connection")
        runtime.cancel_input()
        services.observe_input_fault.assert_called_once_with("ready-connection", end_connection=True)


@unittest.skipUnless(hasattr(ctypes, "WINFUNCTYPE"), "requires a real Windows message window")
class NativeObservationExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.logger = logging.Logger("raw-observation-test", logging.INFO)
        handler = logging_setup.EvidenceFileHandler(
            self.root / "logs" / "app.log", asynchronous=True, maxBytes=1024 * 1024, backupCount=1,
            encoding="utf-8")
        self.logger.addHandler(handler)
        self.addCleanup(handler.close)
        self.listener = None
        self.addCleanup(self.stop_listener)
        self.entries = [(A, (1, 5)), (B, (0xff12, 1))]
        enumerate_patch = patch.object(probe.raw_input_windows, "enumerate_matching_device_paths",
                                       side_effect=self.enumerate_paths)
        resolve_patch = patch.object(probe.remote_selection, "raw_path_key",
                                     side_effect=lambda path: "b" * 64 if path == A else KEY)
        enumerate_patch.start()
        resolve_patch.start()
        self.addCleanup(enumerate_patch.stop)
        self.addCleanup(resolve_patch.stop)

    def enumerate_paths(self, *, diagnostic, matches, on_collection):
        for path, usage in self.entries:
            if matches(path):
                on_collection(path, usage)
        diagnostic["reason"] = "enumerated"

    def wait(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate():
            self.assertLess(time.monotonic(), deadline, "native observation did not finish")
            time.sleep(.005)

    def start_listener(self, run, *, key=KEY, callback=None):
        self.mapping = Mock()
        listener = raw_input_windows.RawInputButtonListener(self.mapping)
        observer = probe.ChromecastRawInputObserver(key, self.logger, id(listener),
                                                   on_private_report=callback)
        listener.set_button_observer(observer)
        listener.start_button_observation(run)
        self.listener = listener
        self.observer = observer
        listener.start(None)
        self.wait(lambda: observer.coverage["enumeration"] == "enumerated")

    def stop_listener(self):
        if self.listener is not None:
            self.listener.stop()
            self.listener = None

    def send(self, value, *, path=B):
        body = struct.pack("<II", len(value), 1) + value
        self.listener._handle_raw_input(1, _user32=_FakeRawInputUser32(body, device_path=path, packet_type=2))

    def export(self, name="evidence.zip"):
        destination = self.root / name
        result = log_export.export_logs(destination, root=self.root)
        self.assertEqual(result.outcome, "exported")
        with zipfile.ZipFile(destination) as archive:
            self.assertIsNone(archive.testzip())
            manifest = json.loads(archive.read("export-info.json"))
            records = [json.loads(line.split("Diagnostic: ", 1)[1])
                       for line in archive.read("app.log").decode().splitlines() if "Diagnostic: " in line]
        return records, manifest

    def test_queued_old_release_never_enters_new_connection_or_arms_alternate_input(self):
        services = SimpleNamespace(selected_key=lambda: KEY, route_edge=Mock(), set_input_state=Mock(),
                                   observe_input_fault=Mock())
        runtime = chromecast_runtime.ChromecastRuntime(services)
        runtime._allow_raw = True
        runtime.client = SimpleNamespace(identity=SimpleNamespace(entity=KEY, generation="new-run"))
        # The preceding press was interrupted. Only a release from this run may rearm it.
        runtime.on_edge(ButtonEdge(KEY, "new-run", time.monotonic(), "up", "cancel"))
        services.route_edge.reset_mock()
        runtime.ordinary_input_changed(False)
        self.start_listener("old-run", callback=runtime.raw_button_report)
        entered, release, processed = threading.Event(), threading.Event(), threading.Event()
        discover = self.observer.discover
        read = self.listener._handle_raw_input

        def hold_window():
            entered.set()
            self.assertTrue(release.wait(3))
            return discover()

        def old_packet(_lparam):
            body = struct.pack("<II", 3, 1) + bytes.fromhex("020000")
            read(1, _user32=_FakeRawInputUser32(body, device_path=B, packet_type=2))
            processed.set()

        try:
            with patch.object(self.observer, "discover", side_effect=hold_window), patch.object(
                self.listener, "_handle_raw_input", side_effect=old_packet,
            ):
                self.listener.refresh_button_observation()
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.listener._post_window_message(raw_input_windows._WM_INPUT))
                self.listener.report_button_observation("receiver_fault", "old-run", end_connection=True)
                self.listener.start_button_observation("new-run")
                release.set()
                self.assertTrue(processed.wait(2))
                self.wait(lambda: self.observer.receiver_run == "new-run")
            self.send(bytes.fromhex("024200"))
            records, manifest = self.export()
        finally:
            release.set()
        summary, = [r for r in records if r["stage"] == "export" and r["receiver_run"] == "new-run"]
        self.assertEqual((summary["down"], summary["up"]), (1, 0))
        self.assertFalse(runtime._raw_neutral)
        services.route_edge.assert_not_called()
        self.assertEqual(manifest["raw_input_snapshot"]["state"], "captured")
        self.assertFalse(any(r.get("edge") == "up" and r["receiver_run"] == "new-run" for r in records))

    def test_unassigned_and_live_export_keep_totals_and_sample_omissions(self):
        self.start_listener(None)
        for n in range(25):
            self.send(bytes.fromhex("024200" if n % 2 == 0 else "020000"))
        self.listener.report_button_observation("receiver_fault", "not-ready", end_connection=True)
        self.listener.start_button_observation("ready-run")
        self.wait(lambda: self.observer.receiver_run == "ready-run")
        for n in range(25):
            self.send(bytes.fromhex("024200" if n % 2 == 0 else "020000"))
        records, manifest = self.export()
        unassigned, = [r for r in records if r["stage"] == "receiver_fault"]
        active, = [r for r in records if r["stage"] == "export"]
        for summary in (unassigned, active):
            self.assertEqual((summary["total"], summary["down"], summary["up"]), (25, 13, 12))
            self.assertGreater(summary["omitted"], 0)
        self.assertIsNone(unassigned["receiver_run"])
        self.assertFalse(unassigned["connection_confirmed"])
        self.assertEqual(active["receiver_run"], "ready-run")
        self.assertTrue(active["connection_confirmed"])
        self.assertTrue(manifest["application_log_flushed"])

    def test_device_switch_and_service_restart_keep_separate_exported_runs(self):
        self.start_listener("a-run", key="b" * 64)
        self.send(bytes.fromhex("020000"))
        self.send(bytes([3]) + bytes(7), path=A)
        self.send(bytes(8), path=A)
        self.stop_listener()
        self.start_listener("b-old")
        self.send(bytes.fromhex("024200"))
        self.send(bytes.fromhex("020000"))
        self.stop_listener()
        self.start_listener("b-new")
        self.send(bytes(8), path=A)
        self.send(bytes.fromhex("024200"))
        records, _ = self.export()
        for run, stage, expected in (("a-run", "listener_stopped", (1, 1)),
                                     ("b-old", "listener_stopped", (1, 1)), ("b-new", "export", (1, 0))):
            summary, = [r for r in records if r["stage"] == stage and r["receiver_run"] == run]
            self.assertEqual((summary["down"], summary["up"]), expected)
        self.mapping.assert_not_called()

    def test_export_timeout_is_reported_and_does_not_stop_the_listener(self):
        self.start_listener("ready-run")
        entered, release = threading.Event(), threading.Event()
        discover = self.observer.discover

        def hold_window():
            entered.set()
            self.assertTrue(release.wait(3))
            return discover()

        try:
            with patch.object(self.observer, "discover", side_effect=hold_window):
                self.listener.refresh_button_observation()
                self.assertTrue(entered.wait(2))
                with patch.object(raw_input_windows, "_OBSERVATION_SNAPSHOT_TIMEOUT_SECONDS", .02):
                    _, manifest = self.export("partial.zip")
                self.assertTrue(manifest["incomplete"])
                self.assertEqual(manifest["raw_input_snapshot"]["state"], "incomplete")
                self.assertTrue(self.listener.is_running)
        finally:
            release.set()
        _, manifest = self.export("complete.zip")
        self.assertEqual(manifest["raw_input_snapshot"]["state"], "captured")
