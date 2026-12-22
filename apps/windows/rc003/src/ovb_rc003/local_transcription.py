"""One local recording per bridge. PCM and transcripts stay in memory."""
from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from pathlib import Path
import threading
import time
import weakref

from . import voice_focus_windows, bridge_runtime_status as status, local_voice_assets, win32_input
from . import local_voice_focus
from .audio_playback import SOURCE_SAMPLE_RATE_HZ as RATE

PROVIDER = "local_asr"
IDLE_SECONDS = 60
MAX_SAMPLES = RATE * 610  # longest Google timer plus transport tail
_PREVIEW_START = int(RATE * .30)
_PREVIEW_WINDOW = RATE * 4
_feedback = None
_component_gate = threading.Lock()
_sessions = weakref.WeakSet()


def remove_components(root, expected):
    """Cover the gap before the desktop receives the bridge's busy status."""
    if not _component_gate.acquire(blocking=False):
        raise local_voice_assets.ComponentBusy
    try:
        for session in list(_sessions):
            if Path(session.root) != Path(root):
                continue
            if not session._lock.acquire(blocking=False):
                raise local_voice_assets.ComponentBusy
            try:
                if session._job is not None:
                    raise local_voice_assets.ComponentBusy
                if session._expiry:
                    session._expiry.cancel()
                    session._expiry = None
                session._unload()
            finally:
                session._lock.release()
        return local_voice_assets.remove(root, expected)
    finally:
        _component_gate.release()


def bind_feedback(callback):
    """The desktop owns one Qt signal. Never put text in runtime status or logs."""
    global _feedback
    _feedback = callback


def _show(stage, **fields):
    callback = _feedback
    if callback is not None:
        try:
            callback(dict(stage=stage, **fields))
        except RuntimeError:
            pass  # Qt may already have gone away during desktop shutdown.


def _engine(root):
    from .local_asr_native import Engine
    return Engine(root)


def _target():
    return voice_focus_windows.current_target()


@dataclass
class _Recording:
    pcm: array = field(default_factory=lambda: array("h"))
    ended: threading.Event = field(default_factory=threading.Event)
    cancelled: threading.Event = field(default_factory=threading.Event)
    changed: threading.Event = field(default_factory=threading.Event)
    window: object = None
    watch: voice_focus_windows.ForegroundWatch | None = None
    probe: local_voice_focus.Probe | None = None
    failed: str = ""
    first_sound: int | None = None
    last_sound: int = 0
    next_meter: int = 0
    peak: int = 0

    def is_current(self):
        try:
            return not self.cancelled.is_set() and _target() == self.window
        except OSError:
            return False

    def capture_target(self):
        # The user can freely pick another editor while speaking. Pin the
        # destination only once recording ends, including during model loading.
        try:
            self.window = _target()
            self.watch = voice_focus_windows.ForegroundWatch(self)
            if self.watch.start():
                self.probe = local_voice_focus.Probe(self.window)
        except (OSError, RuntimeError):
            pass


