"""新增优化点测试：CoreBluetooth 已连接快路径、Chromecast toggle 模式、
流式重采样与环形缓冲、3 字节 Consumer Control、软限幅、热键同步、空格路径转写与 WAV 清理。
"""

from __future__ import annotations

import asyncio
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from remotemic_mac import actions, atvv, atvv_client, audio, ble, daemon, devices, hid, mapping, transcribe
from remotemic_mac.atvv_client import AtvvClient, VoiceEvents

TX = atvv.VOICE_TX_UUID
AUDIO = atvv.VOICE_AUDIO_UUID
CONTROL = atvv.VOICE_CONTROL_UUID
CHROMECAST_CAPS = bytes((0x0B, 0x01, 0x00, 0x03, 0x03, 0x00, 0x78, 0x00, 0x00))


class _FakeBleakClient:
    def __init__(self, address, disconnected_callback=None, caps_reply=CHROMECAST_CAPS, services=None, ble_device=None):
        self.address = address
        self.services = services
        self.ble_device = ble_device
        self._disconnected_callback = disconnected_callback
        self.caps_reply = caps_reply
        self.is_connected = False
        self.notifying: dict = {}
        self.writes: list = []

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def start_notify(self, uuid, callback):
        self.notifying[uuid.lower()] = callback

    async def stop_notify(self, uuid):
        self.notifying.pop(uuid.lower(), None)

    async def write_gatt_char(self, uuid, data, response=False):
        payload = bytes(data)
        self.writes.append((uuid.lower(), payload, response))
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


# ------------------------------------------------------------------ BLE 快路径


def test_ble_scan_fast_path_returns_connected_without_discover(monkeypatch):
    connected_item = {
        "address": "UUID-1",
        "name": "Chromecast Remote",
        "rssi": None,
        "services": [ble.ATVV_SERVICE_UUID],
        "atvv": True,
        "profile": devices.CHROMECAST_REMOTE,
        "profile_name": "谷歌 Chromecast 遥控器",
        "supported": True,
        "connected": True,
        "ble_device": object(),
    }

    async def fake_retrieve(timeout=3.0):
        return [connected_item]

    async def forbidden_discover(timeout=10.0):
        raise AssertionError("命中已连接目标设备时不应触发耗时扫描")

    monkeypatch.setattr(ble, "retrieve_connected", fake_retrieve)
    monkeypatch.setattr(ble, "_discover_raw", forbidden_discover)

    result = asyncio.run(ble.find_remote(device_id=devices.CHROMECAST_REMOTE, timeout=5.0))
    assert result is not None
    assert result["address"] == "UUID-1"
    assert result["connected"] is True


def test_ble_scan_all_merges_connected_and_discovered(monkeypatch):
    ble_obj = object()

    async def fake_retrieve(timeout=3.0):
        return [
            {
                "address": "ADDR-1",
                "name": "Chromecast Remote",
                "rssi": None,
                "services": [],
                "atvv": False,
                "profile": devices.CHROMECAST_REMOTE,
                "profile_name": "谷歌 Chromecast 遥控器",
                "supported": True,
                "connected": True,
                "ble_device": ble_obj,
            }
        ]

    async def fake_discover(timeout=10.0):
        return [
            {
                "address": "ADDR-1",
                "name": "Chromecast Remote",
                "rssi": -48,
                "services": [ble.ATVV_SERVICE_UUID],
                "atvv": True,
                "profile": devices.CHROMECAST_REMOTE,
                "profile_name": "谷歌 Chromecast 遥控器",
                "supported": True,
                "connected": False,
                "ble_device": object(),
            },
            {
                "address": "ADDR-2",
                "name": "Other",
                "rssi": -70,
                "services": [],
                "atvv": False,
                "profile": None,
                "profile_name": None,
                "supported": False,
                "connected": False,
                "ble_device": object(),
            },
        ]

    monkeypatch.setattr(ble, "retrieve_connected", fake_retrieve)
    monkeypatch.setattr(ble, "_discover_raw", fake_discover)

    merged = asyncio.run(ble.scan_all(timeout=2.0))
    assert len(merged) == 2
    by_addr = {item["address"]: item for item in merged}
    assert by_addr["ADDR-1"]["connected"] is True
    assert by_addr["ADDR-1"]["ble_device"] is ble_obj
    assert by_addr["ADDR-1"]["rssi"] == -48
    assert by_addr["ADDR-1"]["atvv"] is True


