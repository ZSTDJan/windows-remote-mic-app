"""Chromecast 遥控器（设备发起式语音流）与 BLE 选型测试。

用假 bleak 客户端验证 ATVV 线上协议：
- 主机只写 0002 TX，订阅 0003 AUDIO + 0004 CONTROL；
- 能力协商用 Chromecast 专用 0A 01 00 00 02 03；
- 语音由遥控器发 AUDIO_START、AUDIO_STOP 驱动，主机只回 MIC_CLOSE；
- 保活 0E <stream>、异常收尾、Xiaomi 旧路径回归。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import numpy as np
import pytest

from remotemic_mac import atvv, atvv_client, ble, daemon, devices
from remotemic_mac.atvv_session import ATVVSession, MicButtonPressed, UnknownControl
from remotemic_mac.atvv_client import AtvvClient, VoiceEvents

TX = atvv.VOICE_TX_UUID
AUDIO = atvv.VOICE_AUDIO_UUID
CONTROL = atvv.VOICE_CONTROL_UUID

# Chromecast 能力：版本 0x0100，codecs=3(ADPCM+），interaction=3(PTT+HTT)，frame=120
CHROMECAST_CAPS = bytes((0x0B, 0x01, 0x00, 0x03, 0x03, 0x00, 0x78, 0x00, 0x00))


class FakeBleakClient:
    """最小 bleak 客户端：记录写入/订阅，可选自动回 CAPS，可模拟无响应写入。"""

    def __init__(self, address, disconnected_callback=None, caps_reply=CHROMECAST_CAPS, write_with_response=True):
        self.address = address
        self._disconnected_callback = disconnected_callback
        self.caps_reply = caps_reply
        self.write_with_response = write_with_response
        self.is_connected = False
        self.notifying: dict = {}
        self.stopped: list = []
        self.writes: list = []

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def start_notify(self, uuid, callback):
        self.notifying[uuid.lower()] = callback

    async def stop_notify(self, uuid):
        self.stopped.append(uuid.lower())
        self.notifying.pop(uuid.lower(), None)

    async def write_gatt_char(self, uuid, data, response=False):
        payload = bytes(data)
        self.writes.append((uuid.lower(), payload, response))
        if response and not self.write_with_response:
            raise RuntimeError("Write with response not supported")
        if self.caps_reply is not None and payload in (
            atvv.GET_CAPABILITIES_V10,
            atvv.GET_CAPABILITIES_ON_REQUEST_V10,
            atvv.GET_CAPABILITIES_CHROMECAST_V10,
        ):
            self.emit(CONTROL, self.caps_reply)

    def emit(self, uuid, data):
        cb = self.notifying.get(uuid.lower())
        if cb is not None:
            cb(None, bytearray(data))


def make_events():
    caps, pcm, states, logs = [], [], [], []
    events = VoiceEvents(
        on_caps=caps.append,
        on_pcm=pcm.append,
        on_audio_state=states.append,
        on_log=logs.append,
    )
    return events, caps, pcm, states, logs


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------- ATVV 帧


def test_chromecast_start_frame_validation():
    ok = bytes((0x04, 0x03, 0x02, 0x0B))
    assert atvv_client.valid_chromecast_start(ok)
    assert atvv_client.valid_chromecast_start(bytes((0x04, 0x03, 0x02, 1)))
    assert not atvv_client.valid_chromecast_start(bytes((0x04, 0x03, 0x02)))  # 太短
    assert not atvv_client.valid_chromecast_start(bytes((0x04, 0x03, 0x02, 0)))  # sid 0
    assert not atvv_client.valid_chromecast_start(bytes((0x04, 0x03, 0x02, 0x81)))  # sid 129
    assert not atvv_client.valid_chromecast_start(bytes((0x04, 0x04, 0x02, 0x0B)))  # reason 非按住
    assert not atvv_client.valid_chromecast_start(bytes((0x04, 0x03, 0x01, 0x0B)))  # codec 非 ADPCM
    assert not atvv_client.valid_chromecast_start(bytes((0x04, 0x03, 0x02, 0x0B, 0x00)))


def test_valid_chromecast_caps_gate():
    assert atvv.valid_chromecast_caps(CHROMECAST_CAPS)
    assert not atvv.valid_chromecast_caps(bytes((0x0B, 0x01, 0x00, 0x03, 0x03, 0x02, 0x01, 0x00, 0x00)))  # 513
    assert not atvv.valid_chromecast_caps(bytes((0x0B, 0x01, 0x00, 0x03, 0x03, 0x00, 0x00, 0x00, 0x00)))  # 0
    assert not atvv.valid_chromecast_caps(bytes((0x0B, 0x01, 0x00, 0x01, 0x03, 0x00, 0x78, 0x00, 0x00)))  # 无 ADPCM
    assert not atvv.valid_chromecast_caps(bytes((0x0B, 0x01, 0x00, 0x03, 0x00, 0x00, 0x78, 0x00, 0x00)))  # interaction &2 == 0
    assert not atvv.valid_chromecast_caps(CHROMECAST_CAPS[:8])


def test_session_mic_button_press_and_release():
    session = ATVVSession()
    parsed = session.handle_control(bytes((0x08, 0x01)))
    assert isinstance(parsed, MicButtonPressed) and parsed.pressed is True
    assert isinstance(session.handle_control(bytes((0x08, 0x00))), MicButtonPressed)
    assert session.handle_control(bytes((0x08, 0x00))).pressed is False
    assert isinstance(session.handle_control(bytes((0x7F, 0x01))), UnknownControl)


# ------------------------------------------------------------- 连接 / 帧流转


def test_chromecast_connect_subscribes_audio_control_and_writes_tx(monkeypatch):
    async def scenario():
        fake = FakeBleakClient("AA:BB")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        await client.connect(timeout=2.0)

        assert set(fake.notifying) == {AUDIO.lower(), CONTROL.lower()}
        assert TX.lower() not in fake.notifying
        assert fake.writes == [(TX.lower(), atvv.GET_CAPABILITIES_CHROMECAST_V10, True)]
        assert client.caps is not None
        assert client.caps.version == 0x0100
        assert client.caps.sample_rate_hz == 16000
        assert client.caps.frame_size == 120
        assert client.caps.codec == 0x02
        assert len(caps) == 1

        await client.close()
        assert client._keepalive_task is None
        assert set(fake.stopped) == {AUDIO.lower(), CONTROL.lower()}
        assert fake.is_connected is False
        assert client.connected is False

    run(scenario())


def test_chromecast_hold_to_talk_flow(monkeypatch):
    async def scenario():
        fake = FakeBleakClient("AA:BB")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        await client.connect(timeout=2.0)
        writes_after_connect = len(fake.writes)

        # 未开始时：畸形控制帧、孤立按钮帧、孤立音频全部忽略
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x00)))  # sid 0
        fake.emit(CONTROL, bytes((0x04, 0x04, 0x02, 0x01)))  # reason 4
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x81)))  # sid 129
        fake.emit(CONTROL, bytes((0x08, 0x01)))
        fake.emit(AUDIO, b"\x11" * 120)
        fake.emit(CONTROL, bytes((0x02,)))  # 太短的 stop
        assert states == [] and pcm == [] and len(fake.writes) == writes_after_connect

        # 遥控器按住语音键：AUDIO_START (reason=3, codec=2, sid=11)
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x0B)))
        assert states == ["started"]
        assert client.mic_open is True
        assert len(fake.writes) == writes_after_connect  # 主机不写 MIC_OPEN

        fake.emit(AUDIO, b"\x11" * 120)
        assert len(pcm) == 1
        assert pcm[0].dtype == np.int16 and pcm[0].size == 240
        assert int(np.abs(pcm[0]).max()) > 0

        # 重复 START 忽略；解码器状态不清零，下一帧连续
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x0B)))
        assert states == ["started"]
        fake.emit(AUDIO, b"\x22" * 120)
        assert len(pcm) == 2 and all(len(f) == 240 for f in pcm)

        # 超长/空音频帧忽略
        fake.emit(AUDIO, b"\x11" * 513)
        fake.emit(AUDIO, b"")
        assert len(pcm) == 2

        # AUDIO_SYNC(0A, 7 字节) 只更新同步、不出 PCM
        fake.emit(CONTROL, bytes((0x0A, 0x00, 0x00, 0x00, 0x40, 0x00, 0x20)))
        assert len(pcm) == 2

        # 未知控制帧忽略
        fake.emit(CONTROL, bytes((0x7E, 0x01)))
        assert states == ["started"]

        # 松开语音键：AUDIO_STOP (reason=2)
        fake.emit(CONTROL, bytes((0x00, 0x02)))
        assert states == ["started", "stopped"]
        assert client.mic_open is False

        # 停止后迟到的音频丢弃
        fake.emit(AUDIO, b"\x33" * 120)
        assert len(pcm) == 2

        # 设备 STOP 后主机自动回一次 MIC_CLOSE(stream=11) 到 TX（异步任务，让出一次事件循环）
        await asyncio.sleep(0.01)
        assert states == ["started", "stopped", "closed"]
        assert fake.writes[writes_after_connect:] == [(TX.lower(), bytes((0x0D, 0x0B)), True)]
        # 再显式 close_mic 不会重复写
        await client.close_mic()
        assert len(fake.writes) == writes_after_connect + 1

        # 重复/错误 reason 的 STOP 在空闲时忽略
        fake.emit(CONTROL, bytes((0x00, 0x00)))
        assert states == ["started", "stopped", "closed"]
        # 空闲时 DEVICE_OPEN_FAILED 忽略
        fake.emit(CONTROL, bytes((0x0C, 0x00)))
        assert states == ["started", "stopped", "closed"]

        await client.close()
        assert client._keepalive_task is None

    run(scenario())


def test_chromecast_open_mic_is_noop_and_never_writes_mic_open(monkeypatch):
    async def scenario():
        fake = FakeBleakClient("AA:BB")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        await client.connect(timeout=2.0)
        before = list(fake.writes)

        await client.open_mic()
        assert states == ["opened"]
        assert fake.writes == before  # 不写 MIC_OPEN

        # 没有设备发起的流：主机 close 不写任何东西
        await client.close_mic()
        assert fake.writes == before
        assert client.mic_open is False
        assert any("MIC_OPEN" in m for m in logs)
        await client.close()

    run(scenario())


def test_chromecast_invalid_caps_are_ignored(monkeypatch):
    async def scenario():
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        fake = FakeBleakClient("AA:BB", caps_reply=None)
        fake.is_connected = True
        fake.notifying[CONTROL.lower()] = client._on_control
        fake.notifying[AUDIO.lower()] = client._on_audio
        client._client = fake
        client._write_response = False

        bad_caps = bytes((0x0B, 0x01, 0x00, 0x03, 0x03, 0x02, 0x01, 0x00, 0x00))  # frame 513
        fake.emit(CONTROL, bad_caps)
        assert client.caps is None and caps == []
        assert any("忽略不受支持的 CAPS" in m for m in logs)

        # caps 未接受前 AUDIO_START 被忽略
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x05)))
        assert states == [] and client.mic_open is False

        fake.emit(CONTROL, CHROMECAST_CAPS)
        assert client.caps is not None and len(caps) == 1

        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x05)))
        assert states == ["started"] and client.mic_open is True
        fake.emit(AUDIO, b"\x11" * 120)
        assert len(pcm) == 1

        await client.close()

    run(scenario())


def test_chromecast_request_capabilities_timeout_uses_tx(monkeypatch):
    async def scenario():
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        fake = FakeBleakClient("AA:BB", caps_reply=None)
        fake.is_connected = True
        client._client = fake
        client._write_response = False
        for kwargs in ({}, {"on_request": True}):
            with pytest.raises(asyncio.TimeoutError):
                await client.request_capabilities(wait=0.05, **kwargs)
        assert fake.writes == [
            (TX.lower(), atvv.GET_CAPABILITIES_CHROMECAST_V10, False),
            (TX.lower(), atvv.GET_CAPABILITIES_ON_REQUEST_V10, False),
        ]
        assert client.caps is None

    run(scenario())


def test_chromecast_falls_back_to_write_without_response(monkeypatch):
    async def scenario():
        fake = FakeBleakClient("AA:BB", write_with_response=False)
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        await client.connect(timeout=2.0)

        assert [(w[1], w[2]) for w in fake.writes] == [
            (atvv.GET_CAPABILITIES_CHROMECAST_V10, True),
            (atvv.GET_CAPABILITIES_CHROMECAST_V10, False),
        ]
        assert client.caps is not None and client._write_response is False
        assert any("带响应写入失败" in m for m in logs)

        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x07)))
        fake.emit(AUDIO, b"\x11" * 120)
        fake.emit(CONTROL, bytes((0x00, 0x02)))
        await asyncio.sleep(0.01)  # 设备 STOP 触发的自动 MIC_CLOSE 任务
        await client.close_mic()
        assert fake.writes[-1] == (TX.lower(), bytes((0x0D, 0x07)), False)
        assert [w for w in fake.writes if w[1] == bytes((0x0D, 0x07))] == [(TX.lower(), bytes((0x0D, 0x07)), False)]
        await client.close()

    run(scenario())


def test_chromecast_new_start_after_missing_stop_closes_previous_stream(monkeypatch):
    async def scenario():
        fake = FakeBleakClient("AA:BB")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        await client.connect(timeout=2.0)
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x05)))
        fake.emit(AUDIO, b"\x11" * 120)
        # 没收到 STOP，设备直接发新流 sid=9
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x09)))
        await asyncio.sleep(0.01)
        closes = [w for w in fake.writes if w[0] == TX.lower() and w[1] == bytes((0x0D, 0x05))]
        assert closes == [(TX.lower(), bytes((0x0D, 0x05)), False)] or closes == [(TX.lower(), bytes((0x0D, 0x05)), True)]
        assert client.mic_open is True and client._stream == (9, 3)
        # 旧流被强制收尾（异步任务补发 MIC_CLOSE 并报 closed），新流已开始
        assert states[0] == "started"
        assert states.count("started") == 2 and states[-1] == "closed"
        assert client.mic_open is True

        # 主机主动 close_mic 对当前 sid 发 MIC_CLOSE 并重置
        await client.close_mic()
        assert states.count("closed") == 2
        assert client.mic_open is False
        assert any("强制切换" in m for m in logs)
        await client.close()

    run(scenario())


def test_chromecast_keepalive_extends_active_stream(monkeypatch):
    async def scenario():
        fake = FakeBleakClient("AA:BB")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        monkeypatch.setattr(atvv_client, "EXTEND_SECONDS", 0.08)
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        await client.connect(timeout=2.0)

        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x2A)))
        fake.emit(AUDIO, b"\x11" * 120)
        start = time.monotonic()
        await asyncio.sleep(0.3)
        keepalives = [w for w in fake.writes if w[0] == TX.lower() and w[1] == bytes((0x0E, 0x2A))]
        assert len(keepalives) >= 1
        assert start + 0.05 < time.monotonic()

        # 听到声音后不会再发保活（只对"活跃流"续期）
        fake.emit(CONTROL, bytes((0x00, 0x02)))
        await client.close_mic()
        await asyncio.sleep(0.05)
        count = len(fake.writes)
        await asyncio.sleep(0.2)
        assert len(fake.writes) == count
        await client.close()

    run(scenario())


def test_chromecast_silent_stream_stops_keepalive(monkeypatch):
    async def scenario():
        fake = FakeBleakClient("AA:BB")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        monkeypatch.setattr(atvv_client, "EXTEND_SECONDS", 0.05)
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("AA:BB", events, variant="chromecast")
        await client.connect(timeout=2.0)

        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x2A)))
        # 超过 EXTEND_ACTIVE_WINDOW 没有新音频（用真实常量 2s 太久，缩短窗口）
        monkeypatch.setattr(atvv_client, "EXTEND_ACTIVE_WINDOW", 0.04)
        client._last_audio_at = time.monotonic() - 1.0
        writes_before = len(fake.writes)
        await asyncio.sleep(0.25)
        assert [w for w in fake.writes[writes_before:] if w[1][0] == 0x0E] == []
        await client.close()

    run(scenario())


def test_xiaomi_path_writes_tx_and_reads_audio_control(monkeypatch):
    async def scenario():
        fake = FakeBleakClient("CC:DD")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        events, caps, pcm, states, logs = make_events()
        client = AtvvClient("CC:DD", events)  # 默认 xiaomi
        await client.connect(timeout=2.0)

        # 协议方向与型号无关：主机写 TX(0002)，设备从 AUDIO(0003)/CONTROL(0004) 通知
        assert client.chromecast is False
        assert set(fake.notifying) == {AUDIO.lower(), CONTROL.lower()}
        assert fake.writes == [(TX.lower(), atvv.GET_CAPABILITIES_V10, True)]
        assert client.caps is not None and client.caps.frame_size == 120

        await client.open_mic()
        assert states == ["opened"]
        assert fake.writes[-1] == (TX.lower(), bytes((0x0C, 0x00)), True)

        # 小米遥控器同样在 CONTROL 上发 AUDIO_START / AUDIO_STOP
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x00)))  # AUDIO_START sid=0
        assert states == ["opened", "started"]
        fake.emit(AUDIO, b"\x11" * 120)
        assert len(pcm) == 1 and len(pcm[0]) == 240
        fake.emit(CONTROL, bytes((0x00, 0x02)))
        assert states == ["opened", "started", "stopped"]

        await client.close_mic()
        assert states == ["opened", "started", "stopped", "closed"]
        assert fake.writes[-1] == (TX.lower(), bytes((0x0D, 0x00)), True)
        await client.close()

    run(scenario())


# ------------------------------------------------------- BLE 选型 / VoiceLink


def test_ble_describe_chromecast_and_xiaomi_supported():
    chromecast = SimpleNamespace(name="Chromecast Remote", address="X", rssi=-50)
    adv = SimpleNamespace(rssi=-50, service_uuids=[])
    d = ble._describe("X", chromecast, adv)
    assert d["profile"] == devices.CHROMECAST_REMOTE
    assert d["supported"] is True
    assert d["address"] == "X"

    xiaomi = SimpleNamespace(name="Xiaomi Bluetooth Remote 2 Pro", address="Y", rssi=-45)
    d2 = ble._describe("Y", xiaomi, SimpleNamespace(rssi=-45, service_uuids=[]))
    assert d2["profile"] == devices.XIAOMI_RC003
    assert d2["supported"] is True

    unknown = SimpleNamespace(name="Mi Band", address="Z", rssi=-30)
    d3 = ble._describe("Z", unknown, SimpleNamespace(rssi=-30, service_uuids=[]))
    assert d3["profile"] is None and d3["supported"] is False


def test_find_remote_prefers_exact_profile_and_never_connects_wrong_remote(monkeypatch):
    rows = [
        {"address": "a", "name": "Chromecast Remote", "rssi": -60, "profile": devices.CHROMECAST_REMOTE, "supported": True},
        {"address": "b", "name": "Xiaomi Bluetooth Remote 2 Pro", "rssi": -40, "profile": devices.XIAOMI_RC003, "supported": True},
        {"address": "c", "name": "Mystery Remote", "rssi": -70, "profile": None, "supported": True},
    ]
    known_other_only = [rows[1]]

    async def fake_scan(timeout=10.0):
        return rows

    monkeypatch.setattr(ble, "scan", fake_scan)

    async def scenario():
        # 指定型号时只连完全匹配的 profile，绝不退而求其次连另一款遥控器
        assert (await ble.find_remote(device_id=devices.CHROMECAST_REMOTE))["address"] == "a"
        assert (await ble.find_remote(device_id=devices.XIAOMI_RC003))["address"] == "b"
        # 附近只有另一款已知遥控器时返回 None，而不是连错
        monkeypatch.setattr(ble, "scan", lambda timeout=10.0: asyncio.sleep(0, result=known_other_only))
        assert await ble.find_remote(device_id=devices.CHROMECAST_REMOTE) is None
        # 只有无名但广播 ATVV 的设备时，仍可作为指定型号的兜底候选
        monkeypatch.setattr(ble, "scan", lambda timeout=10.0: asyncio.sleep(0, result=[rows[2]]))
        assert (await ble.find_remote(device_id=devices.CHROMECAST_REMOTE))["address"] == "c"
        monkeypatch.setattr(ble, "scan", lambda timeout=10.0: asyncio.sleep(0, result=rows))
        # 未指定型号：已知型号优先，仍按信号最强
        assert (await ble.find_remote())["address"] == "b"
        # 只有未知 ATVV 设备时可用作兜底
        only_unknown = [rows[2]]
        monkeypatch.setattr(ble, "scan", lambda timeout=10.0: asyncio.sleep(0, result=only_unknown))
        assert (await ble.find_remote())["address"] == "c"
        # 指定地址直接返回，不扫描
        async def forbidden_scan(timeout=10.0):
            raise AssertionError("不应扫描")

        monkeypatch.setattr(ble, "scan", forbidden_scan)
        assert (await ble.find_remote(device_id=devices.CHROMECAST_REMOTE, address="AA:BB"))["address"] == "AA:BB"

    run(scenario())


def test_voice_link_forwards_device_initiated_events_for_chromecast():
    events = []
    link = daemon.VoiceLink(device_id=devices.CHROMECAST_REMOTE, on_device_voice=events.append)
    assert link.device_initiated is True

    link._handle_audio_state("started")
    link._handle_audio_state("stopped")
    assert events == ["started", "stopped"]
    # started/stopped 不会改动连接标志
    assert link._pending_open is False

    link._connected = True
    link._client = object()
    link._pending_open = True
    link._handle_audio_state("disconnected")
    assert events == ["started", "stopped", "disconnected"]
    assert link._connected is False
    assert link._client is None
    assert link._pending_open is False


def test_voice_link_xiaomi_does_not_forward_device_events():
    events = []
    link = daemon.VoiceLink(device_id=devices.XIAOMI_RC003, on_device_voice=events.append)
    assert link.device_initiated is False
    link._handle_audio_state("started")
    link._handle_audio_state("stopped")
    link._handle_audio_state("disconnected")
    assert events == []


def test_daemon_on_device_voice_drives_recording_session():
    class StubVoice:
        def __init__(self):
            self.recording = False
            self.starts = 0
            self.stops = 0

        def start(self):
            self.starts += 1
            self.recording = True
            return True

        def stop(self):
            self.stops += 1
            self.recording = False
            return {"verdict": "signal", "duration": 1.2}

    stub_voice = StubVoice()
    d = SimpleNamespace(
        voice=stub_voice,
        link=SimpleNamespace(connected=True),
        last_voice_summary={},
    )

    # 设备开始推流 → 启动录音
    daemon.Daemon._on_device_voice(d, "started")
    assert stub_voice.recording is True and stub_voice.starts == 1
    # 重复 started 不重复启动
    daemon.Daemon._on_device_voice(d, "started")
    assert stub_voice.starts == 1
    # 设备停止 → 落盘收尾
    daemon.Daemon._on_device_voice(d, "stopped")
    assert stub_voice.recording is False and stub_voice.stops == 1
    assert d.last_voice_summary == {"verdict": "signal", "duration": 1.2}
    # 空闲时 stopped / disconnected 不做事
    daemon.Daemon._on_device_voice(d, "stopped")
    daemon.Daemon._on_device_voice(d, "disconnected")
    assert stub_voice.stops == 1

    # 录音中 BLE 断开 → 也走正常收尾
    daemon.Daemon._on_device_voice(d, "started")
    d.link.connected = False
    daemon.Daemon._on_device_voice(d, "disconnected")
    assert stub_voice.recording is False and stub_voice.stops == 2

    # 链路未连接时 started 不启动
    daemon.Daemon._on_device_voice(d, "started")
    assert stub_voice.starts == 2
