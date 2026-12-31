"""会话级集成测试：不需要硬件，按真实字节顺序喂 ATVV 控制包与音频包。"""

import numpy as np

from remotemic_mac import atvv
from remotemic_mac.atvv_session import (
    ATVVSession,
    AudioStarted,
    AudioStopped,
    CapsReceived,
    MicButtonPressed,
    PcmStats,
)


CAPS = bytes((0x0B, 0x01, 0x00, 0x03, 0x03, 0x00, 0x78))


def _ready_session() -> ATVVSession:
    session = ATVVSession(gain_db=10.0)
    event = session.handle_control(CAPS)
    assert isinstance(event, CapsReceived)
    return session


def test_session_negotiates_caps_and_exposes_commands():
    session = _ready_session()
    assert session.capabilities is not None
    assert session.capabilities.sample_rate == 16000.0
    assert session.mic_open_command() == bytes((0x0C, 0x00))
    assert session.mic_close_command() == bytes((0x0D, 0x00))


def test_audio_start_opens_mic_and_streams_frames():
    session = _ready_session()
    started = session.handle_control(bytes((atvv.OPCODE_AUDIO_START, 0x00, 0x02, 0x01)))
    assert isinstance(started, AudioStarted)
    assert session.mic_open is True

    # 1 帧 = 120 字节 ADPCM = 240 个 16-bit 采样（16 kHz 下 15 ms）
    batches = session.handle_audio_with_origin(bytes(120), origin=0)
    assert len(batches) == 1
    samples, origin = batches[0]
    assert origin == 0
    assert len(samples) == 240
    assert all(isinstance(sample, int) for sample in samples)

    # 再喂半帧：不足一帧时不应产出
    assert session.handle_audio_with_origin(bytes(60), origin=0) == []


def test_audio_stop_closes_mic_and_late_packets_are_dropped():
    session = _ready_session()
    session.handle_control(bytes((atvv.OPCODE_AUDIO_START, 0x00, 0x02, 0x01)))
    stopped = session.handle_control(bytes((atvv.OPCODE_AUDIO_STOP, 0x00)))
    assert isinstance(stopped, AudioStopped)
    assert session.mic_open is False
    assert session.handle_audio_with_origin(bytes(120), origin=0) == []


def test_audio_sync_reseeds_decoder():
    session = _ready_session()
    session.handle_control(bytes((atvv.OPCODE_AUDIO_START, 0x00, 0x02, 0x01)))
    sync = bytes((atvv.OPCODE_AUDIO_SYNC, 0x00, 0x00, 0x00, 0x40, 0x00, 0x20))
    session.handle_control(sync)
    batches = session.handle_audio_with_origin(bytes(120), origin=0)
    assert len(batches) == 1


def test_mic_button_event_reports_pressed_state():
    session = _ready_session()
    event = session.handle_control(bytes((atvv.OPCODE_MIC_BUTTON, 0x01)))
    assert isinstance(event, MicButtonPressed)
    assert event.pressed is True
    event = session.handle_control(bytes((atvv.OPCODE_MIC_BUTTON, 0x00)))
    assert event.pressed is False


def test_unknown_opcode_is_reported_not_fatal():
    session = _ready_session()
    event = session.handle_control(bytes((0xEE,)))
    assert type(event).__name__ == "UnknownControl"


def test_pcm_stats_verdict_helpers():
    stats = PcmStats()
    stats.reset()
    assert stats.summary()["result"] == "empty"

    stats.add([0] * 16000)
    summary = stats.summary()
    assert summary["result"] == "silent"
    assert summary["peak"] == 0

    stats.reset()
    stats.add([5000, -6000] * 8000)
    summary = stats.summary()
    assert summary["result"] == "signal"
    assert summary["peak"] == 6000

    stats.reset()
    stats.add([1000] * 1000)
    assert stats.summary()["result"] == "too_short"


def test_gain_boost_raises_level():
    quiet = _ready_session()
    quiet.gain_db = 0.0
    loud = _ready_session()
    loud.gain_db = 18.0

    for session in (quiet, loud):
        session.handle_control(bytes((atvv.OPCODE_AUDIO_START, 0x00, 0x02, 0x01)))
        # 持续给非零 nibble，让解码器产生信号
        session.handle_audio_with_origin(bytes((0x55,)) * 240, origin=0)

    def peak(session):
        batches = session.handle_audio_with_origin(bytes((0x55,)) * 120, origin=0)
        return max((abs(v) for samples, _ in batches for v in samples), default=0)

    assert peak(loud) > peak(quiet)
