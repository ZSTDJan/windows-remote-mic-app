"""Source-bound standard Raw Input adapter for the verified Google TV model.

Reuses the existing message-window owner and the ordinary Chromecast receive
core. No driver injection, system input modification, settings or new UI.
"""
from __future__ import annotations

import queue
import threading
import time
from collections import deque

from . import google_tv_remote, hid_identity, remote_layout
from .raw_input_windows import (RawInputButtonListener, KEYBOARD_VK_TO_BUTTON,
                                KEYBOARD_MAKECODE_TO_BUTTON)
from .chromecast_observation import startup_record


class _Listener(RawInputButtonListener):
    def __init__(self, owner, paths):
        super().__init__(lambda *_: None, on_raw_event=owner.keyboard)
        self.owner = owner
        self.paths = google_tv_remote.normalized_paths(paths)
        self.set_device_removed_callback(lambda *_: owner.lost("raw_device_removed"))
        self.set_input_corruption_callback(owner.lost)

    def _is_selected_device_path(self, normalized):
        if normalized not in self.paths:
            return False
        if self.owner.refresh_pending:
            self.owner.source_alive()
            return not self.owner.refresh_pending and not self.owner.failed.is_set()
        return True

    def _handle_device_change(self, wparam, lparam):
        handle = int(getattr(lparam, "value", lparam) or 0)
        if (int(wparam) == 2 and handle in self._selected_device_handles
                and self.owner.refresh_idle_source()):
            # Windows can replace a Raw Input handle while the same proven
            # collection is already available under its original container.
            # No key state is carried from the removed handle.
            self._selected_device_handles.discard(handle)
            return
        super()._handle_device_change(wparam, lparam)

    def _handle_hid_body(self, body, *, device_path=None):
        try:
            for report in hid_identity.parse_rawinput_hid_payload(body):
                self.owner.hid(report)
        except ValueError:
            self.owner.lost("raw_hid_report_rejected")


