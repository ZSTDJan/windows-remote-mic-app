from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import Mock, patch

from ovb_rc003 import bridge_runtime_status, chromecast_quarbor_input, chromecast_runtime, remote_selection
from ovb_rc003.app import RC003App
from ovb_rc003.chromecast_buttons import ButtonEdge
from ovb_rc003.chromecast_raw_observation import _hid_key_report
from tests.test_quarbor_input import DevicePipe, info


class AlternateRawInputTests(unittest.TestCase):
    def setUp(self):
        self.services = SimpleNamespace(selected_key=lambda: "selected", route_edge=Mock(),
                                        set_input_state=Mock(), observe_input_fault=Mock())
        self.runtime = chromecast_runtime.ChromecastRuntime(self.services)
        self.runtime.client = SimpleNamespace(identity=SimpleNamespace(entity="selected", generation="current"))
        self.runtime._allow_raw = True

    def test_private_reports_take_over_only_after_loss_then_finish_release_on_primary_recovery(self):
        now = time.monotonic()
        down = b"\x03" + bytes(7)
        self.runtime.raw_button_report("current", down, now)
        self.services.route_edge.assert_not_called()
        self.runtime.ordinary_input_changed(False)
        self.runtime.raw_button_report("old", bytes(8), now)
        self.runtime.raw_button_report("current", down, now)
        self.services.route_edge.assert_not_called()
        self.runtime.raw_button_report("current", bytes(8), now)
        self.runtime.raw_button_report("current", down, now)
        self.runtime.on_edge(ButtonEdge("selected", "current", now, "up", "down"))
        self.runtime.ordinary_input_changed(True)
        self.runtime.raw_button_report("current", bytes(8), now)
        self.assertEqual([call.args[0].action for call in self.services.route_edge.call_args_list],
                         ["down", "up"])

    def test_first_fresh_press_after_loss_is_delivered_and_old_primary_press_is_ignored(self):
        now = time.monotonic()
        down, up = b"\x03" + bytes(7), bytes(8)
        self.runtime.on_edge(ButtonEdge("selected", "current", now - 2, "up", "down"))
        self.runtime.on_edge(ButtonEdge("selected", "current", now - 1, "up", "up"))
        self.services.route_edge.reset_mock()
        self.runtime.ordinary_input_changed(False)
        for report, stamp in ((down, now - 2), (up, now - 1), (down, now), (up, now + .1)):
            self.runtime.raw_button_report("current", report, stamp)
        self.assertEqual([call.args[0].action for call in self.services.route_edge.call_args_list],
                         ["down", "up"])

    def test_first_complete_backup_press_is_reported_in_runtime_status(self):
        app = RC003App.__new__(RC003App)
        app._runtime_status_lock = threading.RLock()
        app._remote_profile = remote_selection.CHROMECAST_PROFILE
        app._runtime_raw_input_state = "chromecast_ready"
        app._runtime_hid_tap_state = "ready"
        app._runtime_voice_key_physicalizer_state = "not_used"
        app._runtime_connection_state = bridge_runtime_status.BridgeConnectionState.CONNECTED
        app._runtime_complete_button_received = False
        app._runtime_button_presses = set()
        app._publish_runtime_status = Mock()
        self.services.set_input_state.side_effect = app._set_runtime_input_state

        def observe(edge):
            if edge.action in ("down", "up"):
                app._observe_complete_button(edge.button, edge.action == "down", "chromecast_raw")

        self.services.route_edge.side_effect = observe
        self.runtime.ordinary_input_changed(False)
        now = time.monotonic()
        self.runtime.raw_button_report("current", bytes(8), now)
        self.runtime.raw_button_report("old", b"\x03" + bytes(7), now)
        self.runtime.raw_button_report("current", b"\x03" + bytes(7), now)
        self.assertFalse(app._runtime_complete_button_received)
        self.runtime.raw_button_report("current", bytes(8), now + .1)
        self.assertTrue(app._runtime_complete_button_received)

    def test_primary_can_resume_if_backup_has_not_released_by_next_press(self):
        now = time.monotonic()
        self.runtime.ordinary_input_changed(False)
        self.runtime.raw_button_report("current", b"\x03" + bytes(7), now)
        self.runtime.ordinary_input_changed(True)
        self.runtime.on_edge(ButtonEdge("selected", "current", now + .1, "down", "down"))
        self.runtime.raw_button_report("current", bytes(8), now + .2)
        self.runtime.on_edge(ButtonEdge("selected", "current", now + .3, "down", "up"))
        self.assertEqual([(call.args[0].button, call.args[0].action)
                          for call in self.services.route_edge.call_args_list],
                         [("up", "down"), ("up", "cancel"), ("down", "down"), ("down", "up")])

    def test_disappearing_collection_cancels_and_requires_fresh_neutral(self):
        now = time.monotonic()
        down = b"\x03" + bytes(7)
        self.runtime.ordinary_input_changed(False)
        for value in (bytes(8), down, None, down, bytes(8), down, bytes(8)):
            self.runtime.raw_button_report("current", value, now)
        self.assertEqual([call.args[0].action for call in self.services.route_edge.call_args_list],
                         ["down", "cancel", "down", "up"])


