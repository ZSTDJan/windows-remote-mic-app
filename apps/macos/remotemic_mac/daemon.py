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
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, FrozenSet, Optional

import numpy as np

from . import actions, audio, ble, devices, events, hid, mapping, transcribe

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
        on_pcm=None,
        on_state=None,
        on_device_voice=None,
    ) -> None:
        self.device_id = device_id
        self.address = address
        self.gain_db = gain_db
        self.on_pcm = on_pcm or (lambda pcm: None)
        self.on_state = on_state or (lambda state: None)
        self.on_device_voice = on_device_voice or (lambda event: None)
        self._chromecast = device_id == devices.CHROMECAST_REMOTE

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client: Optional[object] = None
        self._caps = None
        self._connected = False
        self._stop = threading.Event()
        self._pending_open = False
        self.state = "idle"

    # -------------------------------------------------------------- 生命周期

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="ble-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)

    @property
    def connected(self) -> bool:
        return self._connected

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

    async def _main(self) -> None:
        while not self._stop.is_set():
            if self._client is None:
                await self._connect_once()
                if self._client is None:
                    await asyncio.sleep(5.0)
                    continue
            await asyncio.sleep(0.5)

    async def _connect_once(self) -> None:
        try:
            target = await asyncio.wait_for(
                ble.find_remote(device_id=self.device_id, address=self.address, timeout=10.0),
                timeout=15.0,
            )
        except asyncio.TimeoutError:
            log.warning(
                "蓝牙扫描超时（15 秒无响应）：多半是尚未授予蓝牙权限。"
                "请到 系统设置 → 隐私与安全性 → 蓝牙 里允许 RemoteMic，程序会自动重试"
            )
            return
        except Exception as exc:
            log.warning("BLE 扫描失败: %s（蓝牙权限未授予？在系统设置里允许本程序使用蓝牙）", exc)
            return
        if target is None:
            log.info("没有扫描到 %s 遥控器，5 秒后重试", self.device_id)
            return

        address = str(target.get("address"))
        log.info("连接 BLE 遥控器 %s (%s)", target.get("name") or "?", address)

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
            gain_db=self.gain_db,
            variant="chromecast" if self._chromecast else "xiaomi",
        )
        try:
            await client.connect()
        except Exception as exc:
            log.warning("BLE 连接失败: %s", exc)
            try:
                await client.close()
            except Exception:
                pass
            return

        self._client = client
        self._connected = True
        self.state = "connected"
        self.on_state("connected")
        log.info("BLE 已连接，语音链路就绪")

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
        self.started_at = 0.0
        self.stats = audio.SessionStats()
        self._wav: Optional[audio.WavSink] = None
        self._sink: Optional[audio.Sink] = None
        self._lock = threading.Lock()
        self._frames = 0

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at if self.recording else 0.0

    def start(self) -> bool:
        cfg = self.daemon.config.voice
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

        self.recording = True
        self.daemon.link.request_mic(True)
        log.info("开始录音 → %s (%s)", cfg.sink, self.path.name)
        return True

    def write_pcm(self, pcm: np.ndarray) -> None:
        if pcm.size == 0:
            return
        with self._lock:
            self.stats.frames += 1
            self.stats.samples += int(pcm.size)
            peak = int(np.abs(pcm).max())
            if peak > self.stats.peak:
                self.stats.peak = peak
            if self._sink is not None:
                self._sink.write(pcm)
            if self._wav is not None:
                self._wav.write(pcm)
            self._frames += 1

    def stop(self) -> dict:
        if not self.recording:
            return {}
        self.recording = False
        self.daemon.link.request_mic(False)
        self.stats.ended_at = time.monotonic()

        with self._lock:
            for sink in (self._sink, self._wav):
                if sink is not None:
                    try:
                        sink.close()
                    except Exception as exc:
                        log.warning("关闭音频输出失败: %s", exc)
            self._sink = None
            self._wav = None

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
            on_pcm=self._on_pcm,
            on_state=lambda state: None,
            on_device_voice=self._on_device_voice,
        )
        self._queue: "queue.Queue[FrozenSet[str]]" = queue.Queue(maxsize=256)
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._hid_reader: Optional[hid.HidReader] = None
        self._hid_device: Optional[hid.HidDeviceInfo] = None
        self._hid_thread: Optional[threading.Thread] = None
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
        if self._hid_reader is not None:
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

    def status(self) -> dict:
        device = self._hid_device
        return {
            "running": self.running,
            "dry_run": self.dry_run,
            "config": str(self.config.path),
            "device": self.config.device,
            "hid": {
                "connected": bool(self._hid_reader and self._hid_reader.running),
                "name": (device.product_name if device else ""),
                "path": (device.path.hex() if device else ""),
                "reports": self.hid_reports,
            },
            "ble": {
                "connected": self.link.connected,
                "caps": self.link.caps_summary,
            },
            "voice": {
                "recording": self.voice.recording,
                "elapsed": round(self.voice.elapsed, 1),
                "sink": self.config.voice.sink,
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
        self.router.update_plans(self.config.plans())
        self.link.gain_db = self.config.voice.gain_db
        self._config_mtime = _mtime(self.config.path)
        log.info("配置已重载: %s", self.config.path)
        return True

    # ------------------------------------------------------------- HID 监管线程

    def _hid_loop(self) -> None:
        # Chromecast 遥控器同样需要 HID（方向键等）和 ATVV（语音键）两条通道
        while not self._stop.is_set():
            if self._hid_reader is not None and self._hid_reader.running:
                time.sleep(0.5)
                continue

            if not hid.available():
                log.error("缺少 hidapi：pip install hidapi，然后重启本程序")
                time.sleep(30.0)
                continue

            info = hid.pick_device(self.config.device)
            if info is None:
                log.info("未发现 %s 遥控器（配对了但未连接？按任意键唤醒遥控器）", self.config.device)
                time.sleep(3.0)
                continue

            self._hid_device = info
            reader = hid.HidReader(
                info,
                on_buttons=self._enqueue_buttons,
                on_error=lambda message: log.warning("HID: %s", message),
                on_report=self._count_report,
            )
            try:
                reader.start()
            except Exception as exc:
                log.error("启动 HID 读取失败: %s", exc)
                time.sleep(3.0)
                continue
            self._hid_reader = reader
            log.info(
                "HID 已连接: %s VID=0x%04X PID=0x%04X",
                info.product_name or "(无名)", info.vendor_id, info.product_id,
            )

    def _count_report(self, _report: bytes) -> None:
        self.hid_reports += 1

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

    # ------------------------------------------------------------------ 转写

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
