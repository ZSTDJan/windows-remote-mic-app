"""Bounded FIFO worker for blocking audio playback writes."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time
from typing import Callable, Optional, Sequence


DEFAULT_MAX_PENDING_FRAMES = 64
DEFAULT_FLUSH_TIMEOUT_SECONDS = 5.0
DEFAULT_STOP_TIMEOUT_SECONDS = 5.0


class PlaybackWorkerError(RuntimeError):
    """Base class for playback worker failures."""


class PlaybackBackpressureError(PlaybackWorkerError):
    """Raised when the bounded PCM queue cannot accept another frame."""


class PlaybackFlushTimeoutError(PlaybackWorkerError):
    """Raised when a FIFO flush barrier does not complete in time."""


@dataclass(frozen=True)
class PlaybackFlushResult:
    completed: bool
    error: Optional[BaseException] = None

    @property
    def ok(self) -> bool:
        return self.completed and self.error is None


@dataclass
class _QueuedFrame:
    samples: tuple
    enqueued_at: float


@dataclass
class _FlushBarrier:
    completed: threading.Event
    error: Optional[BaseException] = None


class PlaybackWriteWorker:
    """Serializes blocking writes without blocking the BLE decode worker."""

    def __init__(
        self,
        write: Callable[[Sequence[int]], None],
        on_error: Callable[[BaseException], None],
        *,
        max_pending_frames: int = DEFAULT_MAX_PENDING_FRAMES,
        thread_name: str = "audio-playback-write",
    ) -> None:
        if max_pending_frames <= 0:
            raise ValueError("max_pending_frames must be positive")
        self._write = write
        self._on_error = on_error
        self._queue: deque[_QueuedFrame | _FlushBarrier] = deque()
        self._max_pending_frames = max_pending_frames
        self._thread = threading.Thread(
            target=self._run,
            name=thread_name,
            daemon=True,
        )
        self._state = threading.Condition()
        self._failure: Optional[BaseException] = None
        self._started = False
        self._stopping = False
        self._accepted_frames = self._accepted_samples = 0
        self._rejected_frames = self._discarded_frames = 0
        self._written_frames = self._written_samples = self._failed_frames = 0
        self._queue_peak = 0

    def diagnostic_counts(self):
        """Read-only counters; a completed write proves only the output API call."""
        return dict(queued_frames=self._accepted_frames, queued_samples=self._accepted_samples,
                    rejected_frames=self._rejected_frames, discarded_frames=self._discarded_frames,
                    written_frames=self._written_frames, written_samples=self._written_samples,
                    failed_frames=self._failed_frames, queue_peak=self._queue_peak,
                    pending=self.pending_count, writer_alive=self.is_alive,
                    writer_failed=self.failure is not None, snapshot_atomic=False,
                    write_proof='output_api_returned')

    @property
    def failure(self) -> Optional[BaseException]:
        with self._state:
            return self._failure

    @property
    def is_alive(self) -> bool:
        return self._thread.is_alive()

    @property
    def pending_count(self) -> int:
        with self._state:
            return len(self._queue)

    def start(self) -> None:
        with self._state:
            if self._started:
                return
            if self._stopping:
                raise PlaybackWorkerError("playback worker is stopping")
            # Let stop() see either a fully started thread or no thread.
            self._thread.start()
            self._started = True

    def submit(self, samples: Sequence[int]) -> bool:
        item = _QueuedFrame(tuple(samples), time.monotonic())
        with self._state:
            if not self._started or self._stopping or self._failure is not None:
                self._rejected_frames += 1
                return False
            if len(self._queue) < self._max_pending_frames:
                self._queue.append(item)
                self._accepted_frames += 1
                self._accepted_samples += len(item.samples)
                self._queue_peak = max(self._queue_peak, len(self._queue))
                self._state.notify_all()
                return True
            self._rejected_frames += 1
            oldest = next((frame for frame in self._queue if isinstance(frame, _QueuedFrame)), None)
            oldest_ms = max(0.0, (item.enqueued_at - oldest.enqueued_at) * 1000) if oldest else 0.0
            error = PlaybackBackpressureError(
                f"audio playback queue full: pending={len(self._queue)} oldest_ms={oldest_ms:.1f}"
            )
            self._failure = error
        self._report_failure(error)
        return False

    def flush(
        self,
        timeout: float = DEFAULT_FLUSH_TIMEOUT_SECONDS,
    ) -> PlaybackFlushResult:
        deadline = time.monotonic() + max(0.0, timeout)
        barrier = _FlushBarrier(threading.Event())
        with self._state:
            if not self._started or self._stopping:
                return PlaybackFlushResult(False, self._failure)
            available = self._state.wait_for(
                lambda: self._stopping or len(self._queue) < self._max_pending_frames,
                timeout=max(0.0, deadline - time.monotonic()),
            )
            if self._stopping:
                return PlaybackFlushResult(False, self._failure)
            if available:
                self._queue.append(barrier)
                self._state.notify_all()
        if not available:
            error = PlaybackFlushTimeoutError(
                "audio playback flush barrier could not enter the queue"
            )
            self._record_failure(error)
            return PlaybackFlushResult(False, error)
        remaining = max(0.0, deadline - time.monotonic())
        if not barrier.completed.wait(remaining):
            error = PlaybackFlushTimeoutError(
                "audio playback flush barrier timed out"
            )
            self._record_failure(error)
            return PlaybackFlushResult(False, error)
        return PlaybackFlushResult(True, barrier.error)

    def stop(self, timeout: float = DEFAULT_STOP_TIMEOUT_SECONDS) -> bool:
        with self._state:
            self._stopping = True
            self._state.notify_all()
            if not self._started:
                return True
        if threading.current_thread() is self._thread:
            return False
        self._thread.join(timeout=max(0.0, timeout))
        return not self._thread.is_alive()

    def _run(self) -> None:
        while True:
            with self._state:
                self._state.wait_for(lambda: self._queue or self._stopping)
                if not self._queue:
                    return
                item = self._queue.popleft()
                self._state.notify_all()
                failure = self._failure
            if isinstance(item, _FlushBarrier):
                item.error = failure
                item.completed.set()
                continue
            if failure is not None:
                self._discarded_frames += 1
                continue
            try:
                self._write(item.samples)
                self._written_frames += 1
                self._written_samples += len(item.samples)
            except BaseException as exc:  # noqa: BLE001 - fail worker closed
                self._failed_frames += 1
                self._record_failure(exc)

    def _record_failure(self, error: BaseException) -> None:
        with self._state:
            if self._failure is not None:
                return
            self._failure = error
        self._report_failure(error)

    def _report_failure(self, error: BaseException) -> None:
        try:
            self._on_error(error)
        except Exception:
            pass
