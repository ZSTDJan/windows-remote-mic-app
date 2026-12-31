"""音频输出：把 ATVV 解码出来的 16 kHz 单声道 PCM 送到能用的地方。

macOS 没有 VB-CABLE，等价物是开源的 **BlackHole 2ch**（``brew install
blackhole-2ch``）。把声音写进 BlackHole 的 *输入* 侧后，任何应用（输入法、
微信、飞书、录音软件）都可以把麦克风选成 **BlackHole 2ch** 来收语音，
这就是“虚拟麦克风”的效果。

也可以选择落盘成 WAV（``sink = "wav"``），配合本地 whisper 转写使用。
"""

from __future__ import annotations

import queue
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import numpy as np

try:
    import sounddevice as sd  # type: ignore
except Exception:  # pragma: no cover
    sd = None  # type: ignore


SOURCE_RATE = 16000


def audio_available() -> bool:
    return sd is not None


def refresh_devices() -> None:
    """重新初始化 PortAudio 设备列表（新装 BlackHole / 切换声卡后可立即感知）。"""

    if sd is None:
        return
    try:
        sd._terminate()
        sd._initialize()
    except Exception:
        pass


def list_devices() -> List[dict]:
    if sd is None:
        return []
    devices = []
    for index, info in enumerate(sd.query_devices()):
        devices.append(
            {
                "index": index,
                "name": info["name"],
                "inputs": info["max_input_channels"],
                "outputs": info["max_output_channels"],
                "rate": info["default_samplerate"],
            }
        )
    return devices


def default_input_device() -> Optional[dict]:
    """返回系统当前默认输入设备信息；没有可用麦克风时返回 None。"""

    if sd is None:
        return None
    try:
        pair = sd.default.device
        idx = pair[0] if isinstance(pair, (tuple, list)) else pair
        if idx is None or int(idx) < 0:
            return None
        info = sd.query_devices(int(idx))
        if info["max_input_channels"] <= 0:
            return None
        return {
            "index": int(idx),
            "name": info["name"],
            "inputs": info["max_input_channels"],
            "outputs": info["max_output_channels"],
            "rate": info["default_samplerate"],
        }
    except Exception:
        return None


def find_output_device(name_substring: str) -> Optional[dict]:
    needle = name_substring.casefold()
    for device in list_devices():
        if device["outputs"] > 0 and needle in device["name"].casefold():
            return device
    refresh_devices()
    for device in list_devices():
        if device["outputs"] > 0 and needle in device["name"].casefold():
            return device
    return None


def find_input_device(name_substring: str) -> Optional[dict]:
    needle = name_substring.casefold()
    for device in list_devices():
        if device["inputs"] > 0 and needle in device["name"].casefold():
            return device
    refresh_devices()
    for device in list_devices():
        if device["inputs"] > 0 and needle in device["name"].casefold():
            return device
    return None


@dataclass
class SessionStats:
    frames: int = 0
    samples: int = 0
    peak: int = 0
    sum_squares: float = 0.0
    started_at: float = 0.0
    ended_at: float = 0.0

    def add(self, samples: np.ndarray) -> None:
        if samples.size == 0:
            return
        self.frames += 1
        self.samples += int(samples.size)
        self.peak = max(self.peak, int(np.abs(samples).max()))
        self.sum_squares += float(np.square(samples.astype(np.float64)).sum())

    def summary(self) -> dict:
        duration = (self.ended_at or time.monotonic()) - self.started_at if self.started_at else 0.0
        rms = (self.sum_squares / self.samples) ** 0.5 if self.samples else 0.0
        if not self.frames:
            verdict = "empty"
        elif duration < 0.4:
            verdict = "too_short"
        elif self.peak < 33:
            verdict = "silent"
        else:
            verdict = "signal"
        return {
            "seconds": round(duration, 2),
            "frames": self.frames,
            "samples": self.samples,
            "peak": self.peak,
            "rms": round(rms, 1),
            "verdict": verdict,
        }


class Sink:
    """音频接收端接口。"""

    name = "null"

    def open(self) -> None:
        pass

    def write(self, samples: np.ndarray) -> None:
        pass

    def close(self) -> None:
        pass


