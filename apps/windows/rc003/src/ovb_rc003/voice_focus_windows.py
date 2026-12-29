"""Windows foreground identity and focus tracking shared by voice features."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import threading

_EVENT_SYSTEM_FOREGROUND = 3
_GA_ROOT = 2
_WM_QUIT = 0x0012


@dataclass(frozen=True)
class InputTarget:
    hwnd: int
    pid: int
    thread_id: int
    focus_hwnd: int
    focus_pid: int
    focus_thread_id: int


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("active", wintypes.HWND), ("focus", wintypes.HWND),
        ("capture", wintypes.HWND), ("menu", wintypes.HWND),
        ("move_size", wintypes.HWND), ("caret", wintypes.HWND),
        ("caret_rect", wintypes.RECT),
    ]


def _user32():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.GetWindowThreadProcessId.restype = wintypes.DWORD
    user.GetGUIThreadInfo.argtypes = (wintypes.DWORD, ctypes.POINTER(_GuiThreadInfo))
    user.GetGUIThreadInfo.restype = wintypes.BOOL
    return user


def current_target(*, allow_unfocused=False) -> InputTarget:
    user = _user32()
    hwnd = user.GetForegroundWindow()
    pid, focus_pid = wintypes.DWORD(), wintypes.DWORD()
    tid = user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    info = _GuiThreadInfo()
    info.size = ctypes.sizeof(info)
    if not hwnd or not tid or not pid.value or not user.GetGUIThreadInfo(tid, ctypes.byref(info)):
        raise OSError("Voice input target is unavailable")
    if not info.focus:
        if allow_unfocused and user.GetForegroundWindow() == hwnd:
            return InputTarget(int(hwnd), pid.value, tid, 0, 0, 0)
        raise OSError("Voice input target is unavailable")
    focus_tid = user.GetWindowThreadProcessId(info.focus, ctypes.byref(focus_pid))
    if not focus_tid or not focus_pid.value or user.GetForegroundWindow() != hwnd:
        raise OSError("Voice input target changed while reading focus")
    # Modern Notepad's edit control can have a different thread from its frame.
    return InputTarget(int(hwnd), pid.value, tid, int(info.focus), focus_pid.value, focus_tid)


def root_window(user, hwnd):
    if not hwnd:
        return None
    ancestor = user.GetAncestor
    ancestor.argtypes = (wintypes.HWND, wintypes.UINT)
    ancestor.restype = wintypes.HWND
    return ancestor(hwnd, _GA_ROOT)


class ForegroundWatch:
    """Latch every foreground transition away, including an immediate return."""

    def __init__(self, target):
        self.target = target
        self.lost = threading.Event()
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.thread_id = 0

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="native-voice-focus").start()
        return self.ready.wait(.5) and self.is_current()

    def is_current(self):
        return not self.lost.is_set() and self.target.is_current()

    def close(self):
        self.closed.set()
        if self.thread_id:
            ctypes.WinDLL("user32").PostThreadMessageW(self.thread_id, _WM_QUIT, 0, 0)

    def _run(self):
        try:
            self._watch_foreground()
        except (AttributeError, OSError):
            self.lost.set()
            self.ready.set()

    def _observe_foreground(self, user, hwnd):
        # Chromium may focus a render child when recording starts. A different
        # top-level window still cancels, including another window of this app.
        if root_window(user, hwnd) != self.target.window.hwnd:
            self.lost.set()

    def _watch_foreground(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(
            None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG,
            wintypes.LONG, wintypes.DWORD, wintypes.DWORD,
        )

        @callback_type
        def foreground_changed(_hook, _event, hwnd, *_):
            self._observe_foreground(user, hwnd)

        user.SetWinEventHook.argtypes = (
            wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, callback_type,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        )
        user.SetWinEventHook.restype = wintypes.HANDLE
        user.UnhookWinEvent.argtypes = (wintypes.HANDLE,)
        user.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                     wintypes.UINT, wintypes.UINT)
        user.GetMessageW.restype = wintypes.BOOL
        user.PeekMessageW.argtypes = (*user.GetMessageW.argtypes, wintypes.UINT)
        message = wintypes.MSG()
        user.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)
        self.thread_id = kernel.GetCurrentThreadId()
        hook = user.SetWinEventHook(_EVENT_SYSTEM_FOREGROUND, _EVENT_SYSTEM_FOREGROUND,
                                    None, foreground_changed, 0, 0, 0)
        if not hook:
            self.lost.set()
        self.ready.set()
        if not hook:
            return
        try:
            while not self.closed.is_set() and user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                pass
            if not self.closed.is_set():
                self.lost.set()
        finally:
            user.UnhookWinEvent(hook)
            self.thread_id = 0