def _chunks(samples):
    # Bound attention memory on long toggle recordings. Prefer a quiet boundary.
    start = 0
    while len(samples) - start > RATE * 50:
        end = min(range(start + RATE * 45, start + RATE * 50, RATE // 50),
                  key=lambda pos: sum(abs(x) for x in samples[pos:pos + RATE // 50]))
        yield samples[start:end]
        start = end
    yield samples[start:]


class LocalTranscription:
    def __init__(self, root, report, logger):
        self.root = root
        self.report = report
        self.logger = logger
        self._lock = threading.RLock()
        self._job = None
        self._engine = None
        self._expiry = None
        with _component_gate:
            _sessions.add(self)

    @property
    def busy(self):
        with self._lock:
            return self._job is not None

    def begin(self):
        if not _component_gate.acquire(blocking=False):
            _show("busy")
            return False
        try:
            return self._begin()
        finally:
            _component_gate.release()

    def _begin(self):
        with self._lock:
            if self._job is not None:
                if self._job.ended.is_set():
                    _show("busy" if self._job.cancelled.is_set() or self._job.failed else "pending")
                return False
            _show("waiting")
            if not local_voice_assets.ready(self.root):
                _show("missing")
                self.report("local_missing")
                return False
            job = _Recording()
            self._job = job
            if self._expiry:
                self._expiry.cancel()
                self._expiry = None
            self.report(status.VOICE_RUNTIME_ACTIVE)
            try:
                threading.Thread(target=self._work, args=(job,), daemon=True,
                                 name="LocalTranscription").start()
            except RuntimeError:
                self._job = None
                self._unload()
                _show("failed")
                self.report("local_failed")
                return False
            return True

    def append(self, samples):
        with self._lock:
            job = self._job
            if not job or job.ended.is_set() or job.failed or not len(samples):
                return
            before = len(job.pcm)
            if before + len(samples) > MAX_SAMPLES:
                job.failed = "local_failed"
                _show("failed")
                return
            job.pcm.extend(samples)
            count = len(job.pcm)
            peak = max(abs(int(min(samples))), abs(int(max(samples))))
            if peak > 32:
                if job.first_sound is None:
                    job.first_sound = before
                job.last_sound = count
            job.peak = max(job.peak, peak)
            if count >= job.next_meter:
                _show("audio", level=min(1., max(0, job.peak - 32) / 4000) ** .5,
                      seconds=count // RATE, loading=self._engine is None)
                job.next_meter = count + RATE // 20
                job.peak = 0
            if _feedback is not None and job.first_sound is not None:
                job.changed.set()

    def finish(self):
        with self._lock:
            job = self._job
            if not job or job.ended.is_set():
                return
            job.ended.set()
            job.changed.set()
            if not job.failed and (job.first_sound is None or len(job.pcm) < RATE // 8):
                job.failed = status.VOICE_RUNTIME_AUDIO_EMPTY
                _show("quiet" if job.pcm else "noAudio")
            elif not job.failed:
                _show("loading" if self._engine is None else "finishing")
                job.capture_target()
            self.report(status.VOICE_RUNTIME_FINISHING)

    def cancel(self, *, no_audio=False):
        with self._lock:
            job = self._job
            if job:
                if not job.cancelled.is_set():
                    if no_audio:
                        _show("interrupted" if job.pcm else "noAudio")
                    else:
                        _show("cancelled")
                    self.report(status.VOICE_RUNTIME_AUDIO_EMPTY if no_audio
                                else status.VOICE_RUNTIME_NOT_TESTED)
                job.cancelled.set()
                job.ended.set()
                job.changed.set()
            elif self._expiry:
                self._expiry.cancel()
                self._expiry = None
                self._unload()

    def _unload(self):
        if self._engine is not None:
            self._engine.close()
            self._engine = None

    def _expire(self):
        with self._lock:
            if not self._job and self._expiry is threading.current_thread():
                self._expiry = None
                self._unload()

    def _check_target(self, job):
        if not job.watch or not job.watch.is_current():
            raise OSError("local voice focus changed")
        return job.window

    def _preview(self, job):
        # One inference at a time. While a preview runs, capture continues and
        # only the latest audio is eligible. A slow CPU falls back to the meter.
        due = 0.
        last = 0
        while not job.ended.is_set():
            job.changed.wait()
            with self._lock:
                job.changed.clear()
                if job.ended.is_set() or job.failed:
                    return
                count = len(job.pcm)
                if (job.first_sound is None or count - job.first_sound < _PREVIEW_START
                        or job.last_sound <= last or time.monotonic() < due):
                    continue
                last = job.last_sound
                offset = max(0, count - _PREVIEW_WINDOW)
                pcm = job.pcm[offset:]
            started = time.monotonic()
            if job.ended.is_set():
                return
            try:
                text = self._engine.recognize(pcm).strip()
            except Exception as exc:
                self.logger.warning("Local preview unavailable: %s", type(exc).__name__)
                return
            elapsed = time.monotonic() - started
            with self._lock:
                if job.ended.is_set() or job.failed:
                    return
                if elapsed > 1.2:
                    _show("slow")
                    return
                if text:
                    _show("preview", text=("…" if offset else "") + text)
            due = started + max(.48, elapsed * 1.4)

    def _recognize(self, job):
        texts = []
        for chunk in _chunks(job.pcm):
            if job.cancelled.is_set():
                return ""
            if any(abs(v) > 32 for v in chunk):
                texts.append(self._engine.recognize(chunk))
        return " ".join("".join(texts).splitlines()).strip()

    def _writable(self, job):
        if job.probe is None or not job.watch or not job.watch.is_current():
            return False
        initial = job.probe.result()
        return (bool(initial) and job.watch.is_current()
                and local_voice_focus.Probe(job.window).result() == initial)

    def _deliver(self, job, text, writable):
        if not text:
            _show("empty")
            return status.VOICE_RUNTIME_AUDIO_EMPTY
        if writable:
            try:
                self._check_target(job)
                win32_input.type_text(text, _target_query=lambda: self._check_target(job))
            except Exception as exc:
                # A partial send is possible. Never retry or erase typed characters.
                self.logger.warning("Local input unavailable: %s", type(exc).__name__)
                _show("uncertain", text=text)
            else:
                _show("done")
                return status.VOICE_RUNTIME_SUCCESS
        else:
            _show("retained", text=text)
        return "local_target"

    def _work(self, job):
        result = "local_failed"
        text = ""
        writable = False
        try:
            if self._engine is None and not job.cancelled.is_set():
                self._engine = _engine(self.root)
                with self._lock:
                    if job.ended.is_set() and not job.failed and not job.cancelled.is_set():
                        _show("finishing")
            self._preview(job)
            job.ended.wait()
            with self._lock:
                if job.cancelled.is_set() or job.failed:
                    return
            text = self._recognize(job)
            if text and not job.cancelled.is_set():
                try:
                    writable = self._writable(job)
                except Exception as exc:
                    self.logger.warning("Local input check failed: %s", type(exc).__name__)
        except Exception as exc:
            # No text, PCM, target identity or native exception messages in logs.
            self.logger.warning("Local transcription failed: %s", type(exc).__name__)
            with self._lock:
                job.failed = "local_failed"
                if not job.cancelled.is_set():
                    _show("failed")
            job.ended.wait()
        finally:
            with self._lock:
                try:
                    if job.cancelled.is_set():
                        result = status.VOICE_RUNTIME_NOT_TESTED
                    elif job.failed:
                        result = job.failed
                    else:
                        result = self._deliver(job, text, writable)
                finally:
                    if job.watch:
                        job.watch.close()
                    job.pcm = array("h")
                    self._job = None
                    if result in ("local_failed", status.VOICE_RUNTIME_NOT_TESTED):
                        self._unload()
                    else:
                        self._expiry = threading.Timer(IDLE_SECONDS, self._expire)
                        self._expiry.daemon = True
                        self._expiry.start()
                    if not job.cancelled.is_set():
                        self.report(result)
