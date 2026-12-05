"""Read the selected Chromecast's already-bound Quarbor input endpoint."""
from __future__ import annotations

from collections import deque
from contextlib import suppress
import threading
import time

from .chromecast_buttons import _KEYS, empty_stop_details
from .quarbor_input_windows import _Pipe, _fields, open_report_stream

_NEUTRAL = bytes(8)
_QUEUE_LIMIT = 64
_REOPEN_DELAY = 1.0


class ChromecastQuarborInput:
    def __init__(self, instance, decode):
        self.instance = instance
        self.decode = decode
        self._events = deque()
        self._events_lock = threading.Lock()
        self._stop = threading.Event()
        self._initialized = threading.Event()
        self._connected = False
        self._thread = threading.Thread(target=self._listen, name="Chromecast device input", daemon=True)

    def start(self):
        self._thread.start()
        return self._initialized.wait(6) and self._connected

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
                pipe = _Pipe(self.instance, self._stop)
                limit = open_report_stream(pipe, self.instance)
                self._connected = True
                self._initialized.set()
                self._read_reports(pipe, limit, needs_neutral)
            except (OSError, ValueError, KeyError, TypeError):
                if not self._stop.is_set() and (self._connected or not needs_neutral):
                    # Never join queued gestures from a dead stream to the
                    # replacement stream. The worker cancels any held key.
                    with self._events_lock:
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
            invalid = len(value) != 8 or any(value[1:]) or (value[0] and value[0] not in _KEYS)
            with self._events_lock:
                if len(self._events) >= _QUEUE_LIMIT:
                    raise ValueError("device report queue full")
                if (gap or invalid) and not needs_neutral:
                    self._events.append(("input_payload_unavailable", empty_stop_details(), time.monotonic()))
                    needs_neutral = True
                if invalid or (needs_neutral and value != _NEUTRAL):
                    continue
                if len(self._events) >= _QUEUE_LIMIT:
                    raise ValueError("device report queue full")
                needs_neutral = False
                self._events.append(("report", value.hex(), time.monotonic()))

    def poll(self):
        with self._events_lock:
            reports = list(self._events)
            self._events.clear()
        return reports
