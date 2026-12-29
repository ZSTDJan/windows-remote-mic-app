"""Own Chatterfly's existing voice-input IPC, without synthetic keyboard input.

Protocol 1 is used by voiceinput.exe itself (verified with component 1.0.0.3670).
The same voice bar can display idle, recording and results. Require a new
capture by the verified voice process together with its UI before sending audio.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
from pathlib import PureWindowsPath
import os
import sys
import threading
import time

from . import voice_playback_session_windows as audio

IPC_WINDOW = "__chatterfly_VoiceInputMessageIpcWnd__"


class VoiceWindowAbsent(OSError):
    """Only an absent endpoint allows a request to start the component."""


class _CopyData(C.Structure):
    _fields_ = [("dwData", C.c_size_t), ("cbData", W.DWORD), ("lpData", C.c_void_p)]


@dataclass(frozen=True)
class Target:
    hwnd: int
    pid: int
    created: int
    process: int


@dataclass(frozen=True)
class _Activity:
    identity: tuple
    state: int = 1


@dataclass(frozen=True)
class _PendingClose:
    """Read-only evidence across in-process receiver restarts. Never retain a handle or callback."""
    pid: int
    created: int
    windows: frozenset[int]
    capture: tuple[str, str, int]
    transport: WindowsTransport

    def still_visible(self):
        # The IPC endpoint can disappear or be replaced independently of
        # the recording bubble. Check the original PID and owned windows.
        if self.windows.isdisjoint(self.transport.visible(self)):
            return False
        if self.transport.active_capture(self) != self.capture:
            return False
        try:
            target = self.transport.discover()
        except VoiceWindowAbsent:
            return True
        try:
            # Only a proven PID reuse invalidates a still-visible match.
            return target.pid != self.pid or target.created == self.created
        finally:
            self.transport.close(target)


# Only one desktop bridge can own the voice route. If its stop has already
# been dispatched, another receiver may own buttons but must not feed audio
# to a possibly still open recorder.
_previous_close = None
_previous_lock = threading.Lock()


def previous_close_pending():
    global _previous_close
    if _previous_close is None:
        return False
    with _previous_lock:
        if _previous_close is None:
            return False
        try:
            if _previous_close.still_visible():
                return True
        except OSError:
            return True
        _previous_close = None
        return False


class WindowsTransport:
    def __init__(self):
        if sys.platform != "win32" or os.environ.get("RC003_DISABLE_LIVE_INPUT") == "1":
            raise OSError("Chatterfly live control is unavailable")
        self.u = C.WinDLL("user32", use_last_error=True)
        self.k = C.WinDLL("kernel32", use_last_error=True)
        self.callback = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        for dll, name, args, result in (
            (self.u, "FindWindowExW", [W.HWND, W.HWND, W.LPCWSTR, W.LPCWSTR], W.HWND),
            (self.u, "GetWindowThreadProcessId", [W.HWND, C.POINTER(W.DWORD)], W.DWORD),
            (self.u, "SendMessageTimeoutW", [W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, C.POINTER(C.c_size_t)], C.c_ssize_t),
            (self.u, "EnumWindows", [self.callback, W.LPARAM], W.BOOL),
            (self.u, "IsWindowVisible", [W.HWND], W.BOOL),
            (self.u, "GetClassNameW", [W.HWND, W.LPWSTR, C.c_int], C.c_int),
            (self.k, "OpenProcess", [W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
            (self.k, "CloseHandle", [W.HANDLE], W.BOOL),
            (self.k, "GetExitCodeProcess", [W.HANDLE, C.POINTER(W.DWORD)], W.BOOL),
            (self.k, "GetProcessTimes", [W.HANDLE] + [C.POINTER(W.FILETIME)] * 4, W.BOOL),
            (self.k, "QueryFullProcessImageNameW", [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)], W.BOOL),
        ):
            function = getattr(dll, name)
            function.argtypes, function.restype = args, result

    def discover(self):
        return self._discover()[0]

    def active_image(self) -> PureWindowsPath:
        """Inspect the unique IPC owner without sending any recording commands."""
        target, image = self._discover()
        try:
            return image
        finally:
            self.close(target)

    def _discover(self):
        hwnd = self.u.FindWindowExW(None, None, None, IPC_WINDOW)
        if not hwnd:
            raise VoiceWindowAbsent("Chatterfly voice IPC target is absent")
        if self.u.FindWindowExW(None, hwnd, None, IPC_WINDOW):
            raise OSError("Chatterfly voice IPC target is ambiguous")
        pid = W.DWORD()
        self.u.GetWindowThreadProcessId(hwnd, C.byref(pid))
        handle = self.k.OpenProcess(0x1000, False, pid.value)
        if not handle:
            raise C.WinError(C.get_last_error())
        try:
            name, size = C.create_unicode_buffer(32768), W.DWORD(32768)
            times = [W.FILETIME() for _ in range(4)]
            if (not self.k.QueryFullProcessImageNameW(handle, 0, name, C.byref(size))
                    or not self.k.GetProcessTimes(handle, *(C.byref(t) for t in times))):
                raise C.WinError(C.get_last_error())
            path = PureWindowsPath(name.value)
            if path.name.lower() != "voiceinput.exe" or "chatterfly" not in [p.lower() for p in path.parts]:
                raise OSError("Chatterfly IPC process identity does not match")
            target = Target(int(hwnd), pid.value, (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime, int(handle))
            if not self.alive(target):
                raise OSError("Chatterfly IPC target changed during discovery")
            return target, path
        except BaseException:
            self.k.CloseHandle(handle)
            raise

    def wake(self, cancelled):
        from . import voice_program_manager

        def skip_launch():
            # A manual launch may already be finishing while we verified the manager.
            return cancelled() or bool(self.u.FindWindowExW(None, None, None, IPC_WINDOW))

        voice_program_manager.wake_chatterfly_voice(cancelled=skip_launch)

    def alive(self, target):
        code, pid = W.DWORD(), W.DWORD()
        if not self.k.GetExitCodeProcess(target.process, C.byref(code)):
            raise C.WinError(C.get_last_error())
        return bool(code.value == 259 and self.u.GetWindowThreadProcessId(target.hwnd, C.byref(pid))
                    and pid.value == target.pid)

    def visible(self, target):
        windows = set()
        incomplete = False
        def visit(hwnd, _):
            nonlocal incomplete
            pid = W.DWORD()
            self.u.GetWindowThreadProcessId(hwnd, C.byref(pid))
            if pid.value == target.pid and self.u.IsWindowVisible(hwnd):
                name = C.create_unicode_buffer(64)
                if not self.u.GetClassNameW(hwnd, name, len(name)):
                    incomplete = True
                    return False
                if name.value in {"VoiceBarWnd", "VoiceBubbleWnd"}:
                    windows.add(int(hwnd))
            return True
        if not self.u.EnumWindows(self.callback(visit), 0) or incomplete:
            raise C.WinError(C.get_last_error())
        return frozenset(windows)

    @staticmethod
    def active_capture(target) -> tuple[str, str, int] | None:
        """Read session metadata only. An incomplete query must not mean idle."""
        active = {s.identity for s in audio.read_capture_sessions({target.pid})
                  if s.pid == target.pid and s.state == 1}
        if len(active) > 1:
            raise OSError("Ambiguous Chatterfly microphone sessions")
        return next(iter(active), None)

    def send(self, target, command):
        if not self.alive(target):
            raise OSError("Chatterfly IPC target exited or changed")
        if command not in (2, 3):
            raise ValueError("unsupported Chatterfly voice command")
        payload = f"{command}\n1\n".encode("ascii")
        buffer = C.create_string_buffer(payload)
        data = _CopyData(1, len(payload), C.cast(buffer, C.c_void_p))
        reply = C.c_size_t()
        C.set_last_error(0)
        if not self.u.SendMessageTimeoutW(target.hwnd, 0x4A, 0, C.addressof(data), 3, 1000, C.byref(reply)):
            # A timeout can still have executed. The owner observes before cleanup.
            raise OSError(C.get_last_error(), "Chatterfly voice command acknowledgement failed")

    def close(self, target):
        self.k.CloseHandle(target.process)


class ChatterflyVoiceControl:
    WAKE_SECONDS = 4.0
    START_SECONDS = 3.0
    STOP_SECONDS = 3.0
    POLL_SECONDS = .05
    CAPTURE_POLL_SECONDS = .25

    def __init__(self, *, logger, on_state=lambda generation, state: None, transport=None):
        self.logger, self.on_state = logger, on_state
        self.transport = transport
        self.lock = threading.RLock()
        self.current_generation = 0
        self.target = None
        self.thread = None
        self._launcher = None
        self._recovering = False
        self.start_failed = False
        self.stop_requested = threading.Event()
        self.confirmed = False
        self.owned_capture = None
        self.stop_sent = False
        self.cleanup_failed = False

    @property
    def cleanup_pending(self):
        with self.lock:
            return self.target is not None

    @property
    def completion_pending(self):
        return self.cleanup_pending and self.stop_requested.is_set() and not self.cleanup_failed

    def _notify(self, generation, state):
        self.logger.info("Chatterfly voice IPC generation=%s state=%s", generation, state)
        try:
            self.on_state(generation, state)
        except Exception:
            self.logger.exception("Chatterfly voice state callback failed")

    def start(self, *, cancelled=None):
        with self.lock:
            if self._recovering or self.target is not None or cancelled is not None and cancelled():
                return False
            if previous_close_pending():
                return False
            self.transport = self.transport or WindowsTransport()
            try:
                target = self.transport.discover()
            except VoiceWindowAbsent:
                self._begin_attempt()
                self._recovering = True
                try:
                    self._launch_worker(self._recover, cancelled, time.monotonic() + self.WAKE_SECONDS)
                except OSError:
                    self._recovering = False
                    raise
                return True  # Accepted, not ready. The worker must still confirm capture.
            try:
                if not self._can_start(target):
                    return False
                if cancelled is not None and cancelled():
                    return False
                self._begin_attempt()
                self._dispatch_start(target)
                try:
                    self._launch_worker(self._monitor, target)
                except OSError:
                    self.stop_requested.set()
                    self.cleanup_failed = True
                    self.logger.exception("Chatterfly observer could not start; cleanup ownership retained")
                    return False
                return not self.stop_requested.is_set()
            finally:
                if self.target is not target:
                    self.transport.close(target)

    def _can_start(self, target):
        # An idle bar or a guide can stay visible indefinitely. Never toggle a
        # microphone already in use, even while its window is changing.
        if self.transport.active_capture(target) is not None:
            self.logger.warning("Chatterfly microphone already active; start refused")
            return False
        return True

    def _begin_attempt(self):
        self.current_generation += 1
        self.stop_requested.clear()
        self.owned_capture = None
        self.confirmed = self.stop_sent = False
        self.cleanup_failed = self.start_failed = False

    def _dispatch_start(self, target):
        self.target = target
        self.started_at = time.monotonic()
        try:
            self.transport.send(target, 2)
        except OSError:
            self.logger.exception("Chatterfly start acknowledgement failed; observing possible late start")
            self.stop_requested.set()

    def _recover(self, generation, cancelled, deadline):
        def interrupted():
            return (generation != self.current_generation or self.stop_requested.is_set()
                    or (cancelled is not None and cancelled()))

        # Explorer can stall independently of the voice component. Never hold
        # the recording owner past its deadline or queue another shell call.
        launch_failed = threading.Event()

        def request_service():
            try:
                if not interrupted():
                    self.transport.wake(lambda: interrupted() or time.monotonic() >= deadline)
            except Exception:
                self.logger.exception("Chatterfly component launch failed generation=%s", generation)
                launch_failed.set()

        target = None
        abandoned = False
        try:
            if self._launcher is None or not self._launcher.is_alive():
                self.logger.info("Chatterfly voice IPC absent; requesting service generation=%s", generation)
                self._launcher = threading.Thread(target=request_service, name="chatterfly-wake", daemon=True)
                self._launcher.start()
            while not interrupted():
                if launch_failed.is_set():
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError("Chatterfly voice IPC did not appear")
                try:
                    target = self.transport.discover()
                    break
                except VoiceWindowAbsent:
                    self.stop_requested.wait(self.POLL_SECONDS)
            else:
                abandoned = True
            if target is not None:
                with self.lock:
                    idle = self._can_start(target)
                    if interrupted():
                        abandoned = True
                    elif idle and time.monotonic() < deadline:
                        self._dispatch_start(target)
        except Exception:
            self.logger.exception("Chatterfly voice service startup failed generation=%s", generation)
        finally:
            with self.lock:
                self._recovering = False
                dispatched = self.target is not None
                if not dispatched:
                    if target is not None:
                        self.transport.close(target)
                    self.start_failed = not abandoned and not self.stop_requested.is_set()
        if dispatched:
            self._monitor(generation, target)
        elif self.start_failed:
            self._notify(generation, "failed")

    def _launch_worker(self, worker, *args):
        self.thread = threading.Thread(target=worker, args=(self.current_generation, *args),
                                       name="chatterfly-voice-owner", daemon=True)
        try:
            self.thread.start()
        except RuntimeError as exc:
            raise OSError("Chatterfly observer thread could not start") from exc

    def _close_observation(self, target):
        return _PendingClose(target.pid, target.created, self.owned_windows,
                             self.owned_capture, self.transport)

    def stop(self):
        with self.lock:
            self.stop_requested.set()
            if self.target is None:
                return True
            if self.thread is None or not self.thread.is_alive():
                if self.stop_sent and self.cleanup_failed:
                    # The stop was already attempted. Recheck the original UI
                    # without creating another observer or resetting its deadline.
                    target = self.target
                    try:
                        if self._close_observation(target).still_visible():
                            return False
                    except OSError:
                        return False
                    self.transport.close(target)
                    self.target = None
                    self.cleanup_failed = False
                    # The caller holds the shortcut lock. It settles the voice
                    # state itself, so never call back into it from this thread.
                    self.logger.info("Chatterfly voice IPC generation=%s state=closed", self.current_generation)
                    return True
                self._launch_worker(self._monitor, self.target)
            return False  # Completion is the observed close, never the send result.

    def defer_close_on_shutdown(self):
        """Hand off only passive observation, never a command still owed or in flight."""
        global _previous_close
        with self.lock:
            if (self.target is None or not self.confirmed or not self.stop_requested.is_set()
                    or not self.stop_sent or not self.cleanup_failed
                    or self.thread is not None and self.thread.is_alive()):
                return False
            target = self.target
            with _previous_lock:
                if _previous_close is not None:
                    return False
                _previous_close = self._close_observation(target)
            self.transport.close(target)
            self.target = None
            return True

    def activity(self):
        with self.lock:
            target = self.target
            if target is None or not self.confirmed or not self.transport.alive(target):
                return ()
            if not self.transport.visible(target).intersection(self.owned_windows):
                return ()
            if self.transport.active_capture(target) != self.owned_capture:
                return ()
            return (_Activity(("ChatterflyVoiceIpc", target.created, target.pid,
                               target.hwnd, self.current_generation)),)

    def _monitor(self, generation, target):
        outcome, announced = "closed", self.confirmed
        deadline = time.monotonic() + self.STOP_SECONDS
        next_capture_check = 0.0
        retrying_capture = False
        release = False
        try:
            while True:
                if not self.transport.alive(target):
                    if self.stop_sent and self._close_observation(target).still_visible():
                        outcome = "cleanup_pending"
                        break
                    release = True
                    outcome = "closed" if announced else "failed"
                    break
                visible = self.transport.visible(target)
                if self.confirmed and self.owned_windows.isdisjoint(visible):
                    release = True
                    break
                stopping = self.stop_requested.is_set()
                if visible and (not self.confirmed or stopping or time.monotonic() >= next_capture_check):
                    try:
                        capture = self.transport.active_capture(target)
                    except OSError:
                        # Retry one incomplete sample with fresh process/window checks.
                        # Never retry an IPC command or infer closure from a read error.
                        if retrying_capture:
                            raise
                        retrying_capture = True
                        time.sleep(self.POLL_SECONDS)
                        continue
                    retrying_capture = False
                    if not self.transport.alive(target):
                        continue
                    next_capture_check = time.monotonic() + self.CAPTURE_POLL_SECONDS
                    if not self.confirmed and capture is not None:
                        self.owned_capture = capture
                        self.owned_windows = visible
                        self.confirmed = True
                        if not self.stop_requested.is_set():
                            announced = True
                            self._notify(generation, "ready")
                        continue  # Recheck ownership after the callback, including late cancellation.
                    if self.confirmed and capture != self.owned_capture:
                        # The same bar can outlive this recording or host a different one.
                        release = True
                        break
                    if self.confirmed and stopping and not self.stop_sent:
                        self.stop_sent = True  # Never duplicate stop after an ambiguous timeout.
                        deadline = time.monotonic() + self.STOP_SECONDS
                        self.transport.send(target, 3)
                if self.stop_sent and time.monotonic() >= deadline:
                    outcome = "cleanup_pending"
                    break
                if not self.confirmed and time.monotonic() - self.started_at >= self.START_SECONDS:
                    # No confirmed capture. No unowned stop is sent.
                    release, outcome = True, "failed"
                    break
                time.sleep(self.POLL_SECONDS)
        except Exception:
            self.logger.exception("Chatterfly voice observation/cleanup failed; ownership retained")
            outcome = "cleanup_pending"
        finally:
            self.cleanup_failed = outcome == "cleanup_pending"
            if release:
                with self.lock:
                    if self.target is target:
                        self.start_failed = outcome == "failed"
                        self.target = None
                        self.transport.close(target)
            self._notify(generation, outcome)
