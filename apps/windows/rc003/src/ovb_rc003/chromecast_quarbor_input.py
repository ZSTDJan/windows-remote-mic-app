"""Read the selected Chromecast's already-bound Quarbor input endpoint."""
from __future__ import annotations

from collections import deque
from contextlib import suppress
import threading
import time

from . import chromecast_models
from .chromecast_buttons import _KEYS, empty_stop_details
from .chromecast_observation import MAX_COUNT
from .chromecast_raw_observation import _hid_key_report
from .quarbor_input_windows import _Pipe, _fields, open_report_stream

_NEUTRAL = bytes(8)
_QUEUE_LIMIT = 64
_REOPEN_DELAY = 1.0


def decode_bound_report(model, raw):
    # A3 / 26.5 shares the A identity. Only the bound driver was observed
    # delivering ID 1 + private key + zero and this separate non-key report.
    layout = chromecast_models.CLASSIC_BY_TAG.get(model)
    if layout is not None and layout.padded_quarbor_report:
        if raw == b"\x04\x5f":
            return None
        if len(raw) == 3 and raw[0] == 1 and raw[2] == 0:
            raw = raw[:2]
    return _hid_key_report(model, raw)


class ChromecastQuarborInput:
    def __init__(self, instance, decode):
        self.instance = instance
        self.decode = decode
        self._events = deque()
        self._events_lock = threading.Lock()
        # Keep the last failure even if the stream has already reopened by poll().
        # Never persist a device path, report bytes, key codes or exception text.
        self._flow = dict(kind="quarbor_input", state="opening", connections=0, reports=0, two_byte=0,
                          accepted=0, failures=0, waiting_neutral=False, last_length=-1,
                          fault_stage="none", fault="none", fault_length=-1, native_code=-1)
        self._last_sent = None
        self._last_sent_at = 0.0
        self._stop = threading.Event()
        self._initialized = threading.Event()
        self._connected = False
        self._thread = threading.Thread(target=self._listen, name="Chromecast device input", daemon=True)

    def start(self):
        self._thread.start()
        if not self._initialized.wait(6):
            with self._events_lock:
                if not self._initialized.is_set() and self._flow["state"] in ("opening", "handshake"):
                    self._fault(self._flow["state"], "timeout")
            return False
        return self._connected

    def _fault(self, stage, reason, *, length=-1, error=None):
        code = getattr(error, "winerror", None)
        self._flow.update(failures=min(MAX_COUNT, self._flow["failures"] + 1),
                          fault_stage=stage, fault=reason, fault_length=length,
                          native_code=code if type(code) is int and 0 <= code <= 0xffffffff else -1)

    def report_flow(self, observation, *, final=False):
        # Only the worker loop writes evidence. Do not wait on IPC under the input lock.
        now = time.monotonic()
        previous = self._last_sent
        with self._events_lock:
            if not final and previous is not None:
                age = now - self._last_sent_at
                first_result = ((self._flow["failures"] and not previous["failures"])
                                or (self._flow["accepted"] and not previous["accepted"]))
                if not first_result and (age < 2 or (age < 30 and self._flow == previous)):
                    return
            snapshot = self._flow.copy()
        self._last_sent, self._last_sent_at = snapshot, now
        observation.hid_flow(dict(snapshot, final=final))

    def abort_start(self):
        self._stop.set()
        self._initialized.set()

    def close(self):
        self.abort_start()
        if self._thread.ident is not None:
            self._thread.join(7)
        return not self._thread.is_alive()

    def _listen(self):
        needs_neutral = False
        while not self._stop.is_set():
            pipe = None
            try:
                with self._events_lock:
                    self._flow["state"] = "opening"
                pipe = _Pipe(self.instance, self._stop)
                with self._events_lock:
                    self._flow["state"] = "handshake"
                limit = open_report_stream(pipe, self.instance)
                with self._events_lock:
                    self._flow.update(state="reading", connections=min(MAX_COUNT, self._flow["connections"] + 1))
                self._connected = True
                self._initialized.set()
                self._read_reports(pipe, limit, needs_neutral)
            except (OSError, ValueError, KeyError, TypeError, BufferError) as error:
                if self._stop.is_set():
                    break
                reason = ("queue_full" if isinstance(error, BufferError) else
                          "timeout" if isinstance(error, TimeoutError) else
                          "io_error" if isinstance(error, OSError) else "protocol_error")
                with self._events_lock:
                    self._fault(self._flow["state"], reason, error=error)
                    self._flow.update(state="retry", waiting_neutral=True)
                    if self._connected or not needs_neutral:
                        # Never join queued gestures from a dead stream to the
                        # replacement stream. The worker cancels any held key.
                        self._events.clear()
                        self._events.append(("input_payload_unavailable", empty_stop_details(), time.monotonic()))
                needs_neutral = True
            finally:
                self._connected = False
                self._initialized.set()
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()
            self._stop.wait(_REOPEN_DELAY)

    def _read_reports(self, pipe, limit, needs_neutral):
        previous = None
        while not self._stop.is_set():
            message = pipe.message(limit)
            if message.get(1, 0) or 22 not in message:
                continue
            report = _fields(message[22])
            sequence = report.get(1, 0)
            counts = tuple(report.get(field, 0) for field in (4, 5, 6))
            if type(sequence) is not int or any(type(count) is not int for count in counts):
                raise ValueError("invalid physical report counters")
            gap = previous is not None and (sequence, counts) != (previous[0] + 1, previous[1])
            previous = sequence, counts
            raw = report.get(3)
            value = self.decode(raw) if isinstance(raw, bytes) else b""
            length = len(raw) if isinstance(raw, bytes) else -1
            invalid = ("missing_payload" if length < 0 else
                       None if value is None else
                       "unsupported_format" if len(value) != 8 else
                       "nonzero_tail" if any(value[1:]) else
                       "unknown_key" if value[0] and value[0] not in _KEYS else None)
            with self._events_lock:
                self._flow.update(reports=min(MAX_COUNT, self._flow["reports"] + 1), last_length=length)
                if length == 2:
                    self._flow["two_byte"] = min(MAX_COUNT, self._flow["two_byte"] + 1)
                if gap or invalid:
                    self._fault("report", invalid or "sequence_gap", length=length)
                    self._flow["waiting_neutral"] = True
                # A non-key still participates in sequence checks. It may
                # neither release a pressed button nor lift the neutral gate.
                if value is None and not gap:
                    continue
                if len(self._events) >= _QUEUE_LIMIT:
                    raise BufferError("device report queue full")
                if (gap or invalid) and not needs_neutral:
                    self._events.append(("input_payload_unavailable", empty_stop_details(), time.monotonic()))
                    needs_neutral = True
                if invalid or (needs_neutral and value != _NEUTRAL):
                    continue
                if len(self._events) >= _QUEUE_LIMIT:
                    raise BufferError("device report queue full")
                needs_neutral = False
                self._flow.update(waiting_neutral=False, accepted=min(MAX_COUNT, self._flow["accepted"] + 1))
                self._events.append(("report", value.hex(), time.monotonic()))

    def poll(self):
        with self._events_lock:
            reports = list(self._events)
            self._events.clear()
        return reports
