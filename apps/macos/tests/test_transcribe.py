"""转写封装测试：用 echo 假命令验证命令模板渲染与失败路径。"""

import wave
from pathlib import Path

import pytest

from remotemic_mac import transcribe


@pytest.fixture()
def wav_file(tmp_path: Path) -> Path:
    path = tmp_path / "voice.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * 1600)
    return path


def test_binary_available_detects_missing_binary():
    ok, reason = transcribe.binary_available("definitely-not-a-real-binary -x")
    assert ok is False
    assert "找不到可执行文件" in reason


def test_binary_available_accepts_echo():
    ok, _ = transcribe.binary_available("/bin/echo hi")
    assert ok is True


def test_transcribe_reads_stdout_when_no_txt(wav_file: Path):
    result = transcribe.transcribe(wav_file, "/bin/echo 你好 mac", model_path="", language="zh")
    assert result.ok
    assert result.text == "你好 mac"


def test_transcribe_reads_stub_txt(wav_file: Path):
    template = f"/bin/sh -c 'printf 识别结果 > {{stub}}.txt'"
    result = transcribe.transcribe(wav_file, template)
    assert result.ok
    assert result.text == "识别结果"


def test_transcribe_reports_missing_wav(tmp_path: Path):
    result = transcribe.transcribe(tmp_path / "nope.wav", "/bin/echo hi")
    assert not result.ok
    assert "不存在" in result.error


def test_transcribe_reports_nonzero_exit(wav_file: Path):
    result = transcribe.transcribe(wav_file, "/bin/sh -c 'echo boom >&2; exit 3'")
    assert not result.ok
    assert "exit 3" in result.error


def test_transcribe_expands_home_in_model_path(wav_file: Path):
    result = transcribe.transcribe(wav_file, "/bin/echo {model}", model_path="~/models/x.bin")
    assert result.ok
    assert str(Path.home()) in result.text


def test_install_hint_mentions_brew_and_model():
    hint = transcribe.install_hint()
    assert "whisper-cpp" in hint
    assert "ggml-base.bin" in hint


def test_model_exists_handles_missing(tmp_path: Path):
    assert transcribe.model_exists(str(tmp_path / "x.bin")) is False
    file = tmp_path / "x.bin"
    file.write_bytes(b"0")
    assert transcribe.model_exists(str(file)) is True
