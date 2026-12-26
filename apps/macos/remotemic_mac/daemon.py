"""守护进程：把 HID 按键、手势、动作执行、ATVV 语音串成一条链路。

线程布局（每个职责一个线程，逻辑状态只在 worker 线程里改）：

* ``worker``      —— 消费按键边沿、跑手势时钟、执行动作、管理录音会话；
* ``hid-reader``  —— 读遥控器原始报告（``hid.HidReader``），只往队列里塞按键集合；
* ``ble-loop``    —— 一个 asyncio 事件循环，负责 BLE 连接与 ATVV 开麦/关麦；
* 转写与打字      —— 每次录音结束起一个一次性线程，绝不阻塞主循环。
"""

from __future__ import annotations

import asyncio
import logging
import queue
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional

import numpy as np

from . import actions, audio, ble, btlog, devices, events, hid, mapping, transcribe

LOG_DIR = Path.home() / "Library" / "Logs" / "remotemic-mac"
VOICE_DIR = LOG_DIR / "voice"
STATE_DIR = Path.home() / ".local" / "state" / "remotemic-mac"

log = logging.getLogger("remotemic")


def setup_logging(verbose: bool = True, to_file: bool = True) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")

    if to_file:
        from logging.handlers import RotatingFileHandler

        handler = RotatingFileHandler(LOG_DIR / "remotemic.log", maxBytes=1_000_000, backupCount=3)
        handler.setFormatter(formatter)
        log.addHandler(handler)

    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    log.addHandler(stream)

    if verbose:
        log.info("日志文件: %s", LOG_DIR / "remotemic.log")
    return LOG_DIR / "remotemic.log"


# --------------------------------------------------------------------------- 语音链路


