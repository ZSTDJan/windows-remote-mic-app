import struct
import unittest
from unittest.mock import Mock

from ovb_rc003 import quarbor_input_windows as receiver
from ovb_rc003.button_gesture import ButtonGestureDispatcher, ButtonTrigger


class DevicePipe:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.writes = []

    def message(self, limit, deadline=None):
        return next(self.messages)

    def transfer(self, data, deadline, *, write):
        if not write:
            raise AssertionError("expected query")
        self.writes.append(data)
        return len(data)


def info(instance):
    name = b"QuarborUniversalKeyboardDriver"
    return {1: 1, 21: bytes((10, len(name))) + name + bytes((26, len(instance))) + instance}


def physical(seq, usage, timestamp=0):
    payload = struct.pack("<3H", usage, 0, 0)
    return {22: bytes((8, seq, 17)) + struct.pack("<Q", timestamp)
            + bytes((26, len(payload))) + payload}


class RemoteInputTest(unittest.TestCase):
    def test_only_selected_instance_can_supply_reports(self):
        events = []
        reader = receiver.QuarborReceiver("key", lambda *args: events.append(args),
                                         lambda *args: events.append(args))
        pipe = DevicePipe([{20: b"\x08\x02\x10\x78"}, info(b"OTHER")])
        with self.assertRaises(ValueError):
            reader._listen(pipe, "SELECTED")
        self.assertEqual(events, [])
        self.assertEqual(len(pipe.writes), 1)

    def test_gap_cancels_pressed_key_and_waits_for_neutral(self):
        events, states = [], []
        def record(_id, value):
            events.append(struct.unpack("<3H", value)[0])
            if len(events) == 3:
                reader._stop.set()
        reader = receiver.QuarborReceiver("key", record, lambda s, _: states.append(s))
        pipe = DevicePipe([{20: b"\x08\x02\x10\x78"}, info(b"selected"),
                           physical(1, 0xf1), physical(3, 0x80), physical(4, 0), physical(5, 0x52)])
        reader._listen(pipe, "SELECTED")
        self.assertEqual(states, ["ready", "recovering", "ready"])
        self.assertEqual(events, [0xf1, 0, 0x52])
        self.assertEqual(len(pipe.writes), 1)

    def test_wire_and_snapshot_validation(self):
        for invalid in (b"\x00\x01", b"\x0a\x10x", b"\x08\x80", b"\x08\x01\x08\x02"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                receiver._fields(invalid)
        expected = struct.pack("<3H", 0xf1, 0x80, 0)
        for report in (expected, b"\x01"+expected, b"\x01\0\0"+expected,
                       bytes([0, 0, 0xf1, 0x80, 0, 0, 0, 0])):
            self.assertEqual(receiver._keyboard_payload(report), expected)

    def test_bad_report_stays_on_verified_pipe_and_waits_for_real_neutral(self):
        usages, states, released = [], [], []

        def record(_id, payload):
            usages.append(struct.unpack("<3H", payload)[0])
            released.append(dict(reader.released_durations))
            if len(usages) == 4:
                reader._stop.set()

        reader = receiver.QuarborReceiver("key", record, lambda *status: states.append(status))
        pipe = DevicePipe([{20: b"\x08\x02\x10\x78"}, info(b"selected"),
                           physical(1, 0xf1), {22: physical(2, 0)[22][:-1]},
                           {22: b"\x08\x03\x1a\x02\x00\x00"},
                           {22: b"\x0a\x01\x04" + physical(4, 0)[22][2:]},
                           physical(5, 0xf1), physical(6, 0),
                           physical(7, 0x52, 10_000_000), physical(8, 0, 30_000_000)])
        reader._listen(pipe, "SELECTED")
        self.assertEqual([state for state, _ in states], ["ready", "recovering", "ready"])
        self.assertEqual(states[1][1], "Quarbor: invalid physical report")
        self.assertEqual(usages, [0xf1, 0, 0x52, 0])
        self.assertEqual(released, [{}, {}, {}, {0x52: 2.0}])
        self.assertEqual(len(pipe.writes), 1)

    def test_buffered_releases_use_device_time_even_with_a_late_timer(self):
        actions = []
        timers = []
        def late_timer(delay, callback):
            timers.append(callback)
            return Mock()
        dispatcher = ButtonGestureDispatcher(
            is_action_configured=lambda _, trigger: trigger == ButtonTrigger.LONG_PRESS,
            is_repeatable=lambda _: False, on_trigger=lambda _, trigger: actions.append(trigger),
            timer_factory=late_timer, hold_timer_factory=lambda *_: Mock())
        seen = []
        def record(_, payload):
            if any(payload):
                dispatcher.press("up")
            else:
                duration = reader.released_durations[0x52]
                seen.append(duration)
                dispatcher.release("up", physical_hold_seconds=duration)
                if len(seen) == 3:
                    reader._stop.set()
        reader = receiver.QuarborReceiver("key", record, lambda *_: None)
        tick = 130_000_000_000_000_000
        messages = [{20: b"\x08\x02\x10\x78"}, info(b"selected")]
        for i, seconds in enumerate((5.04, .002, 2.61)):
            messages.extend((physical(i * 2 + 1, 0x52, tick),
                             physical(i * 2 + 2, 0, tick + round(seconds * 10_000_000))))
            tick += 100_000_000
        reader._listen(DevicePipe(messages), "SELECTED")
        for stale_timer in timers:
            stale_timer()
        self.assertEqual(seen, [5.04, .002, 2.61])
        self.assertEqual(actions, [ButtonTrigger.LONG_PRESS, ButtonTrigger.SINGLE_CLICK,
                                   ButtonTrigger.LONG_PRESS])
        self.assertEqual(reader.released_durations, {})
