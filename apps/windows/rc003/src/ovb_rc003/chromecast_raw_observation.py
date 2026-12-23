"""Bounded Raw Input evidence for the selected Chromecast A or B."""
from __future__ import annotations

import struct
import threading
import time
from collections import OrderedDict, deque

from . import chromecast_models, hid_identity, logging_setup, raw_input_windows, remote_selection
from .chromecast_buttons import _KEYS
from .chromecast_classic_input import _consumer_report, _private_report


_VKEYS = {0x0D, 0x25, 0x26, 0x27, 0x28, 0xA6, 0xAC, 0xAD, 0xAE, 0xAF}
_MAX_COLLECTIONS = 64
_REPORT_LIMIT = 32


def _hid_key_report(model, report):
    layout = chromecast_models.CLASSIC_BY_TAG.get(model)
    if layout is None:
        return b""
    if layout.consumer_input:
        payload = report[1:] if len(report) == 3 and report[0] in (0, 2) else report
        return _consumer_report(payload)
    payload = report[1:] if len(report) == 9 and report[0] in (0, 1) else report
    return _private_report(payload)


def classic_model(path):
    if not path:
        return None
    path = path.casefold().replace("#vid&", "#dev_vid&")
    match = chromecast_models.PNP.search(path)
    if match and path[match.end():match.end() + 1] in ("", "_", "&", "#", "\\"):
        layout = chromecast_models.CLASSIC_MODELS.get(tuple(int(part, 16) for part in match.groups()))
        return layout.tag if layout is not None else None
    return None