def test_atvv_client_passes_ble_device_and_services(monkeypatch):
    captured = {}

    def fake_make(address, disconnected_callback=None, **kwargs):
        captured["address"] = address
        captured["kwargs"] = kwargs
        return _FakeBleakClient(address, disconnected_callback=disconnected_callback, **kwargs)

    monkeypatch.setattr(atvv_client, "make_client", fake_make)
    sentinel = object()
    client = AtvvClient(
        "UUID-X",
        VoiceEvents(),
        variant="chromecast",
        ble_device=sentinel,
    )
    asyncio.run(client.connect(timeout=2.0))
    assert captured["address"] == "UUID-X"
    assert captured["kwargs"]["ble_device"] is sentinel
    assert captured["kwargs"]["services"] == [atvv.VOICE_SERVICE_UUID]
    asyncio.run(client.close())


# ----------------------------------------------------------- Chromecast toggle


def test_chromecast_toggle_mode_hands_free_flow(monkeypatch):
    async def scenario():
        fake = _FakeBleakClient("AA:BB")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        states, pcm, logs = [], [], []
        events = VoiceEvents(on_pcm=pcm.append, on_audio_state=states.append, on_log=logs.append)
        client = AtvvClient("AA:BB", events, variant="chromecast", voice_mode="toggle")
        await client.connect(timeout=2.0)
        base_writes = len(fake.writes)

        # 第一次短按：设备发物理 AUDIO_START(reason=3, sid=11)
        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x0B)))
        assert states == ["started"]
        fake.emit(AUDIO, b"\x11" * 120)
        assert len(pcm) == 1

        # 松开物理键：toggle 模式不停止，改为发 MIC_OPEN(0C 00) 请求持续录音
        fake.emit(CONTROL, bytes((0x00, 0x02)))
        await asyncio.sleep(0.01)
        assert states == ["started"]
        assert client.mic_open is True
        assert fake.writes[base_writes:] == [(TX.lower(), bytes((0x0C, 0x00)), True)]

        # 设备响应软件流 04 00 02 00：无缝继续，不触发第二个 started
        fake.emit(CONTROL, bytes((0x04, 0x00, 0x02, 0x00)))
        assert states == ["started"]
        fake.emit(AUDIO, b"\x22" * 120)
        assert len(pcm) == 2

        # 再次按语音键（0x08）：结束录音并发 MIC_CLOSE(0D 00)
        fake.emit(CONTROL, bytes((0x08, 0x01)))
        await asyncio.sleep(0.01)
        assert states == ["started", "stopped", "closed"]
        assert client.mic_open is False
        assert fake.writes[-1] == (TX.lower(), bytes((0x0D, 0x00)), True)

        await client.close()

    asyncio.run(scenario())


def test_chromecast_toggle_mode_handles_device_open_failed(monkeypatch):
    async def scenario():
        fake = _FakeBleakClient("AA:BB")
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        states = []
        client = AtvvClient("AA:BB", VoiceEvents(on_audio_state=states.append), variant="chromecast", voice_mode="toggle")
        await client.connect(timeout=2.0)

        fake.emit(CONTROL, bytes((0x04, 0x03, 0x02, 0x05)))
        fake.emit(CONTROL, bytes((0x00, 0x02)))
        await asyncio.sleep(0.01)
        assert client._toggle_opening is True

        # 设备拒绝软件开麦
        fake.emit(CONTROL, bytes((0x0C, 0x00)))
        assert states == ["started", "stopped"]
        assert client.mic_open is False
        assert client._toggle_opening is False
        await client.close()

    asyncio.run(scenario())


