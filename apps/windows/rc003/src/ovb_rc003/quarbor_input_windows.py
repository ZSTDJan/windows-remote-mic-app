"""Receive physical reports from one selected RC003 using the Quarbor v2 pipe.

Only the basic-information request is written. Mappings and voice stay in
the app. No vendor SDK modules or generated message types are required.
"""
from __future__ import annotations

import struct
import threading
import time

from . import xiaomi_input_recovery_windows as devices

_LIMIT = 66048


def _integer(data, pos):
    value = 0
    for shift in range(0, 64, 7):
        if pos >= len(data):
            break
        b = data[pos]
        pos += 1
        if shift == 63 and b > 1:
            break
        value |= (b & 127) << shift
        if b < 128:
            return value, pos
    raise ValueError("invalid protocol integer")


def _fields(data):
    result = {}
    pos = 0
    while pos < len(data):
        tag, pos = _integer(data, pos)
        number, kind = divmod(tag, 8)
        if number == 0 or number in result:
            raise ValueError("invalid or duplicate field")
        if kind == 0:
            value, pos = _integer(data, pos)
        else:
            if kind == 2:
                length, pos = _integer(data, pos)
            elif kind in (1, 5):
                length = 8 if kind == 1 else 4
            else:
                raise ValueError("unknown wire type")
            if length > len(data) - pos:
                raise ValueError("truncated field")
            value = data[pos:pos + length]
            pos += length
        result[number] = value
    return result


def _keyboard_payload(report):
    if not isinstance(report, bytes):
        raise ValueError("missing physical report")
    if len(report) == 6:
        return report
    if len(report) == 7 and report[0] == 1:
        return report[1:]
    if len(report) == 9 and report[0] == 1:
        slots = struct.unpack("<4H", report[1:])
    elif len(report) == 8 and report[:2] == b"\0\0":
        slots = report[2:]
    else:
        raise ValueError("unknown RC003 report")
    pressed = [usage for usage in slots if usage]
    if len(pressed) > 3 or any(usage < 4 for usage in pressed):
        raise ValueError("keyboard rollover")
    return struct.pack("<3H", *(pressed + [0] * (3 - len(pressed))))


def _pipe_path(instance):
    digest = 0xcbf29ce484222325
    for byte in instance.upper().encode("utf-16-le"):
        digest = ((digest ^ byte) * 0x100000001b3) & 0xffffffffffffffff
    return rf"\\.\pipe\Quarbor.UniversalKeyboard.v1.{digest:016X}"


class _Pipe:
    def __init__(self, instance, stop):
        import _winapi
        self.api = _winapi
        self.stop = stop
        # Read plus FILE_WRITE_DATA for the info query, overlapped, identify-only.
        self.handle = _winapi.CreateFile(_pipe_path(instance), 0x80000002, 0,
                                         0, 3, 0x40110000, 0)

    def close(self):
        self.api.CloseHandle(self.handle)

    def transfer(self, data_or_size, deadline, *, write=False):
        operation = self.api.WriteFile if write else self.api.ReadFile
        pending, error = operation(self.handle, data_or_size, True)
        try:
            if error == 997:
                while self.api.WaitForSingleObject(pending.event, 150) == 258:
                    if self.stop.is_set():
                        raise InterruptedError()
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError()
            count, error = pending.GetOverlappedResult(True)
            if error or not count:
                raise OSError("device pipe closed")
            return count if write else pending.getbuffer()[:count]
        except BaseException:
            pending.cancel()
            pending.GetOverlappedResult(True)
            raise

    def read(self, length, deadline):
        buf = bytearray()
        while len(buf) < length:
            buf.extend(self.transfer(length - len(buf), deadline))
            if deadline is None:
                deadline = time.monotonic() + 5
        return bytes(buf)

    def message(self, limit, deadline=None):
        size = struct.unpack("<I", self.read(4, deadline))[0]
        if not 0 < size <= limit:
            raise ValueError("invalid device message size")
        return _fields(self.read(size, deadline or time.monotonic() + 5))


