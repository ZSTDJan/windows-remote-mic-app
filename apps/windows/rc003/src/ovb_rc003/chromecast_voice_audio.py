"""Chromecast decoder adapter; its public PCM output remains mono 16 kHz.

Classic devices delegate unchanged to ATVVSession. The verified Google TV
codec uses 134-byte frames, independently reset IMA state, and 8 kHz samples.
Frame/encoder-state facts were checked against Infineon's voice-remote
app_audio/{cy_adpcm.c,adpcm.c} and app_bt/app_bt_hid_atv.c on 2026-11-02.
The header stores the prior predictor: it is not an additional audio sample.
"""
from __future__ import annotations

from . import atvv_protocol as proto
from .atvv_session import (ATVVSession, ATVVProtocolError, CapsReceived,
                           AudioStarted, AudioStopped, AudioSynced, UnknownControl)
from .chromecast_voice import supported_capabilities

FRAMED_8K_ERRORS = frozenset({
    "invalid_8k_control", "unsupported_8k_capabilities", "invalid_8k_start",
    "invalid_8k_stop", "invalid_8k_audio_chunk", "invalid_8k_frame_header",
    "lost_8k_audio_frame",
})


class ChromecastAudioSession:
    """Accept the two admitted receiver formats without relaxing Xiaomi's gate."""
    def __init__(self, gain_db=10.0):
        self.gain_db = gain_db
        self.session = ATVVSession(gain_db=gain_db)

    @property
    def mic_open(self):
        return self.session.mic_open

    @property
    def capabilities(self):
        return self.session.capabilities

    def handle_control(self, payload):
        if (isinstance(payload, bytes) and payload[:1] == b"\x0b"
                and supported_capabilities(payload, codec=1)):
            if self.mic_open:
                raise ATVVProtocolError("voice_format_changed_during_recording")
            self.session = _Framed8kSession(self.gain_db)
        return self.session.handle_control(payload)

    def handle_audio(self, payload):
        return self.session.handle_audio(payload)


class _Framed8kSession:
    def __init__(self, gain_db):
        self.gain_db = gain_db
        self.capabilities = None
        self.mic_open = False
        self.frames = proto.FrameAccumulator()
        self.decoder = proto.IMAADPCMDecoder()
        self.dc = proto.DCHighPassFilter(sample_rate=8000)
        self.previous_sequence = None
        self.previous_sample = None

    def handle_control(self, payload):
        if not isinstance(payload, bytes) or not payload:
            raise ATVVProtocolError("invalid_8k_control")
        if payload[0] == proto.OPCODE_CAPS:
            if not supported_capabilities(payload, codec=1):
                raise ATVVProtocolError("unsupported_8k_capabilities")
            self.capabilities = proto.ATVVCapabilities.parse(payload)
            return CapsReceived(self.capabilities)
        if payload[0] == proto.OPCODE_AUDIO_START:
            if (self.capabilities is None or len(payload) != 4 or payload[2] != 1
                    or not ((payload[1] == 3 and 1 <= payload[3] <= 128)
                            or (payload[1] == 1 and payload[3] == 0))):
                raise ATVVProtocolError("invalid_8k_start")
            self.frames.reset()
            self.dc.reset()
            self.previous_sequence = self.previous_sample = None
            self.mic_open = True
            return AudioStarted(session_id=payload[3], reason=payload[1], codec=payload[2])
        if payload[0] == proto.OPCODE_AUDIO_STOP:
            if len(payload) != 2 or payload[1] not in (0, 1, 2):
                raise ATVVProtocolError("invalid_8k_stop")
            self.mic_open = False
            self.frames.reset()
            self.previous_sample = None
            return AudioStopped(reason=payload[1])
        if payload[0] == proto.OPCODE_AUDIO_SYNC and len(payload) == 3:
            # This model reports sequence only, not the classic 7-byte state.
            # Predictor/index are supplied independently by every audio frame.
            return AudioSynced()
        return UnknownControl(opcode=payload[0])

    def handle_audio(self, payload):
        if not self.mic_open:
            return []
        if not isinstance(payload, bytes) or not 1 <= len(payload) <= 512:
            raise ATVVProtocolError("invalid_8k_audio_chunk")
        output = []
        for frame in self.frames.append(payload, 134):
            sequence = int.from_bytes(frame[:2], "big")
            if frame[2] != 0 or frame[5] > 88:
                raise ATVVProtocolError("invalid_8k_frame_header")
            if self.previous_sequence is not None and sequence != (self.previous_sequence + 1) & 65535:
                raise ATVVProtocolError("lost_8k_audio_frame")
            self.previous_sequence = sequence
            self.decoder.reset(int.from_bytes(frame[3:5], "big", signed=True), frame[5])
            samples = self.decoder.decode(frame[6:])  # 128 bytes = 256 samples, no extra predictor.
            samples = proto.postprocess(self.dc.process(samples), self.gain_db)
            # Causal linear 2x interpolation. One input sample of latency avoids
            # future-sample lookahead; state crosses frame/notification borders.
            for sample in samples:
                previous = sample if self.previous_sample is None else self.previous_sample
                output.extend((previous, round((previous + sample) / 2)))
                self.previous_sample = sample
        return output
