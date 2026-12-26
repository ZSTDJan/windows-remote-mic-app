"""Android TV Voice-over-BLE (ATVV) 协议编解码（无平台依赖，纯 Python）。

GATT 服务与特征值（小米遥控器 2 Pro / 谷歌 Chromecast 遥控器共用）：

    AB5E0001-..  VOICE 服务
    AB5E0002-..  TX     —— 主机 -> 设备的写（CAPS 请求、开麦、关麦、保活）
    AB5E0003-..  AUDIO  —— 设备 -> 主机的 IMA/DVI ADPCM 音频通知
    AB5E0004-..  CONTROL—— 设备 -> 主机的控制通知（CAPS / AUDIO_START / AUDIO_STOP / MIC_BUTTON / AUDIO_SYNC）

方向以上游 windows-remote-mic-app 的 WinRT 传输层为准：
ble_transport_winrt.py 中写的是 TX 特征（write_value_with_result_async），
订阅通知的是 AUDIO 与 CONTROL。

本文件移植自上游 GPL-3.0 项目 ZSTDJan/windows-remote-mic-app
(apps/windows/rc003/src/ovb_rc003/atvv_protocol.py)，保持相同的常量、
解码表与会话行为，以便 macOS 端与 Windows 端行为一致。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

VOICE_SERVICE_UUID = "AB5E0001-5A21-4F05-BC7D-AF01F617B664"
VOICE_TX_UUID = "AB5E0002-5A21-4F05-BC7D-AF01F617B664"
VOICE_AUDIO_UUID = "AB5E0003-5A21-4F05-BC7D-AF01F617B664"
VOICE_CONTROL_UUID = "AB5E0004-5A21-4F05-BC7D-AF01F617B664"

# 主机 -> 设备的 "GET_CAPABILITIES v1.0"，交互方式位 0x03（PTT|HTT 都支持）
GET_CAPABILITIES_V10 = bytes((0x0A, 0x01, 0x00, 0x00, 0x03, 0x03))
GET_CAPABILITIES_ON_REQUEST_V10 = bytes((0x0A, 0x01, 0x00, 0x00, 0x03, 0x00))
# 谷歌 Chromecast 遥控器（Gigaset G-tag 等）只接受交互位 0x02（HTT，按住说话），
# 发送 0x03 会被设备忽略。命令字节来自上游 chromecast_voice.py。
GET_CAPABILITIES_CHROMECAST_V10 = bytes((0x0A, 0x01, 0x00, 0x00, 0x02, 0x03))

OPCODE_AUDIO_STOP = 0x00
OPCODE_AUDIO_START = 0x04
OPCODE_MIC_BUTTON = 0x08
OPCODE_AUDIO_SYNC = 0x0A
OPCODE_CAPS = 0x0B
OPCODE_MIC_OPEN = 0x0C
OPCODE_MIC_CLOSE = 0x0D
OPCODE_KEEPALIVE = 0x0E

DEFAULT_FRAME_SIZE = 120
SUPPORTED_SAMPLE_RATE_HZ = 16000

# 停止后残余音频的冲刷窗口，避免最后一段被截断
AUDIO_STOP_FLUSH_SECONDS = 0.12
# AUDIO_STOP 之后这段时间内到达的音频视为上一段会话的残留，直接丢弃
LATE_AUDIO_GUARD_SECONDS = 0.3


def mic_open_command(version: int) -> bytes:
    """主机 -> 设备：开麦。"""

    if version >= 0x0100:
        return bytes((0x0C, 0x00))
    return bytes((0x0C, 0x00, 0x00))


def mic_close_command(version: int, session_id: int) -> bytes:
    """主机 -> 设备：关麦。"""

    if version >= 0x0100:
        return bytes((0x0D, session_id & 0xFF))
    return bytes((0x0D,))


@dataclass(frozen=True)
class ATVVCapabilities:
    version: int
    codecs: int
    interaction: int
    frame_size: int
    selected_codec: int
    sample_rate: float
    ptt: bool = False
    htt: bool = False

    @classmethod
    def parse(cls, data: bytes) -> Optional["ATVVCapabilities"]:
        if len(data) < 7 or data[0] != OPCODE_CAPS:
            return None

        version = (data[1] << 8) | data[2]

        if version >= 0x0100:
            codecs = data[3]
            interaction = data[4]
            if codecs == 0 and len(data) >= 9 and (data[4] & 0x03):
                codecs = data[4]
                interaction = 0x03
        else:
            if len(data) < 9:
                return None
            codecs = data[4]
            interaction = 0x00

        frame_size = (data[5] << 8) | data[6]
        selected_codec = 0x02 if (codecs & 0x02) else 0x01
        return cls(
            version=version,
            codecs=codecs,
            interaction=interaction,
            frame_size=frame_size or DEFAULT_FRAME_SIZE,
            selected_codec=selected_codec,
            sample_rate=16000.0 if selected_codec == 0x02 else 8000.0,
            ptt=bool(interaction & 0x01),
            htt=bool(interaction & 0x02),
        )

    @property
    def codec(self) -> int:
        """当前选中的编解码器（0x02 = IMA-ADPCM）。"""

        return self.selected_codec

    @property
    def sample_rate_hz(self) -> float:
        return self.sample_rate

    @property
    def limited_seconds(self) -> Optional[float]:
        """HTT（按住说话）型设备单次录音上限的保守估计。

        谷歌遥控器部分批次约 15 秒后自动 AUDIO_STOP；小米遥控器 2 Pro 为 60 秒。
        真正的上限仍以设备实际发出的 AUDIO_STOP 为准，这里只用于 UI 提示与
        自动收尾。
        """

        return 15.0 if self.htt else None


def valid_chromecast_caps(data: bytes) -> bool:
    """上游 chromecast_voice.py 的 supported_capabilities() 的等价校验。

    Chromecast 遥控器的 CAPS 应答固定为 9 字节：
    0B 01 00 <codecs> <interaction> <frame_hi> <frame_lo> ...
    要求版本 1.0、支持音频（codecs 位 0x02）、交互方式 0x03（PTT|HTT）、
    帧长 1..512 字节。
    """

    if len(data) != 9:
        return False
    if data[:3] != b"\x0b\x01\x00":
        return False
    if not (data[3] & 0x02):
        return False
    if data[4] != 0x03:
        return False
    return 1 <= int.from_bytes(data[5:7], "big") <= 512


class IMAADPCMDecoder:
    """标准 IMA/DVI 4-bit ADPCM 解码器，每字节 2 个采样（高半字节在前）。"""

    _STEP_TABLE = (
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31,
        34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130,
        143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449,
        494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411,
        1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026,
        4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
        11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
        27086, 29794, 32767,
    )
    _INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8)

    def __init__(self) -> None:
        self.predictor = 0
        self.step_index = 0

    def reset(self, predictor: int = 0, step_index: int = 0) -> None:
        self.predictor = min(32767, max(-32768, predictor))
        self.step_index = min(88, max(0, step_index))

    def decode(self, data: bytes) -> List[int]:
        samples: List[int] = []
        append = samples.append
        for byte in data:
            append(self._decode_nibble(byte >> 4))
            append(self._decode_nibble(byte & 0x0F))
        return samples

    def _decode_nibble(self, nibble: int) -> int:
        step = self._STEP_TABLE[self.step_index]
        difference = step >> 3
        if nibble & 1:
            difference += step >> 2
        if nibble & 2:
            difference += step >> 1
        if nibble & 4:
            difference += step

        if nibble & 8:
            self.predictor -= difference
        else:
            self.predictor += difference
        self.predictor = min(32767, max(-32768, self.predictor))

        self.step_index += self._INDEX_TABLE[nibble & 7]
        self.step_index = min(88, max(0, self.step_index))
        return self.predictor


class DCHighPassFilter:
    """去掉 ADPCM 预测器缓慢漂移，不损伤语音频段。"""

    def __init__(self, sample_rate: float = SUPPORTED_SAMPLE_RATE_HZ, cutoff_hz: float = 20.0) -> None:
        if sample_rate <= 0 or cutoff_hz <= 0:
            raise ValueError("sample_rate 与 cutoff_hz 必须为正数")
        self._alpha = math.exp(-2.0 * math.pi * cutoff_hz / sample_rate)
        self.reset()

    def reset(self) -> None:
        self._previous_input = 0.0
        self._previous_output = 0.0
        self._initialized = False

    def process(self, samples: Sequence[int]) -> List[int]:
        if not samples:
            return []
        if not self._initialized:
            self._previous_input = float(samples[0])
            self._initialized = True

        filtered: List[int] = []
        for sample in samples:
            current = float(sample)
            output = current - self._previous_input + self._alpha * self._previous_output
            self._previous_input = current
            self._previous_output = output
            filtered.append(min(32767, max(-32768, int(round(output)))))
        return filtered


def postprocess(samples: Sequence[int], gain_db: float = 10.0) -> List[int]:
    """3 抽头平滑 + 增益 + 软限幅（tanh），与上游 PCMPostprocessor 行为一致且避免硬削波爆音。"""

    if not samples:
        return []

    filtered = list(samples)
    if len(samples) >= 3:
        for index in range(1, len(samples) - 1):
            filtered[index] = (
                samples[index - 1] + 2 * samples[index] + samples[index + 1]
            ) >> 2

    finite_gain_db = gain_db if gain_db == gain_db and abs(gain_db) != float("inf") else 0.0
    safe_gain_db = min(24.0, max(-24.0, finite_gain_db))
    gain = 10.0 ** (safe_gain_db / 20.0)

    knee = 27852.0  # ~85% full scale
    headroom = 32767.0 - knee

    result: List[int] = []
    for value in filtered:
        raw = value * gain
        abs_raw = abs(raw)
        if abs_raw > knee:
            limited = knee + headroom * math.tanh((abs_raw - knee) / headroom)
            raw = limited if raw >= 0.0 else -limited
        scaled = int(round(raw))
        result.append(min(32767, max(-32768, scaled)))
    return result


class FrameAccumulator:
    """把任意分片的 BLE 通知重新切成固定长度的编码帧。"""

    def __init__(self) -> None:
        self._pending = bytearray()
        self._pending_origins: List[Optional[int]] = []

    def append(self, data: bytes, frame_size: int) -> List[bytes]:
        return [frame for frame, _origin in self.append_with_origin(data, frame_size, origin=None)]

    def append_with_origin(
        self,
        data: bytes,
        frame_size: int,
        *,
        origin: Optional[int],
    ) -> List[Tuple[bytes, Optional[int]]]:
        if frame_size <= 0:
            return []
        self._pending.extend(data)
        self._pending_origins.extend([origin] * len(data))
        frames: List[Tuple[bytes, Optional[int]]] = []
        while len(self._pending) >= frame_size:
            frame_origins = self._pending_origins[:frame_size]
            numeric_origins = [item for item in frame_origins if item is not None]
            frames.append(
                (
                    bytes(self._pending[:frame_size]),
                    min(numeric_origins) if numeric_origins else None,
                )
            )
            del self._pending[:frame_size]
            del self._pending_origins[:frame_size]
        return frames

    def reset(self) -> None:
        self._pending.clear()
        self._pending_origins.clear()
