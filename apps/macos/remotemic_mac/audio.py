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


def find_output_device(name_substring: str) -> Optional[dict]:
    needle = name_substring.casefold()
    for device in list_devices():
        if device["outputs"] > 0 and needle in device["name"].casefold():
            return device
    return None


def find_input_device(name_substring: str) -> Optional[dict]:
    needle = name_substring.casefold()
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


class BlackHoleSink(Sink):
    """把 16 kHz 语音重采样后写入 BlackHole（或任意输出设备）。"""

    def __init__(self, device_name: str = "BlackHole", device_index: Optional[int] = None) -> None:
        self.device_name = device_name
        self.device_index = device_index
        self._stream = None
        self._queue: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=64)
        self._target_rate = 48000
        self._ratio = 3.0
        self._lock = threading.Lock()
        self.name = device_name

    def open(self) -> None:
        if sd is None:
            raise RuntimeError("缺少 sounddevice（pip install sounddevice）")

        device = None
        if self.device_index is not None:
            device = sd.query_devices(self.device_index)
            index = self.device_index
        else:
            found = find_output_device(self.device_name)
            if found is None:
                raise RuntimeError(
                    f"找不到输出设备 {self.device_name!r}。请先安装 BlackHole 2ch："
                    "brew install blackhole-2ch，或在配置里改 voice.blackhole_name"
                )
            device = found
            index = found["index"]

        self._target_rate = int(device["default_samplerate"] or 48000)
        self._ratio = self._target_rate / SOURCE_RATE

        def callback(outdata, frames, time_info, status):  # noqa: ANN001
            needed = frames
            written = 0
            while written < needed:
                try:
                    chunk = self._pending.popleft()
                except IndexError:
                    break
                take = min(len(chunk), needed - written)
                outdata[written:written + take, 0] = chunk[:take]
                written += take
                if take < len(chunk):
                    self._pending.appendleft(chunk[take:])
            if written < needed:
                outdata[written:, 0] = 0

        with self._lock:
            self._pending = __import__("collections").deque()
        self._stream = sd.OutputStream(
            samplerate=self._target_rate,
            channels=1,
            dtype="int16",
            device=index,
            blocksize=0,
            callback=callback,
        )
        self._stream.start()

    def write(self, samples: np.ndarray) -> None:
        if samples.size == 0:
            return
        resampled = self._resample(samples)
        with self._lock:
            pending = getattr(self, "_pending", None)
            if pending is None:
                return
            # 控制缓冲上限，避免长按后延迟越来越大
            while sum(len(item) for item in pending) > self._target_rate:
                try:
                    pending.popleft()
                except IndexError:
                    break
            pending.append(resampled)

    def _resample(self, samples: np.ndarray) -> np.ndarray:
        if abs(self._ratio - 1.0) < 1e-6:
            return samples.astype(np.int16)
        out_len = int(round(samples.size * self._ratio))
        if out_len <= 0:
            return np.zeros(0, dtype=np.int16)
        x_old = np.arange(samples.size, dtype=np.float64)
        x_new = np.linspace(0, samples.size - 1, out_len, dtype=np.float64)
        values = np.interp(x_new, x_old, samples.astype(np.float64))
        return np.clip(values, -32768, 32767).astype(np.int16)

    def close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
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