class VoiceLink:
    """BLE/ATVV 语音链路；对外暴露线程安全的 request_mic，以及设备发起录音时的 on_device_voice。

    * 小米遥控器 2 Pro：主机写 MIC_OPEN 开麦（``device_initiated=False``）；
    * Chromecast 遥控器：遥控器按住语音键时自己在 CONTROL 上发 AUDIO_START，
      松开发 AUDIO_STOP，主机只收流并回 MIC_CLOSE（``device_initiated=True``）。
      这些状态经 ``on_device_voice("started" | "stopped" | "disconnected")`` 通知守护进程。
    """

    def __init__(
        self,
        device_id: str,
        address: Optional[str] = None,
        gain_db: float = 10.0,
        voice_mode: str = "hold",
        on_pcm=None,
        on_state=None,
        on_device_voice=None,
    ) -> None:
        self.device_id = device_id
        self.address = address
        self._gain_db = gain_db
        self._voice_mode = voice_mode if voice_mode in ("hold", "toggle") else "hold"
        self.on_pcm = on_pcm or (lambda pcm: None)
        self.on_state = on_state or (lambda state: None)
        self.on_device_voice = on_device_voice or (lambda event: None)
        self._chromecast = device_id == devices.CHROMECAST_REMOTE

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client: Optional[object] = None
        self._caps = None
        self._connected = False
        self._connected_address: Optional[str] = None
        self._stop = threading.Event()
        self._wake: Optional[asyncio.Event] = None
        self._force_reconnect = False
        self._paused_until = 0.0
        self._pending_open = False
        self._missed_scans = 0
        self._last_nudge_at = 0.0
        self.state = "idle"

    @property
    def gain_db(self) -> float:
        return self._gain_db

    @gain_db.setter
    def gain_db(self, value: float) -> None:
        self._gain_db = value
        client = self._client
        if client is not None and hasattr(client, "gain_db"):
            client.gain_db = value

    @property
    def voice_mode(self) -> str:
        return self._voice_mode

    @voice_mode.setter
    def voice_mode(self, value: str) -> None:
        mode = value if value in ("hold", "toggle") else "hold"
        self._voice_mode = mode
        client = self._client
        if client is not None and hasattr(client, "voice_mode"):
            client.voice_mode = mode

    # -------------------------------------------------------------- 生命周期

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ble-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        loop = self._loop
        wake = self._wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass
        thread = self._thread
        if thread is not None:
            thread.join(timeout=4.0)

    def nudge_reconnect(self, *, resume_if_paused: bool = False) -> None:
        """唤醒 BLE 线程立即重试连接（如刚检测到 HID 按键唤醒遥控器）。"""

        if resume_if_paused:
            self._paused_until = 0.0
        if self._connected or self._stop.is_set():
            return
        if time.monotonic() < self._paused_until:
            return
        now = time.monotonic()
        if now - self._last_nudge_at < 1.5:
            return
        self._last_nudge_at = now
        self._missed_scans = 0
        loop = self._loop
        wake = self._wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    def pause_for_pairing(self, seconds: float = 120.0) -> None:
        """暂时断开并暂停 BLE 自动连接，让系统设置 → 蓝牙 完成加密配对（创建 HID 设备）。"""

        if self._stop.is_set():
            return
        self._paused_until = time.monotonic() + max(1.0, float(seconds))
        self._force_reconnect = True
        self._missed_scans = 0
        log.info("暂停 BLE 自动连接 %.0f 秒，以便在系统设置 → 蓝牙 中完成配对", seconds)
        loop = self._loop
        wake = self._wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    def force_reconnect(self) -> None:
        """断开当前 BLE 连接并立即重新连接。"""

        if self._stop.is_set():
            return
        self._paused_until = 0.0
        self._force_reconnect = True
        self._missed_scans = 0
        loop = self._loop
        wake = self._wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def connected_address(self) -> Optional[str]:
        return self._connected_address if self._connected else None

    @property
    def device_initiated(self) -> bool:
        """录音是否由遥控器发起（Chromecast 按住说话）。"""

        return self._chromecast

    @property
    def caps_summary(self) -> str:
        caps = self._caps
        if caps is None:
            return "未协商"
        return f"{caps.sample_rate_hz}Hz frame={caps.frame_size} v{caps.version:04X}"

    # ---------------------------------------------------------------- 线程入口

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main())
        except Exception as exc:  # pragma: no cover - 防御
            if not self._stop.is_set():
                log.error("BLE 线程异常退出: %s", exc)
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()

    async def _wait_wake(self, seconds: float) -> None:
        wake = self._wake
        if wake is None:
            await asyncio.sleep(seconds)
            return
        wake.clear()
        if self._stop.is_set() or self._force_reconnect:
            return
        try:
            await asyncio.wait_for(wake.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        self._connected = False
        self._connected_address = None
        self._pending_open = False
        if client is not None:
            try:
                await client.close()
            except Exception:
                pass

    async def _main(self) -> None:
        self._wake = asyncio.Event()
        backoff_steps = (2.0, 5.0, 10.0)
        try:
            while not self._stop.is_set():
                if self._force_reconnect:
                    self._force_reconnect = False
                    await self._close_client()
                    self.state = "disconnected"
                    continue
                remaining_pause = self._paused_until - time.monotonic()
                if remaining_pause > 0:
                    await self._wait_wake(min(remaining_pause, 1.0))
                    continue
                if self._client is None:
                    await self._connect_once()
                    if self._stop.is_set():
                        break
                    if self._client is None:
                        delay = backoff_steps[min(max(0, self._missed_scans - 1), len(backoff_steps) - 1)]
                        await self._wait_wake(delay)
                        continue
                await self._wait_wake(0.5)
        finally:
            await self._close_client()

    async def _connect_once(self) -> None:
        connected_only = bool(sys.platform == "darwin" and self._chromecast and not self.address)
        try:
            target = await asyncio.wait_for(
                ble.find_remote(
                    device_id=self.device_id,
                    address=self.address,
                    timeout=10.0,
                    connected_only=connected_only,
                ),
                timeout=15.0,
            )
        except asyncio.TimeoutError:
            self._missed_scans += 1
            log_fn = log.warning if self._missed_scans == 1 or self._missed_scans % 10 == 0 else log.debug
            log_fn(
                "蓝牙扫描超时（15 秒无响应）：多半是尚未授予蓝牙权限。"
                "请到 系统设置 → 隐私与安全性 → 蓝牙 里允许 RemoteMic，程序会自动重试"
            )
            return
        except Exception as exc:
            self._missed_scans += 1
            log_fn = log.warning if self._missed_scans == 1 or self._missed_scans % 10 == 0 else log.debug
            log_fn("BLE 扫描失败: %s（蓝牙权限未授予？在系统设置里允许本程序使用蓝牙）", exc)
            return
        if target is None:
            self._missed_scans += 1
            if self._missed_scans == 1:
                if connected_only:
                    log.info(
                        "等待 %s 在「系统设置 → 蓝牙」中完成配对并连接（配对后按任意键唤醒，本程序不会抢连未配对遥控器）",
                        self.device_id,
                    )
                else:
                    log.info("没有发现 %s 遥控器（配对后按任意键唤醒），将在后台静默重试", self.device_id)
            else:
                log.debug("仍未发现 %s 遥控器（第 %d 次）", self.device_id, self._missed_scans)
            return

        address = str(target.get("address"))
        conn_hint = "系统已连接" if target.get("connected") else "广播发现"
        log.info("连接 BLE 遥控器 %s (%s, %s)", target.get("name") or "?", address, conn_hint)

        from .atvv_client import AtvvClient, VoiceEvents

        voice_events = VoiceEvents(
            on_caps=self._handle_caps,
            on_pcm=self.on_pcm,
            on_audio_state=self._handle_audio_state,
            on_mic_button=lambda pressed: log.info("设备侧语音键事件: %s", "down" if pressed else "up"),
            on_log=lambda message: log.debug("ATVV: %s", message),
        )
        client = AtvvClient(
            address,
            voice_events,
            gain_db=self._gain_db,
            variant="chromecast" if self._chromecast else "xiaomi",
            ble_device=target.get("ble_device"),
            voice_mode=self._voice_mode,
        )
        try:
            await client.connect()
        except Exception as exc:
            self._missed_scans += 1
            log.warning("BLE 连接失败: %s", exc)
            try:
                await client.close()
            except Exception:
                pass
            return

        self._missed_scans = 0
        self._client = client
        self._connected = True
        self._connected_address = address
        self.state = "connected"
        self.on_state("connected")
        log.info("BLE 已连接，语音链路就绪（mode=%s）", self._voice_mode)

        if self._pending_open:
            await self._open_mic()

    # ------------------------------------------------------------------ 拟真控制

    def request_mic(self, opened: bool) -> None:
        loop = self._loop
        if loop is None:
            log.warning("BLE 线程未启动，忽略开麦请求")
            return
        self._pending_open = opened
        if opened:
            asyncio.run_coroutine_threadsafe(self._open_mic(), loop)
        else:
            asyncio.run_coroutine_threadsafe(self._close_mic(), loop)

    async def _open_mic(self) -> None:
        client = self._client
        if client is None:
            log.warning("BLE 未连接，无法开麦")
            return
        if self._chromecast:
            # 遥控器已开始推流；主机不能发 MIC_OPEN，只记录状态
            self.state = "recording"
            self.on_state("recording")
            return
        try:
            await client.open_mic()
            self.state = "recording"
            self.on_state("recording")
        except Exception as exc:
            log.error("开麦失败: %s", exc)

    async def _close_mic(self) -> None:
        client = self._client
        if client is None:
            return
        try:
            await client.close_mic()
        except Exception as exc:
            log.warning("关麦失败: %s", exc)
        finally:
            self.state = "connected"
            self.on_state("closed")

    # ------------------------------------------------------------------ 回调

    def _handle_caps(self, caps) -> None:
        self._caps = caps

    def _handle_audio_state(self, state: str) -> None:
        if state == "disconnected":
            self._connected = False
            self._connected_address = None
            self._client = None
            self.state = "disconnected"
            self._pending_open = False
            if self._chromecast:
                # 断开时可能正在录音：让守护进程把当前 WAV 正常收尾
                self.on_device_voice("disconnected")
            return
        if self._chromecast:
            if state == "started":
                self.on_device_voice("started")
            elif state == "stopped":
                self.on_device_voice("stopped")


# --------------------------------------------------------------------------- 语音会话


class VoiceSession:
    """一次“按住说话”的完整生命周期：开麦 → 收 PCM → 关麦 → 落盘 → 转写。"""

    def __init__(self, daemon: "Daemon") -> None:
        self.daemon = daemon
        self.recording = False
        self.path: Optional[Path] = None
        self.last_wav_path: Optional[Path] = None
        self.started_at = 0.0
        self.stats = audio.SessionStats()
        self._wav: Optional[audio.WavSink] = None
        self._sink: Optional[audio.Sink] = None
        self._lock = threading.Lock()
        self._frames = 0
        self._session_seq = 0

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at if self.recording else 0.0

    def start(self) -> bool:
        cfg = self.daemon.config.voice
        with self._lock:
            self._session_seq += 1
        self.stats = audio.SessionStats(started_at=time.monotonic())
        self.started_at = self.stats.started_at
        self._frames = 0

        VOICE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = VOICE_DIR / f"{stamp}.wav"

        effective_sink = cfg.sink
        try:
            if cfg.sink == "blackhole":
                try:
                    self._sink = audio.make_sink("blackhole", cfg.blackhole_name)
                    self._sink.open()
                except Exception as exc:
                    # 没装 BlackHole（或虚拟声卡没出现）时不静默丢语音：退化为 WAV 落盘，
                    # 至少保住录音，装了 BlackHole 后重启自动恢复虚拟麦克风输出。
                    log.error(
                        "打开 BlackHole 失败: %s。请安装虚拟声卡：brew install --cask blackhole-2ch，"
                        "装完执行 sudo killall coreaudiod 再重启 RemoteMic",
                        exc,
                    )
                    self._sink = audio.WavSink(self.path)
                    self._sink.open()
                    effective_sink = "wav"
                    log.warning("本次语音改为 WAV 落盘: %s", self.path)
            elif cfg.sink == "wav":
                self._sink = audio.WavSink(self.path)
                self._sink.open()
            else:
                self._sink = audio.NullSink()
                self._sink.open()
        except Exception as exc:
            log.error("打开音频输出失败: %s", exc)
            self._sink = None
            return False

        # 需要转写时，无论主 sink 是什么都另外留一份 WAV（主 sink 已是 WAV 时不重复写）
        if cfg.transcribe and effective_sink != "wav":
            self._wav = audio.WavSink(self.path)
            self._wav.open()

        if effective_sink == "wav" or self._wav is not None:
            self.last_wav_path = self.path

        self.recording = True
        self.daemon.link.request_mic(True)
        sync_hotkey = getattr(self.daemon, "_sync_voice_hotkey", None)
        if sync_hotkey is not None:
            sync_hotkey(True)
        log.info("开始录音 → %s (%s)", effective_sink, self.path.name)
        return True

    def write_pcm(self, pcm: np.ndarray) -> None:
        if pcm.size == 0:
            return
        with self._lock:
            self.stats.add(pcm)
            if self._sink is not None:
                self._sink.write(pcm)
            if self._wav is not None:
                self._wav.write(pcm)
            self._frames += 1

    def _prune_old_wavs(self, keep_count: int, protect: Optional[Path]) -> None:
        if keep_count <= 0:
            return
        try:
            files = sorted(
                (p for p in VOICE_DIR.glob("*.wav") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[keep_count:]:
                if protect is not None and old == protect:
                    continue
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def stop(self) -> dict:
        if not self.recording:
            return {}
        self.recording = False
        sync_hotkey = getattr(self.daemon, "_sync_voice_hotkey", None)
        self.daemon.link.request_mic(False)
        self.stats.ended_at = time.monotonic()

        drain_sink: Optional[audio.Sink] = None
        with self._lock:
            expected_seq = self._session_seq
            # WAV 必须同步关闭，保证 stop() 返回后文件立即可读 / 可转写
            if self._wav is not None:
                try:
                    self._wav.close()
                except Exception as exc:
                    log.warning("关闭 WAV 输出失败: %s", exc)
                self._wav = None
            sink, self._sink = self._sink, None
            if sink is not None:
                if isinstance(sink, audio.BlackHoleSink):
                    # BlackHoleSink.close() 会淡出并排空尾部缓冲，放后台线程避免阻塞 ble-loop
                    drain_sink = sink
                else:
                    try:
                        sink.close()
                    except Exception as exc:
                        log.warning("关闭音频输出失败: %s", exc)

        if drain_sink is not None:
            def _close_bg(s: audio.Sink, seq: int) -> None:
                try:
                    s.close()
                except Exception as exc:
                    log.warning("关闭 BlackHole 输出失败: %s", exc)
                finally:
                    # 等尾部音频排空写入 BlackHole 后再松开语音热键，避免吞尾音
                    if sync_hotkey is not None and self._session_seq == seq:
                        sync_hotkey(False)

            threading.Thread(
                target=_close_bg,
                args=(drain_sink, expected_seq),
                name="audio-drain",
                daemon=True,
            ).start()
        elif sync_hotkey is not None:
            sync_hotkey(False)

        summary = self.stats.summary()
        log.info(
            "录音结束: %.2fs, %d 帧, peak=%d, rms=%.0f, 判定=%s",
            summary["seconds"], summary["frames"], summary["peak"], summary["rms"], summary["verdict"],
        )
        if summary["verdict"] != "signal":
            log.warning(
                "没有检测到有效语音（%s）。排查：遥控器是否真的开麦、"
                "sink 是否写进了 BlackHole、增益是否太小。", summary["verdict"],
            )

        cfg = self.daemon.config.voice
        keep_count = getattr(cfg, "keep_wav_count", 0)
        if keep_count:
            self._prune_old_wavs(keep_count, protect=self.path if cfg.transcribe else None)

        if cfg.transcribe and self.path is not None:
            threading.Thread(
                target=self.daemon.run_transcription,
                args=(self.path,),
                name="transcribe",
                daemon=True,
            ).start()
        return summary


# --------------------------------------------------------------------------- 主守护


@dataclass
class Daemon:
    config_path: Optional[Path] = None
    dry_run: bool = False
    verbose: bool = True

    def __post_init__(self) -> None:
        self.config: mapping.MappingConfig = mapping.MappingConfig.load(self.config_path)
        if not self.config.path.exists():
            # 首次运行把默认配置（Chromecast 遥控器）落盘，方便用户直接编辑和查看
            try:
                saved = self.config.save()
                log.info("已生成默认配置: %s", saved)
            except OSError as exc:
                log.warning("无法保存默认配置 %s: %s", self.config.path, exc)
        self.executor = actions.Executor(dry_run=self.dry_run, verbose=self.verbose)
        self.detector = events.EdgeDetector()
        self.router = events.GestureRouter(self.config.plans(), self.config.gesture_options())
        self.voice = VoiceSession(self)
        self.link = VoiceLink(
            device_id=self.config.device,
            gain_db=self.config.voice.gain_db,
            voice_mode=self.config.voice.mode,
            on_pcm=self._on_pcm,
            on_state=lambda state: None,
            on_device_voice=self._on_device_voice,
        )
        self._queue: "queue.Queue[FrozenSet[str]]" = queue.Queue(maxsize=256)
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._hid_reader: Optional[hid.HidReader] = None
        self._hid_readers: List[hid.HidReader] = []
        self._hid_buttons_by_reader: Dict[int, FrozenSet[str]] = {}
        self._hid_device: Optional[hid.HidDeviceInfo] = None
        self._hid_thread: Optional[threading.Thread] = None
        self._hid_miss_logged = False
        self._unknown_hid_logged = 0
        self._btlog_reader: Optional[btlog.BtLogReader] = None
        self._btlog_buttons: FrozenSet[str] = frozenset()
        self.btlog_reports = 0
        self._btlog_private_masked = False
        self._hotkey_active = False
        self._last_bh_check = 0.0
        self._bh_status: Dict[str, object] = {"installed": False, "input_name": "", "is_default": False}
        self._config_mtime = 0.0
        self._last_config_check = 0.0
        self._last_voice_toggle = False
        self.action_count = 0
        self.hid_reports = 0
        self.last_voice_summary: dict = {}
        self.started_at = time.time()

    # ------------------------------------------------------------- 生命周期

    def start(self) -> None:
        self._config_mtime = _mtime(self.config.path)
        self._worker = threading.Thread(target=self._loop, name="worker", daemon=True)
        self._worker.start()
        self._hid_thread = threading.Thread(target=self._hid_loop, name="hid-supervisor", daemon=True)
        self._hid_thread.start()
        self.link.start()
        self._sync_btlog_reader()
        log.info(
            "已启动：设备=%s，配置=%s，dry-run=%s",
            self.config.device, self.config.path, self.dry_run,
        )
        if not actions.accessibility_trusted():
            log.warning(
                "未获得“辅助功能”权限：按键会被系统丢弃。请到 系统设置 → 隐私与安全性 → 辅助功能 "
                "里勾选本程序（或运行它的终端/iTerm）。"
            )

    def stop(self) -> None:
        self._stop.set()
        reader, self._btlog_reader = self._btlog_reader, None
        if reader is not None:
            reader.stop()
        self._btlog_buttons = frozenset()
        for reader in list(self._hid_readers):
            reader.stop()
        if self._hid_reader is not None and self._hid_reader not in self._hid_readers:
            self._hid_reader.stop()
        if self.voice.recording:
            self.voice.stop()
        self.link.stop()
        for thread in (self._worker, self._hid_thread):
            if thread is not None:
                thread.join(timeout=1.5)

    @property
    def running(self) -> bool:
        return not self._stop.is_set()

    # ------------------------------------------------------------- 状态快照

    def _blackhole_status(self) -> Dict[str, object]:
        now = time.monotonic()
        if now - self._last_bh_check < 5.0:
            return self._bh_status
        self._last_bh_check = now
        name = self.config.voice.blackhole_name
        try:
            out_dev = audio.find_output_device(name)
            in_dev = audio.find_input_device(name)
            default_in = audio.default_input_device() if in_dev is not None else None
            is_default = bool(
                default_in is not None and name.casefold() in str(default_in.get("name", "")).casefold()
            )
            self._bh_status = {
                "installed": out_dev is not None,
                "input_name": str(in_dev["name"]) if in_dev is not None else "",
                "is_default": is_default,
            }
        except Exception:
            self._bh_status = {"installed": False, "input_name": "", "is_default": False}
        return self._bh_status

    def status(self) -> dict:
        device = self._hid_device
        hid_connected = any(r.running for r in self._hid_readers) or bool(
            self._hid_reader and self._hid_reader.running
        )
        return {
            "running": self.running,
            "dry_run": self.dry_run,
            "config": str(self.config.path),
            "device": self.config.device,
            "hid": {
                "connected": hid_connected,
                "name": (device.product_name if device else ""),
                "path": (device.path.hex() if device else ""),
                "reports": self.hid_reports,
            },
            "ble": {
                "connected": self.link.connected,
                "caps": self.link.caps_summary,
            },
            "btlog": {
                "enabled": self.config.bt_log_recovery,
                "running": bool(self._btlog_reader and self._btlog_reader.running),
                "reports": self.btlog_reports,
                "private_masked": self._btlog_private_masked,
                "target_uuid": self.link.connected_address or "",
            },
            "blackhole": dict(self._blackhole_status()),
            "voice": {
                "recording": self.voice.recording,
                "elapsed": round(self.voice.elapsed, 1),
                "sink": self.config.voice.sink,
                "mode": self.config.voice.mode,
                "last_wav": str(self.voice.last_wav_path) if self.voice.last_wav_path else "",
                "last": self.last_voice_summary,
            },
            "actions": self.action_count,
        }

    def reload_config(self) -> bool:
        try:
            self.config = mapping.MappingConfig.load(self.config.path)
        except Exception as exc:
            log.error("重载配置失败，保留旧配置: %s", exc)
            return False
        self.router.options = self.config.gesture_options()
        self.router.update_plans(self.config.plans())
        self.link.gain_db = self.config.voice.gain_db
        self.link.voice_mode = self.config.voice.mode
        self._last_bh_check = 0.0
        self._config_mtime = _mtime(self.config.path)
        self._sync_btlog_reader()
        log.info("配置已重载: %s", self.config.path)
        return True

    def set_bt_log_recovery(self, enabled: bool) -> None:
        self.config.bt_log_recovery = bool(enabled)
        try:
            self.config.save()
            self._config_mtime = _mtime(self.config.path)
        except Exception as exc:
            log.warning("保存 bt_log_recovery 配置失败: %s", exc)
        self._sync_btlog_reader()

    def _sync_btlog_reader(self) -> None:
        want = (
            sys.platform == "darwin"
            and self.config.device == devices.CHROMECAST_REMOTE
            and self.config.bt_log_recovery
            and not self._stop.is_set()
        )
        if want:
            if self._btlog_reader is None or not self._btlog_reader.running:
                self._btlog_private_masked = False
                reader = btlog.BtLogReader(
                    get_target_uuid=lambda: self.link.connected_address,
                    on_buttons=self._on_btlog_buttons,
                    on_report=self._on_btlog_report,
                    on_private_masked=self._on_btlog_private_masked,
                    on_error=lambda message: log.warning("蓝牙日志恢复: %s", message),
                )
                self._btlog_reader = reader
                reader.start()
                log.info("已启动蓝牙日志按键恢复（针对 Chromecast 固件 26.7）")
        else:
            reader, self._btlog_reader = self._btlog_reader, None
            if reader is not None:
                reader.stop()
                log.info("已停止蓝牙日志按键恢复")
            if self._btlog_buttons:
                self._btlog_buttons = frozenset()
                self._enqueue_union_buttons()

    def _on_btlog_buttons(self, buttons: FrozenSet[str]) -> None:
        self._btlog_buttons = buttons
        self._enqueue_union_buttons()

    def _on_btlog_report(self, _report_id: int, _payload: bytes) -> None:
        self.btlog_reports += 1
        if self._btlog_private_masked:
            self._btlog_private_masked = False

    def _on_btlog_private_masked(self) -> None:
        self._btlog_private_masked = True
        log.warning(
            "检测到 BTLEServer 报告内容被脱敏为 <private>；请点击菜单栏「安装蓝牙日志描述文件（修复 26.7 单键）」"
            "并在 系统设置 → 通用 → 设备管理 中批准安装"
        )

    # ------------------------------------------------------------- HID 监管线程

    def _hid_loop(self) -> None:
        # Chromecast 遥控器同样需要 HID（方向键等）和 ATVV（语音键）两条通道
        while not self._stop.is_set():
            alive = [r for r in self._hid_readers if r.running]
            if alive:
                if len(alive) != len(self._hid_readers):
                    self._hid_readers = alive
                    self._hid_reader = alive[0]
                    # 清理已退出接口的按键缓存并重新发送并集，避免卡键
                    alive_ids = {id(r) for r in alive}
                    self._hid_buttons_by_reader = {
                        k: v for k, v in self._hid_buttons_by_reader.items() if k in alive_ids
                    }
                    self._enqueue_union_buttons()
                time.sleep(0.5)
                continue

            if self._hid_readers:
                self._hid_readers = []
                self._hid_reader = None
                self._hid_buttons_by_reader.clear()
                self._enqueue_buttons(frozenset())

            if not hid.available():
                log.error("缺少 hidapi：pip install hidapi，然后重启本程序")
                time.sleep(30.0)
                continue

            infos = hid.pick_devices(self.config.device)
            if not infos:
                if not self._hid_miss_logged:
                    self._hid_miss_logged = True
                    log.info("未发现 %s 遥控器（配对了但未连接？按任意键唤醒遥控器）", self.config.device)
                else:
                    log.debug("仍未发现 %s 遥控器 HID 接口", self.config.device)
                time.sleep(3.0)
                continue

            self._hid_miss_logged = False
            self._hid_device = infos[0]
            readers: List[hid.HidReader] = []
            self._hid_buttons_by_reader.clear()
            for info in infos:
                reader_box: List[hid.HidReader] = []

                def _on_buttons(buttons: FrozenSet[str], box=reader_box) -> None:
                    if box:
                        self._hid_buttons_by_reader[id(box[0])] = buttons
                    self._enqueue_union_buttons()

                reader = hid.HidReader(
                    info,
                    on_buttons=_on_buttons,
                    on_error=lambda message: log.warning("HID: %s", message),
                    on_report=self._count_report,
                    suppress_system_keys=self.config.suppress_system_keys,
                    on_unknown_report=self._log_unknown_hid_report,
                )
                reader_box.append(reader)
                try:
                    reader.start()
                    readers.append(reader)
                except Exception as exc:
                    log.warning("启动 HID 接口失败 (usage_page=0x%04X): %s", info.usage_page, exc)
            if not readers:
                time.sleep(3.0)
                continue
            self._hid_readers = readers
            self._hid_reader = readers[0]
            log.info(
                "HID 已连接: %s VID=0x%04X PID=0x%04X（%d 个接口）",
                infos[0].product_name or "(无名)", infos[0].vendor_id, infos[0].product_id, len(readers),
            )
            self.link.nudge_reconnect(resume_if_paused=True)

    def _log_unknown_hid_report(self, data: bytes) -> None:
        self._unknown_hid_logged += 1
        if self._unknown_hid_logged <= 20:
            log.info("收到未识别的 HID 报告 (%d 字节): %s", len(data), data.hex(" "))
        else:
            log.debug("收到未识别的 HID 报告 (%d 字节): %s", len(data), data.hex(" "))

    def _enqueue_union_buttons(self) -> None:
        merged: set = set(self._btlog_buttons)
        for subset in list(self._hid_buttons_by_reader.values()):
            merged.update(subset)
        self._enqueue_buttons(frozenset(merged))

    def _count_report(self, _report: bytes) -> None:
        self.hid_reports += 1
        if not self.link.connected:
            self.link.nudge_reconnect()

    def _enqueue_buttons(self, buttons: FrozenSet[str]) -> None:
        try:
            self._queue.put_nowait(buttons)
        except queue.Full:
            pass

    # ---------------------------------------------------------------- worker

    def _on_pcm(self, pcm: np.ndarray) -> None:
        if self.voice.recording:
            self.voice.write_pcm(pcm)

    def _on_device_voice(self, event: str) -> None:
        """Chromecast 语音会话由遥控器的 ATVV 通知驱动（在 BLE 线程里回调）。

        * started      —— 收到合法 AUDIO_START：打开音频输出并开始落盘；
        * stopped      —— 收到 AUDIO_STOP：关闭输出、写 MIC_CLOSE、按需转写；
        * disconnected —— BLE 断开：把正在进行的录音正常收尾。
        """

        if event == "started":
            if self.voice.recording:
                log.debug("已在录音，忽略重复的 AUDIO_START")
                return
            if not self.link.connected:
                log.warning("语音链路未就绪（BLE 未连接），忽略本次语音")
                return
            if not self.voice.start():
                log.error("录音启动失败")
        elif event in ("stopped", "disconnected"):
            if event == "disconnected":
                reader = getattr(self, "_btlog_reader", None)
                if reader is not None:
                    reader.clear_buttons()
                if getattr(self, "_btlog_buttons", None):
                    self._btlog_buttons = frozenset()
                    self._enqueue_union_buttons()
            if self.voice.recording:
                if event == "disconnected":
                    log.warning("BLE 断开，正在结束当前录音")
                self.last_voice_summary = self.voice.stop()

    def _loop(self) -> None:
        while not self._stop.is_set():
            now = time.monotonic()
            try:
                buttons = self._queue.get(timeout=0.05)
            except queue.Empty:
                buttons = None
            if buttons is not None:
                self._apply_buttons(buttons, now)

            for fired in self.router.tick(now):
                self._fire(fired.button, fired.trigger)

            if self.voice.recording:
                limit = self.config.voice.max_seconds
                if limit and self.voice.elapsed >= limit:
                    log.warning("录音达到上限 %.1fs，自动停止", limit)
                    self.last_voice_summary = self.voice.stop()

            if now - self._last_config_check > 2.0:
                self._last_config_check = now
                mtime = _mtime(self.config.path)
                if mtime and mtime != self._config_mtime:
                    log.info("检测到配置文件变更，重载")
                    self.reload_config()

    def _apply_buttons(self, buttons: FrozenSet[str], now: float) -> None:
        for edge in self.detector.update(buttons, now):
            binding = self.config.bindings.get(edge.button)
            kind = binding.single.kind if binding else "none"
            if edge.button == "mic" and kind in ("voice_hold", "voice_toggle"):
                self._mic_edge(edge.action, kind)
                continue
            for fired in self.router.feed(edge):
                self._fire(fired.button, fired.trigger)

    def _mic_edge(self, action: str, kind: str) -> None:
        if self.link.device_initiated:
            # Chromecast 的语音键不走 HID：开/关只认 ATVV 的 AUDIO_START / AUDIO_STOP，
            # 不能让 HID 的“抬起”误停正在进行的设备发起录音
            log.debug("Chromecast 语音由遥控器的 ATVV 音频流驱动，忽略 HID 语音键")
            return
        if kind == "voice_hold":
            if action == "down":
                self._start_voice()
            elif action == "up":
                self.last_voice_summary = self.voice.stop()
            return

        # voice_toggle：按一下开，再按一下关
        if action == "down":
            if self.voice.recording:
                self.last_voice_summary = self.voice.stop()
            else:
                self._start_voice()

    def _start_voice(self) -> None:
        if self.voice.recording:
            return
        if self.link.device_initiated:
            # Chromecast 的语音键不走 HID：录音只由遥控器在 ATVV 上发起的流决定
            log.debug("Chromecast 语音由遥控器的 ATVV 音频流驱动，忽略 HID 语音键")
            return
        if not self.link.connected:
            log.warning("语音链路未就绪（BLE 未连接），本次忽略；按键仍可用")
            return
        if not self.voice.start():
            log.error("录音启动失败")

    def _fire(self, button: str, trigger) -> None:
        action = self.config.action_for(button, trigger.value)
        if action is None or action.is_none():
            return
        try:
            self.executor.execute(action)
            self.action_count += 1
            log.debug("按键 %s/%s → %s", button, trigger.value, action.kind)
        except Exception as exc:
            log.warning("执行动作失败 (%s/%s → %s): %s", button, trigger.value, action.kind, exc)

    # ------------------------------------------------------------ 外部触发（自测用）

    def inject(self, button: str, action: str = "down", at: Optional[float] = None) -> None:
        """给自测/模拟用：直接注入一条按键边沿。"""

        now = time.monotonic() if at is None else at
        current = set()
        for edge in self.detector.update({button} if action == "down" else set(), now):
            binding = self.config.bindings.get(edge.button)
            kind = binding.single.kind if binding else "none"
            if edge.button == "mic" and kind in ("voice_hold", "voice_toggle"):
                self._mic_edge(edge.action, kind)
                continue
            for fired in self.router.feed(edge):
                self._fire(fired.button, fired.trigger)

    # ------------------------------------------------------------------ 语音热键同步 & 转写

    def _sync_voice_hotkey(self, started: bool) -> None:
        cfg = self.config.voice
        hotkey = list(getattr(cfg, "hotkey", []) or [])
        if not hotkey:
            return
        mode = getattr(cfg, "hotkey_mode", "toggle")
        label = "+".join(hotkey)
        if started and not self.dry_run and not actions.accessibility_trusted():
            log.warning(
                "未获得“辅助功能”权限，无法替你按下语音热键 %s。"
                "请到 系统设置 → 隐私与安全性 → 辅助功能 中勾选 RemoteMic 并重启",
                label,
            )
        try:
            if started:
                if mode == "hold":
                    self.executor.key_hold(hotkey, down=True)
                    self._hotkey_active = True
                elif mode in ("toggle", "start_only"):
                    self.executor.post_key_combo(hotkey)
                    self._hotkey_active = mode == "toggle"
                self.action_count += 1
                log.info("语音热键同步: %s (按下)", label)
            else:
                if mode == "hold" and self._hotkey_active:
                    self.executor.key_hold(hotkey, down=False)
                    self._hotkey_active = False
                    log.info("语音热键同步: %s (松开)", label)
                elif mode == "toggle" and self._hotkey_active:
                    self.executor.post_key_combo(hotkey)
                    self._hotkey_active = False
                    self.action_count += 1
                    log.info("语音热键同步: %s (松开/再次触发)", label)
        except Exception as exc:
            log.warning("语音热键同步失败 (%s): %s", hotkey, exc)

    def run_transcription(self, wav_path: Path) -> None:
        cfg = self.config.voice
        log.info("开始转写 %s", wav_path.name)
        result = transcribe.transcribe(
            wav_path,
            command_template=cfg.transcribe_command,
            model_path=cfg.transcribe_model,
        )
        if not result.ok:
            log.warning("转写失败: %s", result.error)
            return
        log.info("转写结果: %r", result.text)
        if cfg.type_text and result.text:
            try:
                if getattr(cfg, "type_method", "clipboard") == "clipboard":
                    self.executor.paste_text(result.text)
                else:
                    self.executor.type_text(result.text)
                self.action_count += 1
            except Exception as exc:
                log.error("上屏失败: %s", exc)


def _mtime(path: Path) -> float:
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return 0.0


def run(
    config_path: Optional[Path] = None,
    dry_run: bool = False,
    verbose: bool = True,
    duration: Optional[float] = None,
) -> int:
    """阻塞运行守护进程；duration 用于自测后自动退出。"""

    setup_logging(verbose=verbose)
    daemon = Daemon(config_path=config_path, dry_run=dry_run, verbose=verbose)
    daemon.start()
    if duration:
        time.sleep(duration)
        daemon.stop()
        return 0
    try:
        while daemon.running:
            time.sleep(0.2)
    except KeyboardInterrupt:
        log.info("收到 Ctrl-C，退出")
    finally:
        daemon.stop()
    return 0