def open_report_stream(pipe, instance):
    """Confirm the pipe protocol and owner before accepting physical reports."""
    deadline = time.monotonic() + 5
    greeting = pipe.message(_LIMIT, deadline)
    hello = _fields(greeting[20])
    limit = hello[2]
    if greeting.get(1, 0) or hello[1] != 2 or not 0 < limit <= _LIMIT:
        raise ValueError("unsupported handshake")
    query = bytes.fromhex("04 00 00 00 08 01 52 00")
    if pipe.transfer(query, deadline, write=True) != len(query):
        raise OSError("incomplete info query")
    info = pipe.message(limit, deadline)
    details = _fields(info[21])
    if (info.get(1) != 1 or details.get(1) != b"QuarborUniversalKeyboardDriver"
            or details[3].decode("utf8").upper() != instance.upper()):
        raise ValueError("device identity mismatch")
    return limit


class QuarborReceiver:
    # The bound device does not also deliver keyboard presses to Windows.
    native_copy_interception = True

    def __init__(self, key, on_report, on_status):
        self.key = key
        self.on_report = on_report
        self.on_status = on_status
        self.status = "starting"
        self.released_durations: dict[int, float] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="Xiaomi device input", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(7)
        if self._thread.is_alive():
            raise RuntimeError("RC003 input reader did not stop")

    def _status(self, state, detail="Quarbor"):
        if self.status != state:
            self.status = state
            self.on_status(state, detail)

    def _listen(self, pipe, instance):
        limit = open_report_stream(pipe, instance)
        self._status("ready")
        last = None
        counters = None
        neutral_required = False
        pressed_at = {}
        while not self._stop.is_set():
            message = pipe.message(limit)
            if message.get(1, 0) or 22 not in message:
                continue
            try:
                report = _fields(message[22])
                payload = _keyboard_payload(report.get(3))
                sequence = report.get(1, 0)
                counts = tuple(report.get(k, 0) for k in (4, 5, 6))
                if not isinstance(sequence, int) or any(not isinstance(count, int) for count in counts):
                    raise ValueError("invalid report sequence or counters")
            except (ValueError, TypeError):
                # The framing and device are still valid. Do not resume a
                # possibly interrupted press until a full neutral snapshot.
                self._status("recovering", "Quarbor: invalid physical report")
                neutral_required = True
                pressed_at.clear()
                continue
            lost = last is not None and (sequence != last + 1 or counts != counters)
            last, counters = sequence, counts
            if lost:
                self._status("recovering")
                neutral_required = True
                pressed_at.clear()
            if neutral_required:
                if any(payload):
                    continue
                neutral_required = False
                self._status("ready")
            # The pipe may deliver buffered transitions together. Prefer the
            # driver's FILETIME on both edges, even if our reader was delayed.
            raw_stamp = report.get(2)
            ticks = (int.from_bytes(raw_stamp, "little")
                     if isinstance(raw_stamp, bytes) and len(raw_stamp) == 8 else 0)
            received = time.monotonic()
            pressed = set(struct.unpack("<3H", payload)) - {0}
            for usage in pressed_at.keys() - pressed:
                start_ticks, start_received = pressed_at.pop(usage)
                if ticks and start_ticks:
                    self.released_durations[usage] = (ticks - start_ticks) / 10_000_000
                else:
                    self.released_durations[usage] = received - start_received
            for usage in pressed - pressed_at.keys():
                pressed_at[usage] = (ticks, received)
            try:
                self.on_report(1, payload)
            finally:
                self.released_durations.clear()

    def _run(self):
        try:
            while not self._stop.is_set():
                try:
                    target = devices.selected_target(self.key)
                    instance = devices.bound_keyboard(target, self.key, present_only=True) if target else None
                    if instance:
                        pipe = _Pipe(instance, self._stop)
                        try:
                            self._listen(pipe, instance)
                        finally:
                            pipe.close()
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                self._status("recovering")
                self._stop.wait(1)
        finally:
            self._status("stopped")
