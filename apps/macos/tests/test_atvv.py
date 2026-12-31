"""ATVV 协议层的离线测试：能力协商、开/关麦命令、ADPCM 解码与后处理。"""

import pytest

from remotemic_mac import atvv


def test_caps_v10_prefers_16k_when_codec_hi_bit_set():
    payload = bytes((0x0B, 0x01, 0x00, 0x03, 0x03, 0x00, 0x78))
    caps = atvv.ATVVCapabilities.parse(payload)
    assert caps is not None
    assert caps.version == 0x0100
    assert caps.selected_codec == 0x02
    assert caps.sample_rate == 16000.0
    assert caps.frame_size == 0x0078 == atvv.DEFAULT_FRAME_SIZE
    assert caps.ptt and caps.htt


def test_caps_v10_without_audio_codec_is_8k():
    payload = bytes((0x0B, 0x01, 0x00, 0x01, 0x00, 0x00, 0x78))
    caps = atvv.ATVVCapabilities.parse(payload)
    assert caps is not None
    assert caps.sample_rate == 8000.0


def test_caps_legacy_layout_uses_byte4_and_byte8():
    payload = bytes((0x0B, 0x00, 0x0F, 0x00, 0x02, 0x00, 0x78, 0x00, 0x00))
    caps = atvv.ATVVCapabilities.parse(payload)
    assert caps is not None
    assert caps.version == 0x000F
    assert caps.sample_rate == 16000.0
    assert caps.frame_size == 120


def test_caps_rejects_malformed():
    assert atvv.ATVVCapabilities.parse(b"") is None
    assert atvv.ATVVCapabilities.parse(bytes((0x0C, 0x00))) is None


def test_mic_commands_follow_version():
    assert atvv.mic_open_command(0x0100) == bytes((0x0C, 0x00))
    assert atvv.mic_open_command(0x000F) == bytes((0x0C, 0x00, 0x00))
    assert atvv.mic_close_command(0x0100, 7) == bytes((0x0D, 0x07))
    assert atvv.mic_close_command(0x000F, 7) == bytes((0x0D,))


def test_get_capabilities_constants():
    assert atvv.GET_CAPABILITIES_V10 == bytes((0x0A, 0x01, 0x00, 0x00, 0x03, 0x03))
    assert atvv.GET_CAPABILITIES_ON_REQUEST_V10 == bytes((0x0A, 0x01, 0x00, 0x00, 0x03, 0x00))


def test_adpcm_decode_two_samples_per_byte_high_nibble_first():
    decoder = atvv.IMAADPCMDecoder()
    decoder.reset()
    samples = decoder.decode(bytes((0x00,)))
    # 每字节 2 个采样：0x00 = 两个 nibble 0（step 7），predictor 0 -> 0
    assert samples == [0, 0]
    assert len(decoder.decode(bytes((0x00, 0x00)))) == 4

    decoder.reset()
    samples = decoder.decode(bytes((0x11,)))
    # 0x11 = nibble 1,1：每个 +step/8*... 均为正增量
    assert len(samples) == 2
    assert samples[0] > 0 and samples[1] > samples[0]


def test_adpcm_step_index_saturates():
    decoder = atvv.IMAADPCMDecoder()
    decoder.reset(0, 88)
    samples = decoder.decode(bytes((0xFF, 0xFF)))
    assert decoder.step_index <= 88
    assert all(-32768 <= sample <= 32767 for sample in samples)


def test_dc_high_pass_removes_offset():
    filt = atvv.DCHighPassFilter()
    values = [1000] * 40
    out = filt.process(values)
    assert len(out) == len(values)
    assert abs(out[-1]) < abs(values[0])


def test_postprocess_applies_gain_and_clamps():
    centered = [100, 200, 300]
    out = atvv.postprocess(centered, gain_db=6.0)
    assert all(isinstance(sample, int) for sample in out)
    # +6 dB ≈ ×2，3 抽头平滑会把峰值压低，但必须高于原值太多才算没生效
    assert max(out) > max(centered)

    loud = [30000, 32000, 30000]
    clamped = atvv.postprocess(loud, gain_db=24.0)
    assert all(-32768 <= sample <= 32767 for sample in clamped)


def test_frame_accumulator_regroups_partial_frames():
    acc = atvv.FrameAccumulator()
    payload = bytes(range(60))
    first = acc.append(payload, 120)
    assert first == []
    second = acc.append(bytes(range(60, 120)), 120)
    assert len(second) == 1
    assert len(second[0]) == 120

    # 超出 120 的部分留到下一帧
    third = acc.append(bytes(range(240)), 120)
    assert len(third) == 2
