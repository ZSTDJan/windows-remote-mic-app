"""ATVV 会话状态机（传输无关，便于单元测试）。

输入是原始的 TX 控制通知字节与 AUDIO 音频通知字节，输出是解码后的 PCM
采样批次与会话生命周期事件。会话状态在每次重连时重建，不跨连接共享。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, List, Optional

from . import atvv as proto


class ATVVProtocolError(Exception):
    """设备发来畸形或无法识别的控制帧。"""


class UnsupportedSampleRateError(ATVVProtocolError):
    """协商到的编码不是 16 kHz 时主动失败，不猜 8 kHz 解码路径。"""


@dataclass(frozen=True)
class CapsReceived:
    capabilities: proto.ATVVCapabilities


@dataclass(frozen=True)
class MicButtonPressed:
    pressed: bool
    payload: bytes = b""


@dataclass(frozen=True)
class AudioStarted:
    session_id: Optional[int]
    reason: Optional[int] = None
    codec: Optional[int] = None


@dataclass(frozen=True)
class AudioStopped:
    reason: Optional[int] = None


@dataclass(frozen=True)
class AudioSynced:
    pass


@dataclass(frozen=True)
class UnknownControl:
    opcode: int


@dataclass
class PcmStats:
    """一次录音会话的隐私安全统计，用于“说话没出字”时定位问题。"""

    frames: int = 0
    samples: int = 0
    peak: int = 0
    sum_squares: int = 0

    def reset(self) -> None:
        self.frames = 0
        self.samples = 0
        self.peak = 0
        self.sum_squares = 0

    def add(self, samples: List[int]) -> None:
        if not samples:
            return
        self.frames += 1
        self.samples += len(samples)
        self.peak = max(self.peak, max(abs(sample) for sample in samples))
        self.sum_squares += sum(sample * sample for sample in samples)

    def summary(self, sample_rate: int = proto.SUPPORTED_SAMPLE_RATE_HZ) -> dict:
        audio_ms = self.samples * 1000.0 / sample_rate if sample_rate else 0.0
        rms = (self.sum_squares / self.samples) ** 0.5 if self.samples else 0.0
        if not self.frames:
            result = "empty"
        elif audio_ms < 500.0:
            result = "too_short"
        elif self.peak < 33:
            result = "silent"
        else:
            result = "signal"
        return {
            "frames": self.frames,
            "samples": self.samples,
            "audio_ms": audio_ms,
            "peak": self.peak,
            "rms": rms,
            "result": result,
        }


ClockFn = Callable[[], float]


class ATVVSession:
    """一次 BLE 连接内的 ATVV 协议状态。"""

    def __init__(self, gain_db: float = 10.0, clock: ClockFn = time.monotonic) -> None:
        self.gain_db = gain_db
        self._clock = clock
        self._decoder = proto.IMAADPCMDecoder()
        self._dc_filter = proto.DCHighPassFilter()
        self._accumulator = proto.FrameAccumulator()
        self._frame_size = proto.DEFAULT_FRAME_SIZE
        self._version = 0
        self._caps: Optional[proto.ATVVCapabilities] = None
        self._pending_sync: Optional[tuple] = None
        self._mic_open = False
        self._last_mic_off_at: Optional[float] = None
        self._last_session_id: Optional[int] = None

    @property
    def capabilities(self) -> Optional[proto.ATVVCapabilities]:
        return self._caps

    @property
    def mic_open(self) -> bool:
        return self._mic_open

    @property
    def last_session_id(self) -> Optional[int]:
        return self._last_session_id

    def handle_control(self, payload: bytes) -> object:
        if not payload:
            raise ATVVProtocolError("空的控制负载")

        opcode = payload[0]

        if opcode == proto.OPCODE_CAPS:
            caps = proto.ATVVCapabilities.parse(payload)
            if caps is None:
                raise ATVVProtocolError(f"CAPS 负载畸形: {payload!r}")
            if caps.sample_rate != proto.SUPPORTED_SAMPLE_RATE_HZ:
                raise UnsupportedSampleRateError(
                    f"当前只支持 ATVV 16 kHz 音频（设备提供 {caps.sample_rate} Hz）"
                )
            self._caps = caps
            self._version = caps.version
            self._frame_size = caps.frame_size
            return CapsReceived(caps)

        if opcode == proto.OPCODE_MIC_BUTTON:
            # 部分设备在 payload[1] 上报按下(1)/松开(0)；缺省按“按下”处理。
            pressed = True
            if len(payload) >= 2:
                pressed = payload[1] != 0
            return MicButtonPressed(pressed=pressed, payload=bytes(payload))

        if opcode == proto.OPCODE_AUDIO_START:
            self._decoder.reset()
            self._dc_filter.reset()
            self._accumulator.reset()
            self._pending_sync = None
            self._mic_open = True
            session_id = payload[3] if len(payload) >= 4 else None
            reason = payload[1] if len(payload) >= 2 else None
            codec = payload[2] if len(payload) >= 3 else None
            self._last_session_id = session_id
            return AudioStarted(session_id=session_id, reason=reason, codec=codec)

        if opcode == proto.OPCODE_AUDIO_STOP:
            self._mic_open = False
            self._last_mic_off_at = self._clock()
            self._accumulator.reset()
            reason = payload[1] if len(payload) >= 2 else None
            return AudioStopped(reason=reason)

        if opcode == proto.OPCODE_AUDIO_SYNC and len(payload) >= 7:
            predictor = int.from_bytes(payload[4:6], "big", signed=True)
            step_index = payload[6]
            self._pending_sync = (predictor, step_index)
            return AudioSynced()

        return UnknownControl(opcode=opcode)

    def handle_audio(self, payload: bytes) -> List[int]:
        batches = self.handle_audio_with_origin(payload, origin=None)
        return [sample for samples, _origin in batches for sample in samples]

    def handle_audio_with_origin(
        self,
        payload: bytes,
        *,
        origin: Optional[int],
    ) -> List[tuple]:
        if not self._mic_open:
            if (
                self._last_mic_off_at is not None
                and (self._clock() - self._last_mic_off_at) < proto.LATE_AUDIO_GUARD_SECONDS
            ):
                return []

        frames = self._accumulator.append_with_origin(payload, self._frame_size, origin=origin)
        batches: List[tuple] = []
        for frame, frame_origin in frames:
            if self._pending_sync is not None:
                self._decoder.reset(*self._pending_sync)
                self._dc_filter.reset()
                self._pending_sync = None
            decoded = self._decoder.decode(frame)
            centered = self._dc_filter.process(decoded)
            batches.append((proto.postprocess(centered, self.gain_db), frame_origin))
        return batches

    def mic_open_command(self) -> bytes:
        return proto.mic_open_command(self._version)

    def mic_close_command(self) -> bytes:
        return proto.mic_close_command(self._version, self._last_session_id or 0)