class ChromecastRawInputObserver:
    matches_path = staticmethod(classic_model)

    def __init__(self, key, logger, generation, *, on_private_report=None):
        self.key, self.logger, self.generation = key, logger, generation
        self.on_private_report = on_private_report
        self.paths = OrderedDict()
        self.private_collections = {}
        self._private_path = None
        self._private_collection = None
        self.alias = 0
        self.coverage = {"registered": "not_registered", "enumeration": "not_run"}
        self.identity_failures = 0
        self.lock = threading.Lock()
        self.recent = deque(maxlen=_REPORT_LIMIT)
        self.receiver_run = None
        self._reset_samples_locked()

    def _reset_samples_locked(self):
        self.recent.clear()
        self.total = 0
        self.omitted = 0
        self.down = self.up = self.unrecognized = 0
        self.sample_head = 8
        self.last_sample = -float("inf")
        self.last_fault = -float("inf")

    def start_connection(self, run):
        if run != self.receiver_run:
            self.snapshot("connection_ended", end_connection=True)
            with self.lock:
                self.receiver_run = run
            self.snapshot("connection_started")

    @property
    def selected_collections(self):
        return self.coverage.get("selected_collections", 0)

    @property
    def covered_collections(self):
        return self.coverage.get("covered_collections", 0)

    def _log(self, stage, *, receiver_run=None, **fields):
        logging_setup.log_diagnostic(
            self.logger, "chromecast_raw_input", stage=stage, listener_generation=self.generation,
            receiver_run=receiver_run[:12] if receiver_run else None, **fields,
        )

    def collection(self, path):
        model = classic_model(path)
        if model is None:
            return None
        normalized = hid_identity.normalize_device_path(path)
        if normalized in self.paths:
            return self.paths[normalized]
        collection = None
        try:
            if remote_selection.raw_path_key(path) == self.key:
                self.alias += 1
                collection = self.alias, model
        except (remote_selection.SelectionError, OSError):
            self.identity_failures += 1
        self.paths[normalized] = collection
        if len(self.paths) > _MAX_COLLECTIONS:
            self.paths.popitem(last=False)
        return collection

    def discover(self):
        # This runs on the Raw Input window thread, outside the key handler.
        self.paths.clear()
        self.private_collections.clear()
        self.identity_failures = 0
        collections = {}

        def selected_collection(path, usage):
            collection = self.collection(path)
            if collection:
                normalized = hid_identity.normalize_device_path(path)
                collections[normalized] = usage if usage and all(usage) else None
                if usage and 0xff00 <= usage[0] <= 0xffff:
                    self.private_collections[normalized] = collection, usage

        details = {}
        try:
            raw_input_windows.enumerate_matching_device_paths(
                matches=classic_model, diagnostic=details, on_collection=selected_collection)
        except (OSError, raw_input_windows.RawInputUnavailableError):
            return None, "enumeration_failed"
        enumeration = details.get("reason", "enumerated")
        if enumeration == "enumerated" and self.identity_failures:
            enumeration = "partial_identity"
        return tuple(collections.values()), enumeration

    def registered(self, stage, collections, enumeration, usages, *, registration):
        coverage = dict(
            registered=".".join(f"{page:x}:{usage:x}" for page, usage in sorted(usages)) or "none",
            enumeration=enumeration, registration=registration,
            identity_failures=self.identity_failures,
        )
        if collections is not None:
            coverage.update(selected_collections=len(collections),
                            covered_collections=sum(usage in usages for usage in collections),
                            unknown_collections=sum(usage is None for usage in collections))
        with self.lock:
            self.coverage = coverage
            run = self.receiver_run
        self._log(stage, receiver_run=run, **coverage)
        previous_path = self._private_path
        self._private_path = self._private_collection = None
        if collections is not None and registration != "batch_failed" and len(self.private_collections) == 1:
            path, (collection, usage) = next(iter(self.private_collections.items()))
            if usage in usages:
                self._private_path, self._private_collection = path, collection
        if (self.on_private_report is not None and previous_path is not None
                and previous_path != self._private_path):
            self.on_private_report(run, None, time.monotonic())

    def interrupt_private_report(self, collection, run, stamp):
        if self.on_private_report is not None and collection == self._private_collection:
            self.on_private_report(run, None, stamp)

    def input(self, collection, packet_type, body, *, run, stamp=None):
        private_report = self.on_private_report if collection == self._private_collection else None
        stamp = time.monotonic() if stamp is None else stamp
        if packet_type == 1 and len(body) >= 16:
            _, flags, _, vkey, message, _ = struct.unpack_from("<HHHHII", body)
            edge = {0x100: "down", 0x101: "up", 0x104: "down", 0x105: "up"}.get(message)
            if edge is None or (edge == "up") != bool(flags & 1):
                self.record(collection, "keyboard_malformed", run=run)
            elif vkey in _VKEYS:
                self.record(collection, "keyboard", run=run, vkey=vkey, edge=edge)
            else:
                self.record(collection, "keyboard_other", run=run, observed_edge=edge)
            return
        if packet_type == 2 and len(body) >= 8:
            size, count = struct.unpack_from("<II", body)
            if 1 <= size <= _REPORT_LIMIT and 1 <= count <= _REPORT_LIMIT and 8 + size * count <= len(body):
                for offset in range(8, 8 + size * count, size):
                    report = body[offset:offset + size]
                    value = _hid_key_report(collection[1], report)
                    if len(value) == 8 and not any(value[1:]) and (not value[0] or value[0] in _KEYS):
                        details = ({"report_size": size} if collection[1] == "a" and size == 2
                                   else {"report": report.hex()})
                        self.record(collection, "hid", run=run, **details,
                                    edge="down" if value[0] else "up")
                        if private_report is not None:
                            private_report(run, value, stamp)
                    else:
                        self.record(collection, "hid_unrecognized", run=run, report_size=size)
                        if private_report is not None:
                            private_report(run, None, stamp)
                return
        self.record(collection, "report_malformed", run=run)
        if private_report is not None:
            private_report(run, None, stamp)

    def record(self, collection, kind, *, run, **fields):
        now = time.monotonic()
        with self.lock:
            # Before readiness, evidence is logged without a run. A report
            # already being read when the connection changed is discarded.
            if run != self.receiver_run:
                return
            self.total += 1
            if kind in ("keyboard", "hid"):
                edge = fields.get("edge")
                self.down += edge == "down"
                self.up += edge == "up"
            self.unrecognized += kind in ("hid_unrecognized", "keyboard_other")
            alias, model = collection
            row = dict(sample=self.total, at_ms=int(now * 1000), collection=alias, model=model,
                       kind=kind, **fields)
            self.recent.append(row)
            if self.sample_head or now - self.last_sample >= 2:
                self.sample_head = max(0, self.sample_head - 1)
                self.last_sample = now
            else:
                self.omitted += 1
                return
        self._log("sample", receiver_run=run, **row)

    def snapshot(self, stage, run=None, *, end_connection=False):
        now = time.monotonic()
        with self.lock:
            requested_run = run
            run = self.receiver_run if run is None else run
            if self.receiver_run is None:
                run = None
            confirmed = run is not None and run == self.receiver_run
            current = run == self.receiver_run
            if confirmed and stage == "receiver_fault":
                if not end_connection and now - self.last_fault < 2:
                    return
                self.last_fault = now
                self.sample_head = 8
            recent = tuple(self.recent)[-8:] if current else ()
            total, omitted = (self.total, self.omitted) if current else (0, 0)
            down, up, unrecognized = (self.down, self.up, self.unrecognized) if current else (0, 0, 0)
            coverage = self.coverage
            if current and end_connection:
                self.receiver_run = None
                self._reset_samples_locked()
        self._log(stage, receiver_run=run, total=total, omitted=omitted, retained=len(recent),
                  requested_run=requested_run[:12] if requested_run else None,
                  connection_confirmed=confirmed, down=down, up=up, unrecognized=unrecognized, **coverage)
        for row in recent:
            self._log("recent", receiver_run=run, **row)
