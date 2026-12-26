"""ATVV 上行语音客户端：连上遥控器，收麦克风音频，把 PCM 交出去。

两种遥控器的 GATT 方向相同（以上游 ``ble_transport_winrt`` 为准）：

    写   TX      AB5E0002  —— 主机 -> 设备：CAPS 请求 / MIC_OPEN / MIC_CLOSE / 保活
    通知 AUDIO   AB5E0003  —— 设备 -> 主机：IMA-ADPCM 音频
    通知 CONTROL AB5E0004  —— 设备 -> 主机：CAPS / AUDIO_START / AUDIO_STOP / ...

但"谁发起录音"不同：

* 小米遥控器 2 Pro（``variant="xiaomi"``，上游 ``atvv_protocol``/``atvv_session``）：
  主机写 MIC_OPEN(0x0C)，设备开始推流；松开时主机写 MIC_CLOSE(0x0D) 并刷完残留帧。
* 谷歌 Chromecast 遥控器（``variant="chromecast"``，上游 ``chromecast_voice``）：
  按住语音键时由**遥控器**在 CONTROL 上发 AUDIO_START ``04 03 02 <stream>``，
  主机只负责准备好音频输出并收流，不能主动发 MIC_OPEN；松开后遥控器发
  AUDIO_STOP ``00 02``，主机再写 MIC_CLOSE ``0D <stream>`` 确认收尾。
  软件开麦（toggle）才会由主机发 ``0C 00``，本客户端不使用该模式。
  长按期间主机每 20 秒发一次保活 ``0E <stream>``（仅当最近 2 秒内仍有音频）。

所有 GATT 写操作串行化，避免与通知回调抢同一个连接。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Optional

import numpy as np

from . import atvv
from .atvv_session import ATVVSession, PcmStats
from .ble import make_client

try:  # bleak 不可用时依然允许导入做单元测试
    from bleak.exc import BleakError  # type: ignore
except Exception:  # pragma: no cover
    BleakError = Exception  # type: ignore

# Chromecast 保活：与上游 chromecast_voice.EXTEND_SECONDS 一致
EXTEND_SECONDS = 20.0
# 只有最近这么久之内收到过音频才值得保活（上游 2 秒窗口）
EXTEND_ACTIVE_WINDOW = 2.0
# CAPS 尚未协商成功时，在保活循环里周期性重试的间隔
CAPS_RETRY_SECONDS = 5.0
# Chromecast toggle（点击开关）模式等待设备回发 04 00 02 00 的超时
TOGGLE_OPEN_TIMEOUT_SECONDS = 3.0


@dataclass
class VoiceEvents:
    on_caps: object = lambda caps: None  # Callable[[ATVVCapabilities], None]
    on_pcm: object = lambda pcm: None  # Callable[[np.ndarray], None]
    on_audio_state: object = lambda state: None  # Callable[[str], None]
    on_mic_button: object = lambda pressed: None  # Callable[[bool], None]
    on_log: object = lambda message: None  # Callable[[str], None]


def valid_chromecast_start(payload: bytes) -> bool:
    """上游 ``chromecast_voice.ChromecastVoice.control`` 对 AUDIO_START 的校验。

    物理按住说话：``04 03 02 <1..128>``（reason=3 HTT，codec=2 IMA-ADPCM）。
    软件开麦流：``04 00 02 00``（本客户端不会主动请求，收到也视为非法的
    unsolicited open）。
    """

    if len(payload) != 4 or payload[2] != 2:
        return False
    return (payload[1] == 3 and 1 <= payload[3] <= 128) or (
        payload[1] == 0 and payload[3] == 0
    )


class AtvvClient:
    def __init__(
        self,
        address: str,
        events: VoiceEvents,
        gain_db: float = 10.0,
        variant: str = "xiaomi",
        *,
        ble_device=None,
        voice_mode: str = "hold",
    ) -> None:
        self.address = address
        self.events = events
        self.variant = variant
        self.chromecast = variant == "chromecast"
        self.voice_mode = voice_mode if voice_mode in ("hold", "toggle") else "hold"
        self._ble_device = ble_device
        self.session = ATVVSession()
        self.session.gain_db = gain_db
        self.caps: Optional[atvv.ATVVCapabilities] = None
        self.stats = PcmStats()
        self._client = None
        self._write_lock = asyncio.Lock()
        self._write_response: Optional[bool] = None
        self._caps_event = asyncio.Event()
        self._mic_open = False
        self._closed = False
        self._frames_in_press = 0
        self._recording_since: Optional[float] = None
        self._recorded_until: Optional[float] = None
        # Chromecast 专有状态
        self._stream: Optional[tuple] = None  # (session_id, reason) 当前流
        self._active_stream_id: Optional[int] = None
        self._pending_close_id: Optional[int] = None
        self._last_audio_at: float = 0.0
        self._next_extend_at: float = 0.0
        self._last_caps_retry_at: float = 0.0
        self._keepalive_task: Optional[asyncio.Task] = None
        self._toggle_opening = False
        self._toggle_timeout_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------ 状态

    @property
    def connected(self) -> bool:
        return bool(self._client is not None and getattr(self._client, "is_connected", False))

    @property
    def mic_open(self) -> bool:
        return self._mic_open

    @property
    def gain_db(self) -> float:
        return self.session.gain_db

    @gain_db.setter
    def gain_db(self, value: float) -> None:
        self.session.gain_db = value

    # ------------------------------------------------------------- 连接/断开

    async def connect(self, timeout: float = 15.0) -> None:
        self._closed = False
        self._write_response = None
        self._stream = None
        self._active_stream_id = None
        self._pending_close_id = None
        self._toggle_opening = False
        if self._ble_device is not None:
            client = make_client(
                self.address,
                disconnected_callback=self._on_disconnected,
                ble_device=self._ble_device,
                services=[atvv.VOICE_SERVICE_UUID],
            )
        else:
            client = make_client(self.address, disconnected_callback=self._on_disconnected)
        self._client = client
        self._caps_event.clear()
        await asyncio.wait_for(client.connect(), timeout=timeout)

        # 设备 -> 主机的两条通知：AUDIO 与 CONTROL（不要订阅 TX，TX 是主机写的）
        await client.start_notify(atvv.VOICE_AUDIO_UUID, self._on_audio)
        await client.start_notify(atvv.VOICE_CONTROL_UUID, self._on_control)
        self.events.on_log(f"已连接 {self.address}（{self.variant}）")

        if self.chromecast:
            self._next_extend_at = time.monotonic() + EXTEND_SECONDS
            self._last_caps_retry_at = time.monotonic()
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())

        # 协商能力；Chromecast 刚唤醒时可能丢首帧，先重试几次再试 on-request 变体
        if self.chromecast:
            negotiated = False
            for attempt in range(3):
                try:
                    await self.request_capabilities(wait=3.0)
                    negotiated = True
                    break
                except asyncio.TimeoutError:
                    if attempt < 2:
                        self.events.on_log(f"能力协商超时，重试 ({attempt + 2}/3)")
                        await asyncio.sleep(0.25)
            if not negotiated:
                self.events.on_log("能力协商超时，改用 on-request 变体重试")
                try:
                    await self.request_capabilities(wait=3.0, on_request=True)
                except asyncio.TimeoutError:
                    self.events.on_log("仍未收到能力包：将在后台继续重试，按键仍可用")
        else:
            try:
                await self.request_capabilities(wait=4.0)
            except asyncio.TimeoutError:
                self.events.on_log("能力协商超时，改用 on-request 变体重试")
                try:
                    await self.request_capabilities(wait=4.0, on_request=True)
                except asyncio.TimeoutError:
                    self.events.on_log("仍未收到能力包：语音可能不可用，但按键仍可用")

    def _cancel_toggle_timeout(self) -> None:
        task, self._toggle_timeout_task = self._toggle_timeout_task, None
        if task is not None:
            task.cancel()

    async def close(self) -> None:
        self._closed = True
        self._cancel_toggle_timeout()
        task, self._keepalive_task = self._keepalive_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await client.stop_notify(atvv.VOICE_AUDIO_UUID)
        except Exception:
            pass
        try:
            await client.stop_notify(atvv.VOICE_CONTROL_UUID)
        except Exception:
            pass
        try:
            await client.disconnect()
        except Exception:
            pass
        self._mic_open = False
        self._stream = None
        self._active_stream_id = None
        self._pending_close_id = None
        self._toggle_opening = False

    def _on_disconnected(self, _client) -> None:  # bleak 回调
        self._closed = True
        task, self._keepalive_task = self._keepalive_task, None
        if task is not None:
            task.cancel()
        self._cancel_toggle_timeout()
        self._mic_open = False
        self._stream = None
        self._active_stream_id = None
        self._pending_close_id = None
        self._toggle_opening = False
        self.events.on_audio_state("disconnected")
        self.events.on_log("BLE 连接断开")

    # ---------------------------------------------------------------- 能力

    async def request_capabilities(self, wait: float = 4.0, on_request: bool = False) -> None:
        if not self.connected:
            raise RuntimeError("未连接")
        if on_request:
            command = atvv.GET_CAPABILITIES_ON_REQUEST_V10
        elif self.chromecast:
            command = atvv.GET_CAPABILITIES_CHROMECAST_V10
        else:
            command = atvv.GET_CAPABILITIES_V10
        self._caps_event.clear()
        await self._write(command)
        await asyncio.wait_for(self._caps_event.wait(), timeout=wait)

    async def _write(self, payload: bytes) -> None:
        """向 TX 特征写一条主机命令。

        TX 在不同固件上可能声明为 write-with-response 或 write-without-response；
        首次写入时先试带响应，失败则回退为无响应并记住选择。
        """

        client = self._client
        if client is None:
            raise RuntimeError("未连接")
        async with self._write_lock:
            if self._write_response is None:
                try:
                    await client.write_gatt_char(atvv.VOICE_TX_UUID, payload, response=True)
                    self._write_response = True
                except Exception as exc:
                    self.events.on_log(f"TX 带响应写入失败（{exc}），改用无响应写入")
                    await client.write_gatt_char(atvv.VOICE_TX_UUID, payload, response=False)
                    self._write_response = False
            else:
                await client.write_gatt_char(
                    atvv.VOICE_TX_UUID, payload, response=self._write_response
                )

    # ----------------------------------------------------------------- 麦克风

    async def open_mic(self) -> None:
        """主机发起的开麦（小米遥控器）。Chromecast 由遥控器自己开始推流。"""

        if self.chromecast:
            # 物理按住说话的流由设备的 AUDIO_START 驱动，主机不能伪造 MIC_OPEN
            self.events.on_log("Chromecast: 由遥控器语音键发起录音，忽略主机 MIC_OPEN")
            self.events.on_audio_state("opened")
            return
        if not self.connected:
            raise RuntimeError("未连接")
        if self.caps is None:
            try:
                await self.request_capabilities(wait=2.0)
            except asyncio.TimeoutError:
                self.events.on_log("开麦前未拿到能力包，按默认 v1.0 参数继续")
        version = self.caps.version if self.caps else 0x0100
        command = self.session.mic_open_command()
        await self._write(command)
        self._mic_open = True
        self.stats.reset()
        self._recording_since = time.monotonic()
        self.events.on_audio_state("opened")
        self.events.on_log(f"MIC_OPEN v{version:04X}")

    async def close_mic(self) -> None:
        if self.chromecast:
            await self._close_chromecast_stream()
            return
        if not self.connected or not self._mic_open:
            self._mic_open = False
            return
        command = self.session.mic_close_command()
        try:
            await self._write(command)
        except Exception as exc:
            self.events.on_log(f"MIC_CLOSE 发送失败: {exc}")
        self._mic_open = False
        self._recorded_until = time.monotonic()
        self.events.on_audio_state("closed")
        self.events.on_log("MIC_CLOSE")

    async def _close_chromecast_stream(self) -> None:
        """收尾：对刚结束（或被主机叫停）的流写 MIC_CLOSE ``0D <stream>``。"""

        self._cancel_toggle_timeout()
        self._toggle_opening = False
        if not self.connected:
            self._pending_close_id = None
            return
        if self._pending_close_id is None and self._mic_open:
            # 主机侧主动结束仍在进行的流（例如达到时长上限）
            self._pending_close_id = self._active_stream_id if self._active_stream_id is not None else 0
            try:
                self.session.handle_control(bytes((atvv.OPCODE_AUDIO_STOP, 0x00)))
            except Exception:
                pass
            self._mic_open = False
            self._stream = None
            self._recorded_until = time.monotonic()
        if self._pending_close_id is None:
            return
        stream_id = self._pending_close_id
        self._pending_close_id = None
        await self._send_mic_close(stream_id)

    async def _open_chromecast_toggle(self) -> None:
        """Chromecast toggle 模式：物理键松开后立即发 MIC_OPEN(0C 00) 接续免按住录音。"""

        if not self.connected or not self._toggle_opening:
            return
        try:
            await self._write(bytes((atvv.OPCODE_MIC_OPEN, 0x00)))
            self.events.on_log("Chromecast toggle: 已发送 MIC_OPEN (0C 00)")
        except Exception as exc:
            self.events.on_log(f"Chromecast toggle: MIC_OPEN 发送失败: {exc}")
            self._fail_toggle_open()
            return
        self._cancel_toggle_timeout()
        try:
            loop = asyncio.get_running_loop()
            self._toggle_timeout_task = loop.create_task(self._wait_toggle_timeout())
        except RuntimeError:
            pass

    async def _wait_toggle_timeout(self) -> None:
        try:
            await asyncio.sleep(TOGGLE_OPEN_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            return
        if self._toggle_opening:
            self.events.on_log("Chromecast toggle: 等待设备响应 04 00 02 00 超时，结束录音")
            self._fail_toggle_open()

    def _fail_toggle_open(self) -> None:
        self._cancel_toggle_timeout()
        self._toggle_opening = False
        self._mic_open = False
        self._stream = None
        self._active_stream_id = None
        self._pending_close_id = None
        try:
            self.session.handle_control(bytes((atvv.OPCODE_AUDIO_STOP, 0x00)))
        except Exception:
            pass
        self._recorded_until = time.monotonic()
        self.events.on_audio_state("stopped")

    def _stop_chromecast_toggle_stream(self, extra_close_id: Optional[int] = None) -> None:
        """结束正在进行的 Chromecast toggle 软件流（0, 0）。"""

        self._cancel_toggle_timeout()
        self._toggle_opening = False
        self._feed_session(bytes((atvv.OPCODE_AUDIO_STOP, 0x00)))
        self._schedule_close_if_pending()
        if extra_close_id is not None and self.connected:
            try:
                asyncio.get_running_loop().create_task(self._send_mic_close(extra_close_id))
            except RuntimeError:
                pass

    async def _send_mic_close(self, stream_id: int) -> None:
        version = self.caps.version if self.caps else 0x0100
        command = atvv.mic_close_command(version, stream_id)
        try:
            await self._write(command)
        except Exception as exc:
            self.events.on_log(f"MIC_CLOSE 发送失败: {exc}")
        self.events.on_audio_state("closed")
        self.events.on_log(f"MIC_CLOSE stream={stream_id}")

    def recording_summary(self) -> dict:
        summary = self.stats.summary()
        started = getattr(self, "_recording_since", None)
        ended = getattr(self, "_recorded_until", None)
        if started and ended:
            summary["wall_seconds"] = round(ended - started, 2)
        return summary

    # --------------------------------------------------------------- 通知回调

    def _on_control(self, _characteristic, data: bytearray) -> None:
        payload = bytes(data)
        if self.chromecast:
            self._handle_chromecast_control(payload)
            return
        self._feed_session(payload)

    def _feed_session(self, payload: bytes) -> None:
        """把一帧控制负载交给 ATVVSession；它返回单个事件对象或 None（不是列表）。"""

        try:
            event = self.session.handle_control(payload)
        except Exception as exc:
            self.events.on_log(f"ATVV 控制帧被拒绝: {payload.hex(' ')}: {exc}")
            return
        if event is not None:
            self._dispatch(event)

    # 兼容旧名字：CONTROL 通知的设备侧入口
    _on_tx = _on_control

    def _handle_chromecast_control(self, payload: bytes) -> None:
        """Chromecast 控制通知：校验形状、过滤重复/非法帧，再交给会话状态机。"""

        if not payload:
            self.events.on_log("忽略空控制帧")
            return
        opcode = payload[0]

        if opcode == atvv.OPCODE_CAPS:
            if not atvv.valid_chromecast_caps(payload):
                self.events.on_log(f"忽略不受支持的 CAPS: {payload.hex(' ')}")
                return
            self._feed_session(payload)
            return

        if opcode == atvv.OPCODE_AUDIO_START:
            if not valid_chromecast_start(payload):
                self.events.on_log(f"忽略不受支持的语音流启动: {payload.hex(' ')}")
                return
            # reason=0, stream=0 的软件开麦流仅在 toggle 模式下主动发出 MIC_OPEN 后接受
            if payload[1] == 0 and payload[3] == 0:
                if self.voice_mode == "toggle" and self._toggle_opening:
                    self._cancel_toggle_timeout()
                    self._toggle_opening = False
                    try:
                        self.session.handle_control(payload)
                    except Exception as exc:
                        self.events.on_log(f"Chromecast toggle AUDIO_START 处理失败: {exc}")
                        self._fail_toggle_open()
                        return
                    self._stream = (0, 0)
                    self._active_stream_id = 0
                    self._mic_open = True
                    now = time.monotonic()
                    self._last_audio_at = now
                    self._next_extend_at = now + EXTEND_SECONDS
                    self.events.on_log("Chromecast 切换至免按住持续录音 stream=0")
                    return
                self.events.on_log(f"忽略不受支持的语音流启动: {payload.hex(' ')}")
                return
            if payload[1] != 3:
                self.events.on_log(f"忽略不受支持的语音流启动: {payload.hex(' ')}")
                return
            # toggle 模式下第二次按语音键产生的物理流：用来结束当前软件流或等待中的切换
            if self.voice_mode == "toggle" and (self._toggle_opening or (self._mic_open and self._stream == (0, 0))):
                new_sid = payload[3]
                self.events.on_log(f"Chromecast toggle: 收到第二次按键流 sid={new_sid}，结束录音")
                self._stop_chromecast_toggle_stream(extra_close_id=new_sid)
                return
            stream = (payload[3], payload[1])
            if stream == self._stream:
                return  # 重复的 AUDIO_START 不能重置解码器与录音状态
            if self.caps is None:
                self.events.on_log("尚未完成能力协商，忽略 AUDIO_START")
                return
            if self._mic_open or self._pending_close_id is not None:
                # 上一段尚未收尾完毕就来了新流：先把旧流关掉
                old = self._stream
                self.events.on_log(f"新语音流 {stream} 到达时上一流 {old} 仍在收尾，强制切换")
                try:
                    self.session.handle_control(bytes((atvv.OPCODE_AUDIO_STOP, 0x00)))
                except Exception:
                    pass
                self._mic_open = False
                self._stream = None
                self._pending_close_id = None
                self._active_stream_id = None
                if old is not None:
                    # 只关闭旧流；新流的 pending_close_id 由它自己的 AUDIO_STOP 记录
                    asyncio.get_running_loop().create_task(self._send_mic_close(old[0]))
            self._feed_session(payload)
            return

        if opcode == atvv.OPCODE_AUDIO_STOP:
            if len(payload) != 2 or payload[1] not in (0, 2):
                self.events.on_log(f"收到畸形 AUDIO_STOP: {payload.hex(' ')}，按设备结束处理")
                if not self._mic_open:
                    return
                payload = bytes((atvv.OPCODE_AUDIO_STOP, 0x00))
            if not self._mic_open:
                return  # 没在录音时的迟到/重复 STOP
            # toggle 模式下，物理按住流 (reason=3) 结束时切到软件持续录音流，不触发上层 stop
            if (
                self.voice_mode == "toggle"
                and not self._toggle_opening
                and self._stream is not None
                and self._stream[1] == 3
                and payload[1] == 2
            ):
                self._toggle_opening = True
                self._stream = None
                self._active_stream_id = 0
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self._open_chromecast_toggle())
                except RuntimeError:
                    self._fail_toggle_open()
                return
            self._cancel_toggle_timeout()
            self._toggle_opening = False
            self._feed_session(payload)
            # 遥控器松手（或设备自动结束）后，主机必须回 MIC_CLOSE 0D <stream> 确认收尾
            self._schedule_close_if_pending()
            return

        if opcode == atvv.OPCODE_MIC_BUTTON:
            # toggle 模式下软件持续录音期间或等待切换期间收到 0x08：立即结束录音
            if self.voice_mode == "toggle" and (self._toggle_opening or (self._mic_open and self._stream == (0, 0))):
                self.events.on_log("Chromecast toggle: 收到语音键事件，结束录音")
                self._stop_chromecast_toggle_stream()
            # 按住说话模式：能否录音只由 AUDIO_START 决定，不根据按键通知猜测松开
            return

        if opcode == atvv.OPCODE_MIC_OPEN:
            # 0x0C 来自设备表示 DEVICE_OPEN_FAILED（软件开麦失败）
            self.events.on_log("设备报告开麦失败 (DEVICE_OPEN_FAILED)")
            if self._toggle_opening:
                self._fail_toggle_open()
                return
            if self._mic_open:
                self._feed_session(bytes((atvv.OPCODE_AUDIO_STOP, 0x00)))
                self._schedule_close_if_pending()
            return

        if opcode == atvv.OPCODE_AUDIO_SYNC and len(payload) == 7:
            if self._mic_open:
                self._feed_session(payload)
            return

        self.events.on_log(f"Chromecast 未知控制帧: {payload.hex(' ')}")

    def _schedule_close_if_pending(self) -> None:
        """设备已结束流：异步补发 MIC_CLOSE（写入是协程，通知回调是同步函数）。"""

        stream_id = self._pending_close_id
        if stream_id is None or not self.connected:
            return
        self._pending_close_id = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # 没有运行中的事件循环（不应发生）：留给 close_mic 兜底
            self._pending_close_id = stream_id
            return
        loop.create_task(self._send_mic_close(stream_id))

    async def _keepalive_loop(self) -> None:
        """Chromecast 长按保活：录音中且最近 2 秒仍有音频时每 20 秒发 ``0E <stream>``。

        同时，如果连接建立后尚未协商成功 CAPS，则每 5 秒重试一次 GET_CAPABILITIES，
        避免遥控器刚唤醒丢包后一直忽略 AUDIO_START。
        """

        try:
            tick = min(1.0, max(0.01, EXTEND_SECONDS / 4.0))
            while not self._closed:
                await asyncio.sleep(tick)
                now = time.monotonic()
                if self.caps is None and self.connected and now - self._last_caps_retry_at >= CAPS_RETRY_SECONDS:
                    self._last_caps_retry_at = now
                    try:
                        await self._write(atvv.GET_CAPABILITIES_CHROMECAST_V10)
                        self.events.on_log("后台重试能力协商 (GET_CAPABILITIES)")
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.events.on_log(f"后台重试能力协商失败: {exc}")
                if not self._mic_open or self._stream is None:
                    continue
                if now < self._next_extend_at:
                    continue
                if not (0.0 < now - self._last_audio_at < EXTEND_ACTIVE_WINDOW):
                    continue
                self._next_extend_at = now + EXTEND_SECONDS
                stream_id = self._stream[0]
                try:
                    await self._write(bytes((atvv.OPCODE_KEEPALIVE, stream_id)))
                    self.events.on_log(f"保活 0E {stream_id:02X}")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.events.on_log(f"保活发送失败: {exc}")
        except asyncio.CancelledError:
            pass

    def _on_audio(self, _characteristic, data: bytearray) -> None:
        """AUDIO 特征：一包最多 512 字节的 4-bit ADPCM，按 frame_size 切帧解码。"""

        payload = bytes(data)
        if self.chromecast:
            # 上游 chromecast_voice.audio(): 只接受 1..512 字节且正在录音的音频
            if not self._mic_open or not (1 <= len(payload) <= 512):
                return
            self._last_audio_at = time.monotonic()
        batches = self.session.handle_audio_with_origin(payload, origin=0)
        for samples, _origin in batches:
            if not samples:
                continue
            self.stats.add(samples)
            self.events.on_pcm(np.asarray(samples, dtype=np.int16))
            self._frames_in_press += 1

    def _dispatch(self, event) -> None:
        name = type(event).__name__
        if name == "CapsReceived":
            self.caps = event.capabilities
            self._caps_event.set()
            self.events.on_caps(self.caps)
            self.events.on_log(
                f"能力: codec=0x{self.caps.codec:02X} rate={self.caps.sample_rate_hz} "
                f"frame={self.caps.frame_size} v{self.caps.version:04X}"
            )
        elif name == "MicButtonPressed":
            self.events.on_mic_button(event.pressed)
        elif name == "AudioStarted":
            if self.chromecast:
                self._mic_open = True
                self._stream = (event.session_id, event.reason)
                self._active_stream_id = event.session_id or 0
                self.stats.reset()
                self._recording_since = time.monotonic()
                self._last_audio_at = self._recording_since
                self._next_extend_at = self._recording_since + EXTEND_SECONDS
                self._frames_in_press = 0
                self.events.on_log(
                    f"设备开始推流 stream={event.session_id} reason={event.reason} codec={event.codec}"
                )
            self.events.on_audio_state("started")
        elif name == "AudioStopped":
            if self.chromecast:
                self._mic_open = False
                self._recorded_until = time.monotonic()
                if self._active_stream_id is not None:
                    self._pending_close_id = self._active_stream_id
                self._stream = None
            self.events.on_audio_state("stopped")
            self.events.on_log(f"AUDIO_STOP reason=0x{event.reason:02X}")
        elif name == "AudioSynced":
            self.events.on_log("AUDIO_SYNC 解码器已重同步")
        else:
            self.events.on_log(f"控制事件: {name}")