class NullSink(Sink):
    name = "null"


class WavSink(Sink):
    """把一次录音写成 16 kHz 单声道 WAV（喂给 whisper / 自查用）。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._wave: Optional[wave.Wave_write] = None

    def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._wave = wave.open(str(self.path), "wb")
        self._wave.setnchannels(1)
        self._wave.setsampwidth(2)
        self._wave.setframerate(SOURCE_RATE)

    def write(self, samples: np.ndarray) -> None:
        if self._wave is not None and samples.size:
            self._wave.writeframes(samples.astype(np.int16).tobytes())

    def close(self) -> None:
        if self._wave is not None:
            self._wave.close()
            self._wave = None


class _StreamingResampler:
    """跨帧有状态的流式重采样器：消除块边界咔哒声并抑制镜像高频。

    * 整数倍上采样（如 16k -> 48k / 32k）：Hann 窗 sinc 低通多相 FIR 滤波器（每相 DC 增益=1.0）；
    * 非整数倍（如 16k -> 44.1k）：相位连续线性插值；
    * 等采样率：直通。
    """

    def __init__(self, source_rate: int, target_rate: int, taps_per_phase: int = 8) -> None:
        self.source_rate = int(source_rate)
        self.target_rate = int(target_rate)
        ratio = self.target_rate / self.source_rate if self.source_rate > 0 else 1.0
        self._ratio = ratio
        self._mode = "linear"
        self._factor = 1
        self._taps_per_phase = int(taps_per_phase)
        self._phases: Optional[np.ndarray] = None
        self._history: Optional[np.ndarray] = None
        self._step = self.source_rate / self.target_rate if self.target_rate > 0 else 1.0
        self._phase = 0.0
        self._prev_sample: Optional[float] = None

        if abs(ratio - 1.0) < 1e-6:
            self._mode = "identity"
        elif ratio >= 2.0 and abs(ratio - round(ratio)) < 1e-6:
            factor = int(round(ratio))
            self._mode = "polyphase"
            self._factor = factor
            total_taps = self._taps_per_phase * factor
            center = (total_taps - 1) / 2.0
            cutoff = 0.45 / factor
            n = np.arange(total_taps, dtype=np.float64)
            # np.sinc(x) == sin(pi*x)/(pi*x)
            h = np.sinc(2.0 * cutoff * (n - center)) * np.hanning(total_taps)
            phases = np.zeros((factor, self._taps_per_phase), dtype=np.float64)
            for p in range(factor):
                taps = h[p::factor]
                s = float(taps.sum())
                if s != 0.0:
                    taps = taps / s
                # 反转以对齐 [x[n-(T-1)], ..., x[n]] 的滑窗顺序
                phases[p] = taps[::-1]
            self._phases = phases
            self._history = np.zeros(self._taps_per_phase - 1, dtype=np.float64)

    def reset(self) -> None:
        if self._history is not None:
            self._history.fill(0.0)
        self._phase = 0.0
        self._prev_sample = None

    def process(self, samples: np.ndarray) -> np.ndarray:
        if samples.size == 0:
            return np.zeros(0, dtype=np.int16)
        if self._mode == "identity":
            return samples.astype(np.int16, copy=False)
        if self._mode == "polyphase":
            assert self._phases is not None and self._history is not None
            x = samples.astype(np.float64, copy=False)
            ext = np.concatenate((self._history, x))
            # (len(x), taps_per_phase)
            windows = np.lib.stride_tricks.sliding_window_view(ext, self._taps_per_phase)
            # (len(x), factor) -> 按时间交错展开
            out = windows @ self._phases.T
            self._history = ext[-(self._taps_per_phase - 1):].copy()
            return np.clip(np.rint(out.reshape(-1)), -32768, 32767).astype(np.int16)

        # 相位连续线性插值（非整数倍率，如 44100/16000）
        x = samples.astype(np.float64, copy=False)
        if self._prev_sample is None:
            self._prev_sample = float(x[0])
            self._phase = 1.0
        ext = np.concatenate(([self._prev_sample], x))
        n = x.size
        pos = self._phase
        if pos >= n:
            self._phase = pos - n
            self._prev_sample = float(x[-1])
            return np.zeros(0, dtype=np.int16)
        count = int(np.floor((n - pos - 1e-12) / self._step)) + 1
        positions = pos + np.arange(count, dtype=np.float64) * self._step
        # 防止浮点误差越界
        positions = positions[positions < n]
        if positions.size == 0:
            self._phase = pos - n
            self._prev_sample = float(x[-1])
            return np.zeros(0, dtype=np.int16)
        idx = positions.astype(np.int64)
        frac = positions - idx
        vals = ext[idx] * (1.0 - frac) + ext[idx + 1] * frac
        next_pos = positions[-1] + self._step
        self._phase = float(next_pos - n)
        self._prev_sample = float(x[-1])
        return np.clip(np.rint(vals), -32768, 32767).astype(np.int16)


class BlackHoleSink(Sink):
    """把 16 kHz 语音流式重采样后经无锁感环形缓冲写入 BlackHole（或任意输出设备）。"""

    def __init__(self, device_name: str = "BlackHole", device_index: Optional[int] = None) -> None:
        self.device_name = device_name
        self.device_index = device_index
        self._stream = None
        self._target_rate = 48000
        self._channels = 1
        self._ratio = 3.0
        self._resampler = _StreamingResampler(SOURCE_RATE, 48000)
        self._lock = threading.Lock()
        self._ring = np.zeros(48000, dtype=np.int16)
        self._capacity = 48000
        self._read_pos = 0
        self._write_pos = 0
        self._buffered = 0
        self._wrote_any = False
        self._fade_in_done = False
        self.name = device_name

    def _ring_write(self, chunk: np.ndarray) -> None:
        n = int(chunk.size)
        if n <= 0:
            return
        cap = self._capacity
        if n >= cap:
            chunk = chunk[-cap:]
            n = cap
            self._ring[:] = chunk
            self._read_pos = 0
            self._write_pos = 0
            self._buffered = cap
            return
        overflow = (self._buffered + n) - cap
        if overflow > 0:
            self._read_pos = (self._read_pos + overflow) % cap
            self._buffered -= overflow
        end = self._write_pos + n
        if end <= cap:
            self._ring[self._write_pos:end] = chunk
        else:
            first = cap - self._write_pos
            self._ring[self._write_pos:cap] = chunk[:first]
            self._ring[0:n - first] = chunk[first:]
        self._write_pos = end % cap
        self._buffered += n

    def _ring_read(self, out_mono: np.ndarray) -> int:
        needed = int(out_mono.size)
        take = min(needed, self._buffered)
        if take <= 0:
            return 0
        cap = self._capacity
        end = self._read_pos + take
        if end <= cap:
            out_mono[:take] = self._ring[self._read_pos:end]
        else:
            first = cap - self._read_pos
            out_mono[:first] = self._ring[self._read_pos:cap]
            out_mono[first:take] = self._ring[0:take - first]
        self._read_pos = end % cap
        self._buffered -= take
        return take

    def open(self) -> None:
        if sd is None:
            raise RuntimeError("缺少 sounddevice（pip install sounddevice）")

        if self.device_index is not None:
            device = sd.query_devices(self.device_index)
            index = self.device_index
            max_out = int(device.get("max_output_channels") or 1)
            default_rate = device.get("default_samplerate")
        else:
            found = find_output_device(self.device_name)
            if found is None:
                raise RuntimeError(
                    f"找不到输出设备 {self.device_name!r}。请先安装 BlackHole 2ch："
                    "brew install --cask blackhole-2ch，装完执行 sudo killall coreaudiod，"
                    "或在配置里改 voice.blackhole_name"
                )
            index = found["index"]
            max_out = int(found.get("outputs") or 1)
            default_rate = found.get("rate")

        self._target_rate = int(default_rate or 48000)
        self._channels = 2 if max_out >= 2 else 1
        self._ratio = self._target_rate / SOURCE_RATE
        self._resampler = _StreamingResampler(SOURCE_RATE, self._target_rate)
        self._capacity = max(self._target_rate, 48000)
        blocksize = min(512, max(128, self._target_rate // 100))

        with self._lock:
            self._ring = np.zeros(self._capacity, dtype=np.int16)
            self._read_pos = 0
            self._write_pos = 0
            self._buffered = 0
            self._wrote_any = False
            self._fade_in_done = False

        tmp_mono = np.zeros(max(blocksize, 4096), dtype=np.int16)

        def callback(outdata, frames, time_info, status):  # noqa: ANN001
            nonlocal tmp_mono
            if tmp_mono.size < frames:
                tmp_mono = np.zeros(frames, dtype=np.int16)
            buf = tmp_mono[:frames]
            with self._lock:
                taken = self._ring_read(buf)
            if taken > 0:
                outdata[:taken, :] = buf[:taken, None]
            if taken < frames:
                outdata[taken:, :] = 0

        self._stream = sd.OutputStream(
            samplerate=self._target_rate,
            channels=self._channels,
            dtype="int16",
            device=index,
            blocksize=blocksize,
            callback=callback,
        )
        self._stream.start()

    def write(self, samples: np.ndarray) -> None:
        if samples.size == 0:
            return
        resampled = self._resample(samples)
        if resampled.size == 0:
            return
        with self._lock:
            if not self._fade_in_done:
                fade_len = min(resampled.size, max(1, int(self._target_rate * 0.004)))
                ramp = np.linspace(0.0, 1.0, fade_len, dtype=np.float64)
                resampled = resampled.copy()
                resampled[:fade_len] = np.clip(
                    np.rint(resampled[:fade_len].astype(np.float64) * ramp), -32768, 32767
                ).astype(np.int16)
                self._fade_in_done = True
            self._ring_write(resampled)
            self._wrote_any = True

    def _resample(self, samples: np.ndarray) -> np.ndarray:
        return self._resampler.process(samples)

    def close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            with self._lock:
                should_drain = self._wrote_any
                if should_drain:
                    fade_len = max(1, int(self._target_rate * 0.005))
                    tail_silence = max(1, int(self._target_rate * 0.060))
                    # 对尾部极短一段做线性淡出，避免硬切产生咔哒声
                    fade_take = min(fade_len, self._buffered)
                    if fade_take > 0:
                        start = (self._write_pos - fade_take) % self._capacity
                        ramp = np.linspace(1.0, 0.0, fade_take, dtype=np.float64)
                        for offset in range(fade_take):
                            idx = (start + offset) % self._capacity
                            self._ring[idx] = int(round(float(self._ring[idx]) * ramp[offset]))
                    self._ring_write(np.zeros(tail_silence, dtype=np.int16))
            if should_drain:
                deadline = time.monotonic() + 0.45
                while time.monotonic() < deadline:
                    with self._lock:
                        remaining = self._buffered
                    if remaining <= 0:
                        break
                    time.sleep(0.01)
            stream.stop()
            stream.close()
        except Exception:
            pass


def make_sink(kind: str, blackhole_name: str = "BlackHole", wav_path: Optional[Path] = None) -> Sink:
    if kind == "blackhole":
        return BlackHoleSink(blackhole_name)
    if kind == "wav" and wav_path is not None:
        return WavSink(wav_path)
    return NullSink()


def record_microphone(seconds: float = 3.0, device_name: str = "BlackHole") -> dict:
    """自检：从 BlackHole 的 *输出* 侧录一段，确认虚拟声卡链路通。"""

    if sd is None:
        return {"ok": False, "error": "缺少 sounddevice"}
    found = find_input_device(device_name)
    if found is None:
        return {"ok": False, "error": f"找不到输入设备 {device_name!r}（BlackHole 未安装？）"}

    rate = int(found["default_samplerate"] or 48000)
    frames = int(rate * seconds)
    try:
        data = sd.rec(frames, samplerate=rate, channels=1, dtype="int16", device=found["index"])
        sd.wait()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    flat = data.reshape(-1)
    peak = int(np.abs(flat).max()) if flat.size else 0
    return {
        "ok": True,
        "device": found["name"],
        "seconds": seconds,
        "peak": peak,
        "verdict": "silent" if peak < 33 else "signal",
    }
