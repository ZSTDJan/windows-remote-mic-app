"""BlackHole 缺失时 VoiceSession 不应丢语音：自动退化为 WAV 落盘。"""

from types import SimpleNamespace

import numpy as np

from remotemic_mac import audio, daemon as daemon_mod


class _FakeLink:
    def __init__(self):
        self.calls = []

    def request_mic(self, opened):
        self.calls.append(opened)


class _FakeDaemon:
    def __init__(self):
        self.link = _FakeLink()
        self.config = SimpleNamespace(voice=SimpleNamespace(
            sink="blackhole", blackhole_name="BlackHole", transcribe=True, type_text=False,
        ))
        self.transcribed = []

    def run_transcription(self, path):
        self.transcribed.append(path)


def _patch_common(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_mod, "VOICE_DIR", tmp_path / "voice")


def test_missing_blackhole_falls_back_to_wav(monkeypatch, tmp_path):
    _patch_common(monkeypatch, tmp_path)

    def boom(name, candidate):
        raise RuntimeError("PortAudioError: Error querying device -1")

    monkeypatch.setattr(audio, "make_sink", boom)
    daemon = _FakeDaemon()
    daemon.config.voice.transcribe = False
    session = daemon_mod.VoiceSession(daemon)
    assert session.start() is True
    assert session.recording and session.path.suffix == ".wav" and session.path.exists()
    assert daemon.link.calls == [True]
    session.write_pcm(np.full(240, 100, dtype=np.int16))
    summary = session.stop()
    assert summary["frames"] == 1 and summary["seconds"] >= 0
    assert daemon.link.calls == [True, False]
    data = session.path.read_bytes()
    assert data[:4] == b"RIFF" and len(data) > 44


def test_missing_blackhole_with_transcribe_does_not_raise(monkeypatch, tmp_path):
    _patch_common(monkeypatch, tmp_path)
    monkeypatch.setattr(audio, "make_sink", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no device")))
    daemon = _FakeDaemon()
    session = daemon_mod.VoiceSession(daemon)
    assert session.start() is True
    session.write_pcm(np.zeros(240, dtype=np.int16))
    # _wav 不应和主 WAV sink 同时打开（否则同一文件被写两遍）
    assert session._wav is None or session._wav is session._sink
    session.stop()