class GoogleTvInput:
    def __init__(self, entity, *, collect_key_samples=False):
        self.entity = entity
        self.events = queue.Queue(maxsize=256)
        self.failed = threading.Event()
        self.aborted = threading.Event()
        self.listener = None
        self.paths = None
        self._held_lock = threading.Lock()
        self._hid_code = 0
        self._keyboard_codes = set()
        self._evidence_lock = threading.Lock()
        self._evidence = deque(maxlen=16)
        self._first_failure = None
        self._reports = self._keyboard_edges = 0
        self._queue_age_ms = self._source_check_ms = 0
        self._report_length = self._report_id = -1
        self._keyboard_reports = 0
        self._keyboard_vkey = self._keyboard_makecode = self._keyboard_flags = -1
        self._refresh_until = None
        self._collect_key_samples = collect_key_samples
        self._key_samples = deque(maxlen=8)
        self._sample_head = 8
        self._last_sample = -float("inf")

    @property
    def refresh_pending(self):
        return self._refresh_until is not None

    def _wait_for_idle_refresh(self):
        # Only a missing collection gets this grace. Ambiguity, a different
        # path/container, listener failure and any held ordinary key still fail.
        # Local key state can already be neutral while the receive owner still
        # holds DOWN and its matching UP is queued. Do not drop pending edges
        # to manufacture an idle refresh; let the owner cancel safely instead.
        if self._hid_code or self._keyboard_codes or not self.events.empty():
            return False
        if self._refresh_until is None:
            self._refresh_until = time.monotonic() + 1.0
            self._record("begin", "raw_source_refresh_wait")
        return time.monotonic() < self._refresh_until

    def _record(self, state, reason="none", *, error=None):
        row = startup_record("raw_input", state, reason=reason, error=error, details={
            "reports": self._reports, "keyboard_edges": self._keyboard_edges,
            "queue_age_ms": self._queue_age_ms, "source_check_ms": self._source_check_ms,
            "queue_size": self.events.qsize(), "report_length": self._report_length,
            "report_id": self._report_id,
            "keyboard_reports": self._keyboard_reports, "keyboard_vkey": self._keyboard_vkey,
            "keyboard_makecode": self._keyboard_makecode, "keyboard_flags": self._keyboard_flags,
        })
        with self._evidence_lock:
            if state == "failed":
                if self._first_failure is None:
                    now = time.monotonic()
                    for stamp, sample in self._key_samples:
                        self._add_sample(sample, (now - stamp) * 1000)
                    self._first_failure = row
            elif self._first_failure is None:
                self._evidence.append(row)

    def _add_sample(self, sample, age_ms=0):
        self._evidence.append(startup_record(
            "raw_input", "success", reason="raw_key_sample",
            details={**sample, "sample_age_ms": min(2**31 - 1, max(0, round(age_ms)))},
        ))

    def _record_key_sample(self, **sample):
        if not self._collect_key_samples:
            return
        now = time.monotonic()
        with self._evidence_lock:
            self._key_samples.append((now, sample))
            if self._sample_head or now - self._last_sample >= 2:
                self._sample_head = max(0, self._sample_head - 1)
                self._last_sample = now
                self._add_sample(sample)

    def put(self, event):
        try:
            self.events.put_nowait(event)
        except queue.Full:
            self.lost("raw_input_queue_overflow")

    def lost(self, reason="raw_input_lost"):
        self._record("failed", reason)
        self.failed.set()

    def keyboard(self, event):
        # Only source-bound keyboard reports reach this callback. Unverified
        # keys do not acquire a new semantic mapping by their virtual-key value.
        if event.source != "keyboard" or event.decode_error:
            return
        self._keyboard_reports = min(2**31 - 1, self._keyboard_reports + 1)
        self._keyboard_vkey = event.vkey
        self._keyboard_makecode = event.make_code
        self._keyboard_flags = event.flags
        button = KEYBOARD_VK_TO_BUTTON.get(event.vkey)
        if button is None and event.vkey == 0xff:
            button = KEYBOARD_MAKECODE_TO_BUTTON.get(event.make_code)
        if button in ("volume_down", "volume_up"):
            self._record_key_sample(keyboard_vkey=event.vkey, keyboard_makecode=event.make_code,
                                    keyboard_flags=event.flags)
            self._keyboard_edges = min(2**31 - 1, self._keyboard_edges + 1)
            code = remote_layout.CHROMECAST_REPORT_CODES[button]
            with self._held_lock:
                if event.is_pressed:
                    self._keyboard_codes.add(code)
                else:
                    self._keyboard_codes.discard(code)
                self._report_held()
        self._record("success")

    def hid(self, report):
        self._reports = min(2**31 - 1, self._reports + 1)
        self._report_length = len(report)
        self._report_id = report[0] if report else -1
        if self._report_length == 3 and self._report_id == 2:
            self._record_key_sample(raw_key_report=int.from_bytes(report, "big"), report_length=3)
        code = google_tv_remote.ordinary_report(report)[0]
        with self._held_lock:
            self._hid_code = code
            self._report_held()

    def _report_held(self):
        codes = self._keyboard_codes | ({self._hid_code} if self._hid_code else set())
        if len(codes) > 1:
            self.lost("raw_button_conflict")  # No fabricated neutral/rearm report.
            return
        code = next(iter(codes), 0)
        self.put(("report", bytes((code, 0, 0, 0, 0, 0, 0, 0)).hex(), time.monotonic()))

    def start(self):
        if self.aborted.is_set() or self.listener is not None:
            raise RuntimeError("google_tv_start_cancelled")
        self.paths = google_tv_remote.selected_paths(self.entity)
        self.listener = _Listener(self, self.paths)
        try:
            self.listener.start(self.paths["consumer"])
            if self.aborted.is_set() or not self.source_alive() or self.refresh_pending:
                raise RuntimeError("google_tv_source_changed")
        except BaseException:
            self.close()
            raise
        self.put(("hook_ready", "", time.monotonic()))
        self._record("success")

    def abort_start(self):
        self.aborted.set()

    def source_alive(self):
        if self.aborted.is_set() or self.failed.is_set():
            return False
        if self.listener is None or not self.listener.is_running:
            self.lost("raw_input_listener_stopped")
            return False
        started = time.monotonic()
        try:
            current = google_tv_remote.selected_paths(self.entity)
            same = google_tv_remote.normalized_paths(current) == google_tv_remote.normalized_paths(self.paths)
        except (OSError, ValueError) as error:
            self._source_check_ms = min(2**31 - 1, max(0, round((time.monotonic() - started) * 1000)))
            if isinstance(error, ValueError) and str(error) == "google_tv_input_unavailable":
                with self._held_lock:
                    if self._wait_for_idle_refresh():
                        return True
            self._record("failed", "raw_source_query_failed", error=error)
            self.failed.set()
            return False
        self._source_check_ms = min(2**31 - 1, max(0, round((time.monotonic() - started) * 1000)))
        if not same:
            self.lost("raw_source_paths_changed")
        else:
            refreshed = self.refresh_pending
            self._refresh_until = None
            self._record("success", "raw_device_refreshed" if refreshed else "none")
        return same

    def refresh_idle_source(self):
        with self._held_lock:
            if (self.aborted.is_set() or self.failed.is_set() or self._hid_code
                    or self._keyboard_codes):
                return False
            try:
                current = google_tv_remote.selected_paths(self.entity)
            except (OSError, ValueError) as error:
                if isinstance(error, ValueError) and str(error) == "google_tv_input_unavailable":
                    return self._wait_for_idle_refresh()
                return False
            if google_tv_remote.normalized_paths(current) != google_tv_remote.normalized_paths(self.paths):
                return False
            self._record("success", "raw_device_refreshed")
            self._refresh_until = None
            return True

    def poll_startup(self):
        with self._evidence_lock:
            rows = list(self._evidence)
            self._evidence.clear()
            if self._first_failure is not None:
                rows.append(self._first_failure)
                self._first_failure = None
            return rows

    def poll(self):
        if self.refresh_pending:
            if time.monotonic() >= self._refresh_until:
                self.source_alive()
            if self.refresh_pending and not self.failed.is_set():
                return []
        if self.failed.is_set():
            return [("error", "google_tv_input_lost", time.monotonic())]
        rows = []
        for _ in range(256):
            try:
                row = self.events.get_nowait()
                rows.append(row)
                if row[0] == "report":
                    self._queue_age_ms = min(2**31 - 1, max(self._queue_age_ms,
                        max(0, round((time.monotonic() - row[2]) * 1000))))
            except queue.Empty:
                break
        if rows:
            self._record("success")
        return rows

    def close(self, *, diagnostic=None):
        self.aborted.set()
        if self.listener is not None:
            self.listener.stop()
            self.listener = None
        return True