def test_chromecast_caps_retry_and_disconnect_cancels_keepalive(monkeypatch):
    async def scenario():
        fake = _FakeBleakClient("AA:BB", caps_reply=None)
        calls = 0

        async def write_side_effect(uuid, data, response=False):
            nonlocal calls
            payload = bytes(data)
            fake.writes.append((uuid.lower(), payload, response))
            if payload == atvv.GET_CAPABILITIES_CHROMECAST_V10:
                calls += 1
                if calls >= 2:
                    fake.emit(CONTROL, CHROMECAST_CAPS)

        fake.write_gatt_char = write_side_effect
        monkeypatch.setattr(atvv_client, "make_client", lambda address, disconnected_callback=None: fake)
        client = AtvvClient("AA:BB", VoiceEvents(), variant="chromecast")

        # 缩短等待以加快测试
        orig_req = client.request_capabilities

        async def fast_req(wait=4.0, on_request=False):
            return await orig_req(wait=0.05, on_request=on_request)

        monkeypatch.setattr(client, "request_capabilities", fast_req)
        await client.connect(timeout=2.0)
        assert client.caps is not None
        assert calls == 2

        task = client._keepalive_task
        assert task is not None and not task.done()
        client._on_disconnected(fake)
        await asyncio.sleep(0.01)
        assert task.cancelled() or task.done()
        assert client._keepalive_task is None
        assert client._closed is True

    asyncio.run(scenario())


# ------------------------------------------------------------------ 软限幅 / 音频


def test_postprocess_soft_limiter_smooth_and_bounded():
    samples = [0, 10000, 20000, 30000, 32767, -30000, -32768]
    out = atvv.postprocess(samples, gain_db=12.0)
    assert all(-32768 <= v <= 32767 for v in out)
    # 软限幅应保持单调性，高电平处不至于全部死平在 32767（前一点略小于峰值或逼近峰值）
    assert out[2] > out[1] > out[0]
    assert out[3] <= 32767 and out[5] >= -32768


def test_streaming_resampler_polyphase_3x_dc_and_continuity():
    resampler = audio._StreamingResampler(16000, 48000)
    # 连续 DC 信号分块处理后，稳态值应严格保持为 1000（零增益偏移）
    c1 = resampler.process(np.full(240, 1000, dtype=np.int16))
    c2 = resampler.process(np.full(240, 1000, dtype=np.int16))
    assert c1.size == 720 and c2.size == 720
    assert np.all(np.abs(c2 - 1000) <= 2)

    # 正弦波分块输出应与整段输出完全一致（无块边界咔哒声）
    t = np.arange(960, dtype=np.float64) / 16000.0
    wave_16k = np.rint(12000.0 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.int16)
    r_whole = audio._StreamingResampler(16000, 48000)
    whole = r_whole.process(wave_16k)
    r_chunk = audio._StreamingResampler(16000, 48000)
    chunked = np.concatenate([r_chunk.process(wave_16k[i:i + 240]) for i in range(0, 960, 240)])
    assert np.array_equal(whole, chunked)


def test_streaming_resampler_linear_44k_continuity():
    t = np.arange(800, dtype=np.float64) / 16000.0
    wave_16k = np.rint(10000.0 * np.sin(2.0 * np.pi * 400.0 * t)).astype(np.int16)
    r_whole = audio._StreamingResampler(16000, 44100)
    whole = r_whole.process(wave_16k)
    r_chunk = audio._StreamingResampler(16000, 44100)
    chunked = np.concatenate([r_chunk.process(wave_16k[i:i + 160]) for i in range(0, 800, 160)])
    assert whole.size > 0
    assert abs(int(whole.size) - int(chunked.size)) <= 2
    n = min(whole.size, chunked.size)
    assert np.all(np.abs(whole[:n].astype(np.int32) - chunked[:n].astype(np.int32)) <= 2)