class AlternateDriverTests(unittest.TestCase):
    def test_selected_driver_reopens_a_broken_pipe_without_replaying_the_held_key(self):
        reopened = threading.Event()
        reader = chromecast_quarbor_input.ChromecastQuarborInput("SELECTED", lambda value: value)

        def physical(sequence, key):
            raw = bytes((key,)) + bytes(7)
            return {22: bytes((8, sequence, 26, len(raw))) + raw}

        class FailingPipe(DevicePipe):
            def close(self):
                pass

            def message(self, limit, deadline=None):
                try:
                    return super().message(limit, deadline)
                except StopIteration:
                    raise OSError("pipe closed") from None

        class ReopenedPipe(FailingPipe):
            def message(self, limit, deadline=None):
                try:
                    return super().message(limit, deadline)
                except OSError:
                    reopened.set()
                    reader._stop.wait(4)
                    raise InterruptedError() from None

        def pipe(kind, reports):
            return kind([{20: b"\x08\x02\x10\x78"}, info(b"SELECTED"), *reports])

        old = pipe(FailingPipe, [physical(1, 3)])
        new = pipe(ReopenedPipe, [physical(1, 3), physical(2, 0), physical(3, 3), physical(4, 0)])
        with patch.object(chromecast_quarbor_input, "_Pipe", side_effect=[old, new]) as opened:
            try:
                reader.start()
                self.assertTrue(reopened.wait(3))
                rows = reader.poll()
                self.assertEqual([kind for kind, _, _ in rows],
                                 ["input_payload_unavailable", "report", "report", "report"])
                self.assertEqual([value[:2] for kind, value, _ in rows if kind == "report"], ["00", "03", "00"])
                self.assertEqual([call.args[0] for call in opened.call_args_list], ["SELECTED", "SELECTED"])
            finally:
                self.assertTrue(reader.close())

    def test_selected_driver_reports_and_sequence_gap(self):
        def physical(sequence, key):
            raw = key.to_bytes(2, "little")
            return {22: bytes((8, sequence, 26, len(raw))) + raw}

        delivered = threading.Event()
        reader = chromecast_quarbor_input.ChromecastQuarborInput("SELECTED", lambda report: _hid_key_report("b", report))

        class BlockingPipe(DevicePipe):
            def close(self):
                pass

            def message(self, limit, deadline=None):
                try:
                    return super().message(limit, deadline)
                except StopIteration:
                    delivered.set()
                    reader._stop.wait(5)
                    raise InterruptedError()

        messages = [{20: b"\x08\x02\x10\x78"}, info(b"SELECTED"), physical(1, 0x42),
                    physical(3, 0xe9), physical(4, 0), physical(5, 0x224), physical(6, 0)]
        pipe = BlockingPipe(messages)
        with patch.object(chromecast_quarbor_input, "_Pipe", return_value=pipe):
            try:
                self.assertTrue(reader.start())
                self.assertTrue(delivered.wait(2))
                rows = reader.poll()
                self.assertEqual([kind for kind, _, _ in rows],
                                 ["report", "input_payload_unavailable", "report", "report", "report"])
                self.assertEqual([item[:2] for kind, item, _ in rows if kind == "report"],
                                 ["03", "00", "0b", "00"])
            finally:
                self.assertTrue(reader.close())
        self.assertEqual(len(pipe.writes), 1)
