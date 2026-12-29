"""Summaries from the selected device's existing voice and Bluetooth input."""
from __future__ import annotations

import ctypes
import struct
import threading
import uuid
from collections import deque
from dataclasses import dataclass
from concurrent.futures import Future
from ctypes import wintypes

from .atvv_protocol import VOICE_AUDIO_UUID, VOICE_CONTROL_UUID, VOICE_TX_UUID
from .chromecast_buttons import AttAssembler, ReceiveError
from .chromecast_pipe_windows import _bind
from .chromecast_voice import valid_audio_start

_VOICE_UUIDS = tuple(uuid.UUID(value).bytes_le for value in (
    VOICE_TX_UUID, VOICE_AUDIO_UUID, VOICE_CONTROL_UUID,
))


class _GattUuid(ctypes.Structure):
    _fields_ = [("short", ctypes.c_ubyte), ("value", wintypes.DWORD * 4)]


class _GattCharacteristic(ctypes.Structure):
    _fields_ = [
        ("service_handle", wintypes.USHORT), ("characteristic_uuid", _GattUuid),
        ("declaration_handle", wintypes.USHORT), ("value_handle", wintypes.USHORT),
        ("properties", ctypes.c_ubyte * 8),
    ]


def _notification_handles(path, service_handle, declarations):
    """Read ATT value handles from the already-discovered Windows service."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    gatt = ctypes.WinDLL("BluetoothApis", use_last_error=True)
    open_file = _bind(kernel, "CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR,
                      wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                      wintypes.DWORD, wintypes.HANDLE)
    close = _bind(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    get_characteristics = _bind(
        gatt, "BluetoothGATTGetCharacteristics", ctypes.c_long, wintypes.HANDLE,
        ctypes.c_void_p, wintypes.USHORT, ctypes.POINTER(_GattCharacteristic),
        ctypes.POINTER(wintypes.USHORT), wintypes.ULONG,
    )
    # Metadata-only access can coexist with the receiver's WinRT service handle.
    handle = open_file(path, 0, 3, None, 3, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        rows = (_GattCharacteristic * 64)()
        count = wintypes.USHORT()
        # With a service handle Windows supplies the parent. No descriptor writes or subscriptions.
        result = get_characteristics(handle, None, len(rows), rows, ctypes.byref(count), 0)
        if result != 0:
            raise ctypes.WinError(result & 0xffffffff)
        if count.value > len(rows):
            return None
        return _match_notification_handles(rows[:count.value], service_handle, declarations)
    finally:
        close(handle)


def _match_notification_handles(rows, service_handle, declarations):
    matches = {}
    for row in rows:
        key = row.characteristic_uuid
        identifier = bytes(key.value)
        if key.short or identifier not in _VOICE_UUIDS:
            continue
        index = _VOICE_UUIDS.index(identifier)
        if (index in matches or row.service_handle != service_handle
                or row.declaration_handle != declarations[index]
                or not row.declaration_handle < row.value_handle
                or (index != 0 and not (row.properties[5] or row.properties[6]))):
            return None
        matches[index] = row.value_handle
    if len(matches) != len(_VOICE_UUIDS) or len(set(matches.values())) != len(_VOICE_UUIDS):
        return None
    if set(matches.values()).intersection(declarations):
        return None
    return {matches[1]: "audio", matches[2]: "control"}


WINDOWS_STATES = frozenset({"not_available", "layout_pending", "layout_mismatch",
                            "layout_failed", "ready"})
WINDOWS_ENDS = frozenset({"device_stop", "next_start", "disconnected", "capture_lost",
                          "voice_reopened", "service_stopped"})
RECEIVER_ENDS = frozenset({"attempt_finished", "service_stopped", "receiver_failed"})
COMPARISON_STATES = frozenset({"matched_segment", "awaiting_idle", "stop_unconfirmed",
                               "unmatched_segment", "incomplete_capture"})


@dataclass
class VoiceSegment:
    mode: str
    # Software streams reuse id 0. Tie them to the preceding physical press.
    press: int | None
    started: float
    stop_code: int | None = None
    ended: float | None = None
    packets: int = 0
    size: int = 0
    uncertain: bool = False


class VoiceSegments:
    def __init__(self):
        self.active = None
        self.recent = deque(maxlen=8)
        self.unassigned_audio = False

    def start(self, value, stamp):
        mode = "physical" if value[1] == 3 else "software"
        previous = self.recent[-1] if self.recent else None
        press = (value[3] if mode == "physical" else
                 previous.press if previous and previous.mode == "physical" and previous.stop_code == 2 else None)
        self.active = VoiceSegment(mode, press, stamp, uncertain=self.unassigned_audio)
        self.unassigned_audio = False
        return self.active

    def duplicate(self, value):
        segment = self.active
        if segment is None:
            return False
        return (segment.mode == "physical" and segment.press == value[3]
                if value[1] == 3 else segment.mode == "software")

    def audio(self, size):
        if self.active is None:
            self.mark_uncertain()
        else:
            self.active.packets += 1
            self.active.size += size

    def mark_uncertain(self):
        if self.active is not None:
            self.active.uncertain = True
            return
        self.unassigned_audio = True
        if self.recent:
            self.recent[-1].uncertain = True

    def finish(self, stamp, stop_code=None):
        segment, self.active = self.active, None
        if segment is not None:
            segment.stop_code = stop_code
            segment.ended = stamp
            self.recent.append(segment)
        return segment

    def match(self, observed):
        if observed is None or observed.press is None:
            return None
        candidates = list(self.recent)
        if self.active is not None:
            candidates.append(self.active)
        # Time only rejects stale reuse of a stream number. Each counter's
        # actual scope comes from its own protocol markers, never this clock.
        matches = [item for item in candidates if item.mode == observed.mode and item.press == observed.press
                   and abs(item.started - observed.started) <= 1.0]
        return matches[0] if len(matches) == 1 else None


class WindowsVoiceSummary:
    """Count ATT notifications already captured for the proven classic device."""

    def __init__(self, observation):
        self.observation = observation
        self.state = "layout_pending"
        self.native_error = -1
        self._service = None
        self._layout = None
        self._attributes = None
        self._assembler = AttAssembler()
        self.segments = VoiceSegments()
        self._parse_errors = 0

    def configure(self, device):
        service = device.voice_service
        if service is self._service:
            return
        self.finish("voice_reopened")
        self._service = service
        self._assembler.clear()
        self._attributes = None
        self.segments = VoiceSegments()
        self.native_error = -1
        self.state = "layout_mismatch"
        evidence = device.voice_evidence
        handles = tuple(evidence.get(k) for k in ("tx_handle", "audio_handle", "control_handle"))
        if (service is None or any(type(h) is not int or not 0 < h <= 65535 for h in handles)
                or len(set(handles)) != 3
                or device.voice_attributes != {handles[1]: "audio", handles[2]: "control"}):
            return
        # A local metadata read once per service, using its exact selected-device
        # path. It must not block the voice path, teardown, or start a capture.
        if self._layout is not None and not self._layout.done():
            self.state = "layout_failed"
            return
        path, service_handle = service.device_id, int(service.attribute_handle)
        layout = self._layout = Future()
        self.state = "layout_pending"

        def query():
            try:
                attributes = _notification_handles(path, service_handle, handles)
            except Exception as error:
                code = getattr(error, "winerror", None)
                layout.set_result((None, "layout_failed", code & 0xffffffff if type(code) is int else -1))
            else:
                layout.set_result((attributes, "ready" if attributes else "layout_mismatch", -1))

        threading.Thread(target=query, name="bluetooth-voice-layout", daemon=True).start()

    def accept_layout(self):
        if self.state == "layout_pending" and self._layout is not None and self._layout.done():
            self._attributes, self.state, self.native_error = self._layout.result()
            self._layout = None

    def feed(self, handle, kind, packet, stamp):
        if kind == 2:
            if (len(packet) == 6 and packet[:3] == b"\x05\x04\x00"
                    and int.from_bytes(packet[3:5], "little") == handle):
                self.finish("disconnected", stamp, disconnect_reason=packet[5])
                self.segments = VoiceSegments()
                self._attributes = None
                self._assembler.clear()
            return
        if kind != 3 or not self._attributes or len(packet) < 4:
            return
        flags, acl_size = struct.unpack_from("<HH", packet)
        if flags & 0xfff != handle:
            return
        # Most audio fits inside one ACL packet. Count using the existing
        # buffer, avoiding a second parse and copy on the hot path.
        if (flags in (handle, handle | 0x2000) and len(packet) >= 11
                and acl_size == len(packet) - 4 and not self._assembler.fragments):
            att_size, cid = struct.unpack_from("<HH", packet, 4)
            if att_size == len(packet) - 8:
                if cid == 4:
                    self._att(packet, 8, stamp)
                return
        try:
            att = self._assembler.feed(kind, packet, stamp)
        except ReceiveError:
            self.segments.mark_uncertain()
            self._parse_errors += 1
            return
        if att:
            self._att(att[1], 0, stamp)

    def _att(self, packet, offset, stamp):
        if len(packet) < offset + 3 or packet[offset] not in (0x1b, 0x1d):
            return
        attribute, = struct.unpack_from("<H", packet, offset + 1)
        role = self._attributes.get(attribute)
        if role == "audio":
            self.segments.audio(len(packet) - offset - 3)
        elif role == "control":
            value = packet[offset + 3:]
            if valid_audio_start(value) and not self.segments.duplicate(value):
                self.finish("next_start", stamp)
                self.segments.start(value, stamp)
            elif len(value) == 2 and value[0] == 0 and value[1] in (0, 2):
                self.finish("device_stop", stamp, stop_code=value[1])

    def finish(self, outcome, stamp=None, *, disconnect_reason=-1, stop_code=-1):
        if self._assembler.fragments:
            self.segments.mark_uncertain()
        observation = self.observation
        ended = observation.clock() if stamp is None else stamp
        segment = self.segments.finish(ended, None if stop_code == -1 else stop_code)
        parse_errors, self._parse_errors = self._parse_errors + bool(self._assembler.fragments), 0
        if segment is None:
            return
        started_ms = max(0, observation._ms(segment.started))
        observation.voice_round(dict(
            layer="windows", outcome=outcome, started_ms=started_ms,
            ended_ms=max(started_ms, observation._ms(ended)), audio_packets=segment.packets,
            audio_bytes=segment.size, parse_errors=parse_errors, disconnect_reason=disconnect_reason,
            stop_code=stop_code, stream_mode=segment.mode))


class ReceiverVoiceSummary:
    """Retain per-attempt totals and compare only the same proven device stream."""

    def __init__(self, observation, windows=None):
        self.observation = observation
        self.windows = windows
        self.segments = VoiceSegments() if windows is not None else None
        self.attempt = 0
        self.started = 0.
        self.audio_packets = self.audio_bytes = self.frames = 0
        self.windows_state = "not_available"
        self.windows_error = -1
        self._main_segment = None
        self._pending_comparison = None
        self._mode = "hold"

    def start(self, attempt, stamp, *, mode="hold"):
        self.attempt, self.started, self._mode = attempt, stamp, mode
        self.audio_packets = self.audio_bytes = self.frames = 0
        if self.windows is not None:
            self.windows_state = self.windows.state
            self.windows_error = self.windows.native_error
            self._main_segment = self.segments.active

    def control(self, value, stamp):
        segments = self.segments
        if segments is None:
            return
        if valid_audio_start(value) and not segments.duplicate(value):
            segments.finish(stamp)
            segment = segments.start(value, stamp)
            if self.attempt and self._mode == "toggle" and segment.mode == "software":
                self._main_segment = segment
        elif len(value) == 2 and value[0] == 0 and value[1] in (0, 2):
            segments.finish(stamp, value[1])

    def packet(self, size):
        if self.segments is not None:
            self.segments.audio(size)
        self.replayed_packet(size)

    def replayed_packet(self, size):
        if self.attempt:
            self.audio_packets += 1
            self.audio_bytes += size

    def forwarded(self, attempt):
        if self.attempt and self.attempt == attempt:
            self.frames += 1

    def finish(self, outcome, stamp, *, reason="none"):
        if not self.attempt:
            return
        attempt, self.attempt = self.attempt, 0
        observation = self.observation
        started_ms = max(0, observation._ms(self.started))
        observation.voice_round(dict(
            layer="receiver", outcome=outcome, reason=reason, attempt=attempt,
            started_ms=started_ms, ended_ms=max(started_ms, observation._ms(stamp)),
            audio_packets=self.audio_packets, audio_bytes=self.audio_bytes, forwarded_frames=self.frames,
            windows_state=self.windows_state, windows_error=self.windows_error))
        if self.windows is not None:
            segment = self._main_segment
            if self._mode == "toggle" and segment is not None and segment.mode != "software":
                segment = None
            self._pending_comparison = (attempt, self.started, stamp, segment,
                                        self.audio_packets, self.audio_bytes, outcome)
            self._compare(self._pending_comparison, settled=False)

    def settle(self, attempt):
        comparison = self._pending_comparison
        if comparison is not None and comparison[0] == attempt:
            self._pending_comparison = None
            self._compare(comparison, settled=True)

    def _compare(self, comparison, *, settled):
        attempt, started, ended, segment, packets, size, finish = comparison
        observed = self.windows.segments.match(segment)
        if not segment or not observed:
            state = "unmatched_segment"
        elif segment.stop_code is None or observed.stop_code is None:
            state = "stop_unconfirmed"
        elif (finish != "attempt_finished" or segment.stop_code != observed.stop_code
              or segment.uncertain or observed.uncertain):
            state = "incomplete_capture"
        else:
            state = "matched_segment" if settled else "awaiting_idle"
        observation = self.observation
        started_ms = max(0, observation._ms(segment.started if segment else started))
        segment_end = segment.ended if segment is not None and segment.ended is not None else ended
        observation.voice_round(dict(
            layer="comparison", outcome=state, attempt=attempt, revision=int(settled),
            started_ms=started_ms, ended_ms=max(started_ms, observation._ms(segment_end)),
            application_ended_ms=max(0, observation._ms(ended)),
            audio_packets=observed.packets if observed else 0,
            audio_bytes=observed.size if observed else 0, windows_seen=observed is not None,
            receiver_packets=segment.packets if segment else packets,
            receiver_bytes=segment.size if segment else size, receiver_seen=segment is not None,
            stream_mode=segment.mode if segment else "unknown"))