def test_blackhole_ring_buffer_wraparound_and_stereo_output(monkeypatch):
    class _FakeOutputStream:
        def __init__(self, samplerate, channels, dtype, device, blocksize, callback):
            self.samplerate = samplerate
            self.channels = channels
            self.callback = callback
            self.stopped = False
            self.closed = False

        def start(self):
            pass

        def stop(self):
            self.stopped = True

        def close(self):
            self.closed = True

    fake_sd = SimpleNamespace(
        query_devices=lambda idx=None: (
            {"name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2, "default_samplerate": 48000.0}
            if idx is not None
            else [{"name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2, "default_samplerate": 48000.0}]
        ),
        OutputStream=_FakeOutputStream,
    )
    monkeypatch.setattr(audio, "sd", fake_sd)

    sink = audio.BlackHoleSink("BlackHole")
    sink.open()
    stream = sink._stream
    assert stream.channels == 2

    # 直接测试环形缓冲回绕
    sink._ring_write(np.arange(sink._capacity - 10, dtype=np.int16) % 1000)
    out = np.zeros(sink._capacity - 20, dtype=np.int16)
    assert sink._ring_read(out) == sink._capacity - 20
    wrap_data = np.array([101, 102, 103, 104, 105] * 6, dtype=np.int16)
    sink._ring_write(wrap_data)
    out2 = np.zeros(40, dtype=np.int16)
    taken = sink._ring_read(out2)
    assert taken == 40
    assert np.array_equal(out2[10:], wrap_data)

    # 通过 callback 验证双声道复制
    sink._ring_write(np.full(100, 1234, dtype=np.int16))
    stereo = np.zeros((100, 2), dtype=np.int16)
    stream.callback(stereo, 100, None, None)
    assert np.all(stereo[:, 0] == 1234)
    assert np.all(stereo[:, 1] == 1234)

    # drain on close 不会卡死（即使没有真实 PortAudio 线程）
    sink._wrote_any = False
    sink.close()
    assert stream.stopped and stream.closed


# --------------------------------------------------------------- 设备与 HID


def test_devices_support_google_streamer_and_3byte_consumer_report():
    assert devices.find_profile_by_hid(0x18D1, 0x9452).id == devices.CHROMECAST_REMOTE
    assert devices.find_profile_by_hid(0x18D1, 0x9453).id == devices.CHROMECAST_REMOTE
    assert devices.find_profile_by_name("Google TV Streamer Remote").id == devices.CHROMECAST_REMOTE
    assert devices.find_profile_by_name("Google TV Remote").id == devices.CHROMECAST_REMOTE
    # 3 字节 Consumer Control 带 Report ID 前缀
    assert devices.decode_chromecast_button(bytes((0x02, 0x41, 0x00))) == "ok"
    assert devices.decode_chromecast_button(bytes((0x01, 0x24, 0x02))) == "back"
    assert devices.decode_chromecast_button(bytes((0x02, 0x00, 0x00))) is None


def test_hid_reader_releases_buttons_on_disconnect(monkeypatch):
    seen = []

    class _FakeHandle:
        def __init__(self):
            self.calls = 0

        def open_path(self, path):
            pass

        def set_nonblocking(self, flag):
            pass

        def read(self, size, timeout):
            self.calls += 1
            if self.calls == 1:
                return [0x07, 0, 0, 0, 0, 0, 0, 0]  # ok 按下
            raise OSError("device disconnected")

        def close(self):
            pass

    fake_hid = SimpleNamespace(device=_FakeHandle)
    monkeypatch.setattr(hid, "hid", fake_hid)
    info = hid.HidDeviceInfo(
        path=b"p", vendor_id=0x18D1, product_id=0x9450, product_name="Chromecast Remote",
        profile_id=devices.CHROMECAST_REMOTE,
    )
    reader = hid.HidReader(info, on_buttons=seen.append)
    reader._run()
    assert seen == [frozenset({"ok"}), frozenset()]


# ------------------------------------------- 配置 / 守护进程 / 热键 / 转写


def test_voice_config_roundtrip_new_fields(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg = mapping.MappingConfig.load(cfg_path)
    cfg.voice.type_method = "unicode"
    cfg.voice.hotkey = ["alt", "space"]
    cfg.voice.hotkey_mode = "hold"
    cfg.voice.keep_wav_count = 15
    cfg.save()

    loaded = mapping.MappingConfig.load(cfg_path)
    assert loaded.voice.type_method == "unicode"
    assert loaded.voice.hotkey == ["alt", "space"]
    assert loaded.voice.hotkey_mode == "hold"
    assert loaded.voice.keep_wav_count == 15


def test_voice_session_rms_and_wav_pruning(monkeypatch, tmp_path):
    voice_dir = tmp_path / "voice"
    voice_dir.mkdir()
    monkeypatch.setattr(daemon, "VOICE_DIR", voice_dir)

    # 预置 3 个旧 WAV
    for i in range(3):
        p = voice_dir / f"old-{i}.wav"
        p.write_bytes(b"RIFF")
        import os
        os.utime(p, (1000 + i, 1000 + i))

    fake_link = SimpleNamespace(calls=[], request_mic=lambda opened: fake_link.calls.append(opened))
    cfg = mapping.MappingConfig.create_default(path=tmp_path / "cfg.json")
    cfg.voice.sink = "wav"
    cfg.voice.transcribe = False
    cfg.voice.keep_wav_count = 2
    d = SimpleNamespace(link=fake_link, config=cfg)

    session = daemon.VoiceSession(d)
    assert session.start() is True
    session.write_pcm(np.full(8000, 1000, dtype=np.int16))
    summary = session.stop()
    assert summary["rms"] > 0
    assert summary["peak"] == 1000
    assert session.last_wav_path == session.path
    # 最多保留 2 个 WAV
    assert len(list(voice_dir.glob("*.wav"))) == 2


def test_daemon_reload_config_and_hotkey_sync(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg = mapping.MappingConfig.create_default(path=cfg_path)
    cfg.voice.gain_db = 4.0
    cfg.voice.mode = "hold"
    cfg.voice.hotkey = ["alt", "space"]
    cfg.voice.hotkey_mode = "hold"
    cfg.save()

    d = daemon.Daemon(config_path=cfg_path, dry_run=True, verbose=False)
    calls = []
    d.executor.key_hold = lambda keys, down: calls.append(("hold", list(keys), down))
    d.executor.post_key_combo = lambda keys, hold=0.0: calls.append(("combo", list(keys)))

    d._sync_voice_hotkey(True)
    d._sync_voice_hotkey(False)
    d._sync_voice_hotkey(False)  # 重复 stop 不再发按键
    assert calls == [("hold", ["alt", "space"], True), ("hold", ["alt", "space"], False)]

    # 修改配置并重载
    cfg.voice.gain_db = 14.0
    cfg.voice.mode = "toggle"
    cfg.double_click_seconds = 0.22
    cfg.save()
    assert d.reload_config() is True
    assert d.link.gain_db == 14.0
    assert d.link.voice_mode == "toggle"
    assert d.router.options.double_click_seconds == 0.22


def test_transcribe_handles_spaces_in_paths(tmp_path):
    spaced_dir = tmp_path / "dir with spaces"
    spaced_dir.mkdir()
    wav_path = spaced_dir / "my voice clip.wav"
    with wave.open(str(wav_path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * 1600)

    res = transcribe.transcribe(wav_path, "/bin/echo {wav}", model_path="", language="zh")
    assert res.ok
    assert res.text == str(wav_path)


def test_standalone_modifier_fn_dry_run_and_flags_changed(monkeypatch, capsys):
    executor = actions.Executor(dry_run=True, verbose=True)
    executor.key_hold(["fn"], True)
    executor.key_hold(["fn"], False)
    executor.post_key_combo(["fn"], hold=0.01)
    out = capsys.readouterr().out
    assert "mod 63 down" in out
    assert "mod 63 up" in out

    posted = []

    class _FakeQuartz:
        kCGEventFlagsChanged = 12
        kCGEventFlagMaskSecondaryFn = 0x800000
        kCGEventFlagMaskCommand = 0x100000
        kCGEventFlagMaskControl = 0x40000
        kCGEventFlagMaskAlternate = 0x80000
        kCGEventFlagMaskShift = 0x20000
        kCGHIDEventTap = 0

        @staticmethod
        def CGEventCreateKeyboardEvent(_src, keycode, down):
            return {"keycode": keycode, "down": down, "type": None, "flags": None}

        @staticmethod
        def CGEventSetType(ev, ev_type):
            ev["type"] = ev_type

        @staticmethod
        def CGEventSetFlags(ev, flags):
            ev["flags"] = flags

        @staticmethod
        def CGEventPost(tap, ev):
            posted.append((tap, dict(ev)))

    monkeypatch.setattr(actions, "HAS_QUARTZ", True)
    monkeypatch.setattr(actions, "Quartz", _FakeQuartz)
    real_exec = actions.Executor(dry_run=False, verbose=False)
    real_exec.key_hold(["fn"], True)
    real_exec.key_hold(["fn"], False)
    assert posted == [
        (0, {"keycode": 63, "down": True, "type": 12, "flags": 0x800000}),
        (0, {"keycode": 63, "down": False, "type": 12, "flags": 0}),
    ]


def test_daemon_sync_voice_hotkey_fn_hold(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg = mapping.MappingConfig.create_default(path=cfg_path)
    cfg.voice.hotkey = ["fn"]
    cfg.voice.hotkey_mode = "hold"
    cfg.save()

    d = daemon.Daemon(config_path=cfg_path, dry_run=True, verbose=False)
    calls = []
    d.executor.key_hold = lambda keys, down: calls.append((list(keys), down))
    d._sync_voice_hotkey(True)
    d._sync_voice_hotkey(False)
    assert calls == [(["fn"], True), (["fn"], False)]


def test_chromecast_9byte_keyboard_and_consumer_reports():
    # 9 字节 Chromecast 报告（含 Report ID）
    assert devices.decode_chromecast_button(bytes((0x01, 0x07, 0, 0, 0, 0, 0, 0, 0))) == "ok"
    assert devices.decode_chromecast_button(bytes((0x01, 0x00, 0, 0, 0, 0, 0, 0, 0))) is None
    # 标准 8 字节与 9 字节 USB HID Keyboard 报告
    assert devices.decode_chromecast_button(bytes((0, 0, 0x4F, 0, 0, 0, 0, 0))) == "right"
    assert devices.decode_chromecast_button(bytes((0, 0, 0x50, 0, 0, 0, 0, 0))) == "left"
    assert devices.decode_chromecast_button(bytes((0, 0, 0x28, 0, 0, 0, 0, 0))) == "ok"
    assert devices.decode_chromecast_button(bytes((0x02, 0, 0, 0x52, 0, 0, 0, 0, 0))) == "up"
    assert devices.decode_chromecast_button(bytes((0x02, 0, 0, 0x29, 0, 0, 0, 0, 0))) == "back"
    # 3 字节 Consumer Control（Report ID 0x04）
    assert devices.decode_chromecast_button(bytes((0x04, 0xE9, 0x00))) == "volume_up"
    assert devices.decode_chromecast_button(bytes((0x04, 0xEA, 0x00))) == "volume_down"


def test_chromecast_watching_shows_gestures_and_repeats(tmp_path):
    from remotemic_mac import events

    cfg = mapping.MappingConfig.create_default(devices.CHROMECAST_REMOTE, tmp_path / "c.json")
    plans = cfg.plans()
    # 左右上下与音量加减支持长按连发
    for key in ("up", "down", "left", "right", "volume_up", "volume_down"):
        assert plans[key].repeat is True, key

    # OK 键：单击立即触发 space（无双击延迟），长按触发 media/play_pause
    router = events.GestureRouter(plans, cfg.gesture_options())
    fired_single = router.feed(events.Edge("ok", "down", 1.0)) + router.feed(events.Edge("ok", "up", 1.1))
    assert [(f.button, f.trigger) for f in fired_single] == [("ok", events.Trigger.SINGLE)]
    assert cfg.action_for("ok", "single").kind == "space"

    router.feed(events.Edge("ok", "down", 2.0))
    fired_long = router.tick(2.6)
    assert [(f.button, f.trigger) for f in fired_long] == [("ok", events.Trigger.LONG)]
    assert cfg.action_for("ok", "long").kind == "media"
    assert cfg.action_for("ok", "long").value == "play_pause"


def test_hid_reader_exclusive_open_fallback_and_unknown_report(monkeypatch):
    exclusive_calls = []
    errors = []
    unknowns = []

    class _FakeHandle:
        open_attempts = 0

        def open_path(self, _path):
            _FakeHandle.open_attempts += 1
            if _FakeHandle.open_attempts == 1:
                raise OSError("exclusive seize failed")

        def set_nonblocking(self, _flag):
            pass

        def read(self, _size, _timeout):
            if not unknowns:
                return [0xAA, 0xBB, 0xCC, 0xDD]
            raise OSError("done")

        def close(self):
            pass

    monkeypatch.setattr(hid, "_set_darwin_open_exclusive", lambda ex: exclusive_calls.append(ex) or True)
    monkeypatch.setattr(hid, "hid", SimpleNamespace(device=_FakeHandle))
    info = hid.HidDeviceInfo(
        path=b"p", vendor_id=0x18D1, product_id=0x9450, product_name="Chromecast Remote",
        profile_id=devices.CHROMECAST_REMOTE,
    )
    reader = hid.HidReader(
        info,
        on_buttons=lambda _b: None,
        on_error=errors.append,
        suppress_system_keys=True,
        on_unknown_report=unknowns.append,
    )
    reader._run()
    assert exclusive_calls == [True, False]
    assert unknowns == [bytes((0xAA, 0xBB, 0xCC, 0xDD))]
    assert any("非独占" in e for e in errors)


def test_voice_link_pause_for_pairing_and_resume():
    link = daemon.VoiceLink(device_id=devices.CHROMECAST_REMOTE)
    link.pause_for_pairing(120.0)
    assert link._paused_until > time.monotonic() + 100.0
    assert link._force_reconnect is True
    link.nudge_reconnect(resume_if_paused=True)
    assert link._paused_until == 0.0


def test_find_remote_connected_only_never_scans(monkeypatch):
    connected_item = {
        "address": "UUID-CC",
        "name": "Chromecast Remote",
        "rssi": None,
        "services": [],
        "atvv": False,
        "profile": devices.CHROMECAST_REMOTE,
        "profile_name": "谷歌 Chromecast 遥控器",
        "supported": True,
        "connected": True,
        "ble_device": object(),
    }

    async def forbidden_scan(timeout=10.0):
        raise AssertionError("connected_only=True 不应调用 scan()")

    async def forbidden_discover(timeout=10.0):
        raise AssertionError("connected_only=True 不应调用 _discover_raw()")

    monkeypatch.setattr(ble, "scan", forbidden_scan)
    monkeypatch.setattr(ble, "_discover_raw", forbidden_discover)

    # 已连接时直接返回
    monkeypatch.setattr(ble, "retrieve_connected", lambda timeout=3.0: asyncio.sleep(0, result=[connected_item]))
    found = asyncio.run(ble.find_remote(device_id=devices.CHROMECAST_REMOTE, connected_only=True))
    assert found is not None and found["address"] == "UUID-CC"

    # 未连接时返回 None，绝不扫描抢连
    monkeypatch.setattr(ble, "retrieve_connected", lambda timeout=3.0: asyncio.sleep(0, result=[]))
    missing = asyncio.run(ble.find_remote(device_id=devices.CHROMECAST_REMOTE, connected_only=True))
    assert missing is None



