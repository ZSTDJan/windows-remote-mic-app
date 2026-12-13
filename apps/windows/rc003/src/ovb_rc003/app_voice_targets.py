"""Route the RC003 microphone gesture to a named application's own voice entry.

The shipped product already knows how to drive a single *voice program*
(WeType, Sogou, Doubao IME, Chatterfly) through that program's global hotkey.
This module adds a second, independent layer: a small registry of desktop
applications that ship their own push-to-talk or dictation control, plus the
glue needed to reach that control without the user touching the mouse.

Two facts shaped the design:

* Not every application exposes a shortcut.  WeChat has real hold shortcuts
  (``Ctrl+Win`` for dictation, right ``Alt`` for a voice message), Hermes,
  DeepSeek Harness and QQ only expose a button.  So the registry records the
  trigger *per target* instead of pretending one mechanism fits all.
* A remote button can be pressed while the target is not running, is running
  without a window, or is running behind another window.  Every press therefore
  goes through the same resolution order: reuse a live window, otherwise
  launch, otherwise fail loudly with a reason the caller can log.

Import-safe on non-Windows hosts: every Windows-only call sits behind
``_require_windows()`` and imports of ``uiautomation``/``win32_input`` happen
lazily, so the registry and the pure state helpers stay unit testable anywhere.
"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Optional, Sequence

# Trigger shapes.
TRIGGER_HOTKEY = "hotkey"
TRIGGER_HOLD = "hold"
TRIGGER_CLICK = "click"
TRIGGER_NATIVE = "native"
# Only bring the application forward and put the caret in its composer. The
# speaking itself is done by the existing microphone pipeline (the configured
# voice program), which types into whatever window is focused at that moment.
TRIGGER_FOCUS = "focus"

VALID_TRIGGERS = frozenset(
    {TRIGGER_HOTKEY, TRIGGER_HOLD, TRIGGER_CLICK, TRIGGER_NATIVE, TRIGGER_FOCUS}
)

# Targets.
TARGET_DOUBAO = "doubao"
TARGET_DOUBAO_VOICE = "doubao_voice"
TARGET_CODEX = "codex"
TARGET_HERMES = "hermes"
TARGET_DSH = "dsh"
TARGET_QQ = "qq"
TARGET_WECHAT = "wechat"
TARGET_WECHAT_VOICE = "wechat_voice"

_POLL_SECONDS = 0.15
# The conversation-search dialog needs a moment before its input takes focus;
# typing at 0.35s after the chord left the query on the floor (measured once).
_SESSION_SEARCH_SETTLE_SECONDS = 0.75
_DEFAULT_LAUNCH_TIMEOUT = 12.0
_DEFAULT_READY_DELAY = 0.9
_DEFAULT_CONTROL_TIMEOUT = 2.5


@dataclass(frozen=True)
class AppVoiceTarget:
    """One application we can hand the microphone to."""

    target_id: str
    display_name: str
    process_names: tuple[str, ...]
    trigger: str
    launch: tuple[str, ...] = ()
    window_class_hints: tuple[str, ...] = ()
    window_title_hints: tuple[str, ...] = ()
    control_names: tuple[str, ...] = ()
    hotkey: str = ""
    # Conversation switching. Clients expose different things: most keep a
    # searchable chat list behind a chord, Codex exposes "previous/next chat"
    # instead, and several expose nothing at all.  An empty value means "not
    # verified yet" - the callers refuse instead of guessing, because a wrong
    # chord is typed straight into whatever editor is focused.
    session_search: str = ""
    session_prev: str = ""
    session_next: str = ""
    launch_timeout: float = _DEFAULT_LAUNCH_TIMEOUT
    ready_delay: float = _DEFAULT_READY_DELAY
    control_timeout: float = _DEFAULT_CONTROL_TIMEOUT
    # For TRIGGER_FOCUS: how far above the window's bottom edge the composer sits.
    composer_band: int = 140
    note: str = ""


TARGETS: tuple[AppVoiceTarget, ...] = (
    AppVoiceTarget(
        target_id=TARGET_DOUBAO,
        display_name="豆包",
        process_names=("Doubao.exe",),
        trigger=TRIGGER_NATIVE,
        window_class_hints=("Chrome_WidgetWin_1",),
        window_title_hints=("豆包",),
        # Source: 豆包工作客户端 → 设置 → 快捷键设置 (read off the live app):
        # 搜索对话 Ctrl+G / 上一个对话 Ctrl+Shift+' / 下一个对话 Ctrl+Shift+;
        session_search="lctrl+g",
        session_prev="lctrl+lshift+'",
        session_next="lctrl+lshift+;",
        note="由无线麦现有的豆包原生通道驱动，本模块只负责切前台。",
    ),
    AppVoiceTarget(
        target_id=TARGET_DOUBAO_VOICE,
        display_name="豆包（自动切前台）",
        process_names=("Doubao.exe",),
        trigger=TRIGGER_FOCUS,
        window_class_hints=("Chrome_WidgetWin_1",),
        window_title_hints=("豆包",),
        composer_band=95,
        # Same app, same chords as TARGET_DOUBAO above.
        session_search="lctrl+g",
        session_prev="lctrl+lshift+'",
        session_next="lctrl+lshift+;",
        note="只把豆包切到前台并把光标点进输入框，随后的说话交给已配置的语音程序。",
    ),
    AppVoiceTarget(
        target_id=TARGET_CODEX,
        display_name="Codex（自动切前台）",
        process_names=("Codex.exe", "codex.exe", "Codex++.exe"),
        trigger=TRIGGER_FOCUS,
        window_class_hints=("Chrome_WidgetWin_1",),
        window_title_hints=("Codex",),
        # Source: OpenAI's Commands reference for the desktop app (Windows),
        # "previous / next chat".  Chat search has no documented chord, so the
        # search field stays empty and the callers say so instead of guessing.
        session_prev="lctrl+lshift+[",
        session_next="lctrl+lshift+]",
        note="同上；Codex 自己通常没有语音按钮，靠输入法把识别结果打进它的输入框。",
    ),
    AppVoiceTarget(
        target_id=TARGET_HERMES,
        display_name="Hermes",
        process_names=("Hermes.exe",),
        trigger=TRIGGER_CLICK,
        window_class_hints=("Chrome_WidgetWin_1",),
        window_title_hints=("Hermes",),
        control_names=("语音听写", "停止语音听写", "语音转文字", "Start dictation", "Stop dictation"),
        note="composer.dictate 的按钮型入口，点一次开始，点一次停止。",
    ),
    AppVoiceTarget(
        target_id=TARGET_DSH,
        display_name="DeepSeek Harness",
        process_names=("DSH NEXT.exe",),
        trigger=TRIGGER_CLICK,
        window_class_hints=("Chrome_WidgetWin_1",),
        window_title_hints=("DeepSeek Harness",),
        control_names=("开始语音输入", "停止语音输入", "语音输入"),
        note="输入框旁的切换按钮，无快捷键。",
    ),
    AppVoiceTarget(
        target_id=TARGET_QQ,
        display_name="QQ",
        process_names=("QQ.exe",),
        # Source: QQ 设置 → 快捷键, "语音输入文字：在 QQ 内按住 Win+Alt".
        # The toolbar buttons next to the emoji row are the same entry, but they
        # carry no hint in the chat window and a chord is far more reliable than
        # a coordinate click, so the registry uses the chord.  QQ 语音消息 has no
        # documented shortcut, so it is deliberately not offered here.
        trigger=TRIGGER_HOTKEY,
        window_class_hints=("Chrome_WidgetWin_1",),
        # No title hint on purpose: the chat window's title is the conversation
        # name ("stock大鳄"), so requiring "QQ" in the title would always fall
        # back to the 360 px panel, which has no composer and swallows the chord.
        # Area decides instead, and the chat window is the larger of the two.
        hotkey="lwin+lalt",
        # QQ only reacts to the chord while the chat input has the caret; the
        # input row sits 140 px above the window's bottom edge on this build.
        composer_band=140,
        note="按住 Win+Alt 语音输入文字（QQ 自己的快捷键，需 QQ 在前台）。",
    ),
    AppVoiceTarget(
        target_id=TARGET_WECHAT,
        display_name="微信（语音转文字）",
        process_names=("Weixin.exe", "WeChat.exe"),
        trigger=TRIGGER_HOTKEY,
        window_class_hints=("Qt51514QWindowIcon",),
        window_title_hints=("微信", "WeChat"),
        hotkey="lctrl+lwin",
        note="微信自带的按住说话快捷键，优先走快捷键而不是找按钮。",
    ),
    AppVoiceTarget(
        target_id=TARGET_WECHAT_VOICE,
        display_name="微信（语音消息）",
        process_names=("Weixin.exe", "WeChat.exe"),
        trigger=TRIGGER_HOTKEY,
        window_class_hints=("Qt51514QWindowIcon",),
        window_title_hints=("微信", "WeChat"),
        hotkey="ralt",
        note="右 Alt 按住发语音消息，不转文字。",
    ),
)

_TARGETS_BY_ID = {target.target_id: target for target in TARGETS}
_TARGETS_BY_PROCESS: dict[str, AppVoiceTarget] = {}
for _target in TARGETS:
    # Several targets can share one executable (WeChat text vs voice message);
    # the first registered one stays the canonical owner of the process name.
    for _name in _target.process_names:
        _TARGETS_BY_PROCESS.setdefault(_name.lower(), _target)


class AppVoiceTargetError(RuntimeError):
    """Base class for routing failures that the caller should log, not crash on."""


class TargetUnknownError(AppVoiceTargetError):
    pass


class TargetNotRunningError(AppVoiceTargetError):
    pass


class TargetLaunchFailedError(AppVoiceTargetError):
    pass


class TargetWindowNotFoundError(AppVoiceTargetError):
    pass


class TargetControlNotFoundError(AppVoiceTargetError):
    pass


class UiAutomationUnavailableError(AppVoiceTargetError):
    pass


# --------------------------------------------------------------------------
# Pure helpers (cross-platform, unit tested)
# --------------------------------------------------------------------------


def target_ids() -> tuple[str, ...]:
    return tuple(target.target_id for target in TARGETS)


def normalize_target_id(value: object) -> Optional[str]:
    """Return a known target id, or ``None`` for empty/unknown input."""

    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in _TARGETS_BY_ID:
        return text
    for target in TARGETS:
        if text == target.display_name.lower():
            return target.target_id
    return None


def target_for(target_id: object) -> AppVoiceTarget:
    normalized = normalize_target_id(target_id)
    if normalized is None:
        raise TargetUnknownError(f"unknown app voice target: {target_id!r}")
    return _TARGETS_BY_ID[normalized]


def target_for_process(process_name: str) -> Optional[AppVoiceTarget]:
    return _TARGETS_BY_PROCESS.get(str(process_name).lower())


def apply_overrides(
    target: AppVoiceTarget, overrides: Optional[dict]
) -> AppVoiceTarget:
    """Apply a user configuration overlay without letting it invent targets."""

    if not overrides:
        return target
    fields: dict[str, object] = {}
    trigger = overrides.get("trigger")
    if trigger in VALID_TRIGGERS:
        fields["trigger"] = trigger
    hotkey = overrides.get("hotkey")
    if isinstance(hotkey, str) and hotkey.strip():
        fields["hotkey"] = hotkey.strip()
    controls = overrides.get("control_names")
    if isinstance(controls, (list, tuple)) and controls:
        fields["control_names"] = tuple(str(item).strip() for item in controls if str(item).strip())
    launch = overrides.get("launch")
    if isinstance(launch, (list, tuple)) and launch:
        fields["launch"] = tuple(str(item) for item in launch)
    timeout = overrides.get("launch_timeout")
    if isinstance(timeout, (int, float)) and timeout > 0:
        fields["launch_timeout"] = float(timeout)
    return replace(target, **fields) if fields else target


def release_action(target: AppVoiceTarget) -> str:
    """What a button-up must undo for this target."""

    if target.trigger == TRIGGER_HOTKEY:
        return "hotkey_up"
    if target.trigger == TRIGGER_HOLD:
        return "mouse_up"
    return "none"


# --------------------------------------------------------------------------
# Windows surface
# --------------------------------------------------------------------------


def _require_windows() -> None:
    if os.name != "nt":
        raise AppVoiceTargetError("app voice targets require Windows")


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_ulong),
        ("cntUsage", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_ulong),
        ("cntThreads", ctypes.c_ulong),
        ("th32ParentProcessID", ctypes.c_ulong),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_ulong),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


_TH32CS_SNAPPROCESS = 0x00000002
_SW_RESTORE = 9


def _iter_processes() -> Iterable[tuple[int, str]]:
    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot == ctypes.c_void_p(-1).value or snapshot == -1:
        return
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return
        while True:
            yield int(entry.th32ProcessID), str(entry.szExeFile)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)


def running_process_ids(target: AppVoiceTarget) -> tuple[int, ...]:
    if os.name != "nt":
        return ()
    wanted = {name.lower() for name in target.process_names}
    return tuple(pid for pid, name in _iter_processes() if name.lower() in wanted)


_WNDENUMPROC = ctypes.WINFUNCTYPE(
    ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p
)


def _window_text(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def _window_class(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


def _window_pid(hwnd: int) -> int:
    pid = ctypes.c_ulong()
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _window_area(hwnd: int) -> int:
    rect = ctypes.wintypes.RECT() if hasattr(ctypes, "wintypes") else None
    if rect is None:  # pragma: no cover - wintypes always present on Windows
        from ctypes import wintypes

        rect = wintypes.RECT()
    if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return 0
    return max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Return ``(left, top, right, bottom)`` of a window in screen coordinates."""

    from ctypes import wintypes

    rect = wintypes.RECT()
    if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise TargetWindowNotFoundError("window rectangle is unavailable")
    return rect.left, rect.top, rect.right, rect.bottom


def find_window(
    target: AppVoiceTarget,
    process_ids: Sequence[int],
    *,
    visible_only: bool = False,
) -> Optional[int]:
    """Return the best top-level window owned by ``process_ids``.

    Tray-resident clients (Hermes among them) keep their only real window
    hidden with ``SW_HIDE``; treating that as "not running" would make every
    press launch a second instance. Hidden candidates are therefore eligible
    unless ``visible_only`` is requested, and focusing restores them.
    """

    if os.name != "nt":
        return None
    wanted_pids = set(process_ids)
    if not wanted_pids:
        return None
    best: Optional[tuple[float, int]] = None
    user32 = ctypes.windll.user32
    class_hints = {hint.lower() for hint in target.window_class_hints}
    title_hints = tuple(hint.lower() for hint in target.window_title_hints)

    def _callback(hwnd, _param):  # type: ignore[no-untyped-def]
        nonlocal best
        if _window_pid(hwnd) not in wanted_pids:
            return True
        window_class = _window_class(hwnd).lower()
        if class_hints and window_class not in class_hints:
            return True
        visible = bool(user32.IsWindowVisible(hwnd))
        if visible_only and not visible:
            return True
        title = _window_text(hwnd).lower()
        if title_hints and title and not any(hint in title for hint in title_hints):
            return True
        area = _window_area(hwnd)
        if area <= 0 and not class_hints:
            return True
        score = float(area) + (1e12 if visible else 0.0)
        if title_hints and title:
            score += 1e6
        if best is None or score > best[0]:
            best = (score, int(hwnd))
        return True

    user32.EnumWindows(_WNDENUMPROC(_callback), None)
    return best[1] if best is not None else None


def focus_window(hwnd: int) -> bool:
    """Bring ``hwnd`` to the foreground, restoring it first if hidden/minimized.

    ``SetForegroundWindow`` returns non-zero even when Windows only flashes the
    taskbar button, so every attempt is verified against ``GetForegroundWindow``
    instead of trusting the return value.
    """

    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    _VK_MENU = 0x12
    _KEYEVENTF_KEYUP = 0x0002

    def _attempt() -> bool:
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.05)
        return user32.GetForegroundWindow() == hwnd

    user32.ShowWindow(hwnd, _SW_RESTORE)
    if _attempt():
        return True
    # Windows only honours SetForegroundWindow for the process that owns the
    # current foreground window. A synthetic Alt key-up satisfies that check.
    user32.keybd_event(_VK_MENU, 0, 0, 0)
    user32.keybd_event(_VK_MENU, 0, _KEYEVENTF_KEYUP, 0)
    if _attempt():
        return True
    try:
        user32.SwitchToThisWindow(hwnd, True)
        time.sleep(0.08)
        if user32.GetForegroundWindow() == hwnd:
            return True
    except Exception:
        pass
    foreground = user32.GetForegroundWindow()
    if foreground:
        foreground_thread = user32.GetWindowThreadProcessId(foreground, None)
        current_thread = kernel32.GetCurrentThreadId()
        attached = bool(
            user32.AttachThreadInput(foreground_thread, current_thread, True)
        )
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetFocus(hwnd)
            time.sleep(0.05)
        finally:
            if attached:
                user32.AttachThreadInput(foreground_thread, current_thread, False)
    return user32.GetForegroundWindow() == hwnd


def _start_menu_shortcut(display_name: str) -> Optional[Path]:
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
        Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
    ]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for shortcut in root.rglob("*.lnk"):
                if shortcut.stem.strip().lower() == display_name.strip().lower():
                    return shortcut
        except OSError:
            continue
    return None


def _launch(target: AppVoiceTarget) -> None:
    command = list(target.launch)
    if command:
        executable = command[0]
        if executable.lower().startswith("shell:"):
            os.startfile(executable)  # type: ignore[attr-defined]
            return
        subprocess.Popen(command, cwd=str(Path(executable).parent))
        return
    shortcut = _start_menu_shortcut(target.display_name)
    if shortcut is None:
        raise TargetLaunchFailedError(
            f"{target.display_name} is not running and no launch target is configured"
        )
    os.startfile(str(shortcut))  # type: ignore[attr-defined]


def wait_for_window(
    target: AppVoiceTarget,
    *,
    timeout: Optional[float] = None,
    clock=time.monotonic,
    sleep=time.sleep,
) -> int:
    deadline = clock() + (timeout if timeout is not None else target.launch_timeout)
    while True:
        pids = running_process_ids(target)
        hwnd = find_window(target, pids) if pids else None
        if hwnd:
            return hwnd
        if clock() >= deadline:
            if pids:
                raise TargetWindowNotFoundError(
                    f"{target.display_name} is running but exposes no window"
                )
            raise TargetNotRunningError(f"{target.display_name} is not running")
        sleep(_POLL_SECONDS)


def ensure_window(target: AppVoiceTarget) -> tuple[int, bool]:
    """Return ``(hwnd, launched)``, launching the app when necessary."""

    _require_windows()
    pids = running_process_ids(target)
    if pids:
        hwnd = find_window(target, pids)
        if hwnd:
            return hwnd, False
        # Process is alive but exposes no window at all (Electron tray mode
        # before its first window is created). Re-running the launcher is a
        # no-op for single-instance apps and brings the window up for the rest.
        try:
            _launch(target)
        except AppVoiceTargetError:
            pass
    else:
        _launch(target)
    hwnd = wait_for_window(target)
    time.sleep(target.ready_delay)
    return hwnd, True


_UIA_NAME_PROPERTY_ID = 30005
_UIA_TREE_SCOPE_DESCENDANTS = 4
_dpi_ready = False


def _ensure_dpi_aware() -> None:
    """Match UI Automation rectangles to physical cursor coordinates."""

    global _dpi_ready
    if _dpi_ready or os.name != "nt":
        return
    _dpi_ready = True
    try:  # PER_MONITOR_AWARE_V2; ignored when the host already chose a mode.
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def _uia():
    """Return a fresh IUIAutomation COM client.

    A cached client kept a COM pointer alive across window restores, and
    comtypes then raised ``NULL COM pointer access`` on the next call. UI
    Automation clients are cheap to create (~50 ms) relative to a button
    press, so each lookup gets its own and releases it with the call.
    """

    _ensure_dpi_aware()
    try:
        import comtypes.client
        from comtypes.gen import UIAutomationClient as UIA
    except Exception as error:  # pragma: no cover - real Windows only
        raise UiAutomationUnavailableError(
            f"UI Automation is unavailable: {error}"
        ) from error
    return comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)


@dataclass(frozen=True)
class ControlHit:
    """A located control, in physical screen coordinates."""

    name: str
    left: int
    top: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2


def find_control(
    hwnd: int, names: Sequence[str], timeout: float = _DEFAULT_CONTROL_TIMEOUT
) -> ControlHit:
    """Find a descendant control by accessible name.

    One ``FindFirst`` per name per attempt: a single COM round trip, so an
    Electron tree with hundreds of nodes still resolves in ~0.1 s. The
    previous depth-limited enumeration walked the whole tree and could stall
    for minutes on a large chat window.
    """

    wanted = tuple(name for name in names if name)
    if not wanted:
        raise TargetControlNotFoundError("no control name configured")
    client = _uia()
    deadline = time.monotonic() + max(0.1, timeout)
    while True:
        element = client.ElementFromHandle(hwnd)
        if element is not None:
            for name in wanted:
                condition = client.CreatePropertyCondition(_UIA_NAME_PROPERTY_ID, name)
                found = element.FindFirst(_UIA_TREE_SCOPE_DESCENDANTS, condition)
                if found is not None:
                    rect = found.CurrentBoundingRectangle
                    width = int(rect.right - rect.left)
                    height = int(rect.bottom - rect.top)
                    if width > 0 and height > 0:
                        return ControlHit(name, int(rect.left), int(rect.top), width, height)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    detail = ", ".join(wanted)
    raise TargetControlNotFoundError(f"none of the expected controls appeared: {detail}")


_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSE_INPUT = 0
_KEY_INPUT = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_KEYEVENTF_EXTENDEDKEY = 0x0001

# Extended keys must be injected and released *with* KEYEVENTF_EXTENDEDKEY.
# Without it a press key-up does not clear the key: sending right Alt down and
# then up without the flag leaves RAlt logically held, and every window that
# honours menu accelerators (Notepad, Electron editors) stops accepting normal
# typing while custom editors (WeChat) still look fine.
_EXTENDED_VKS = frozenset(
    {
        0xA3,  # RCtrl
        0xA5,  # RAlt
        0x5B,  # LWin
        0x5C,  # RWin
        0x2D,  # Insert
        0x2E,  # Delete
        0x24,  # Home
        0x23,  # End
        0x21,  # PageUp
        0x22,  # PageDown
        0x26,  # Up
        0x28,  # Down
        0x25,  # Left
        0x27,  # Right
        0x90,  # NumLock
        0x6F,  # Divide
    }
)

# Every modifier, in both the side-specific and the generic form, so a stuck
# key can be cleared without knowing which one was leaked.
_MODIFIER_VKS = (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C, 0x10, 0x11, 0x12)

# Ceiling for a single hold. The real remote releases within seconds; if the
# release edge is ever lost, the router releases on its own instead of leaving
# Alt or Win pressed for the rest of the session.
_APP_VOICE_MAX_HOLD_SECONDS = 60.0

_VK_BY_TOKEN = {
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "ctrl": 0x11,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "alt": 0x12,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "shift": 0x10,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "win": 0x5B,
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "tab": 0x09,
    "backspace": 0x08,
    "delete": 0x2E,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    # OEM keys the supported clients actually use.  ``ord("[")`` is out of the
    # 0x30-0x5A range the generic branch accepts, so they need explicit entries;
    # the numeric VK is layout independent for the US layout these apps assume.
    "[": 0xDB,
    "]": 0xDD,
    "oem_4": 0xDB,
    "oem_6": 0xDD,
    # ``'`` and ``;`` are the apostrophe / semicolon keys Doubao uses for
    # previous / next conversation.  Their VKs are below 0x30, so again the
    # generic branch would reject them.
    "'": 0xDE,
    ";": 0xBA,
    "oem_7": 0xDE,
    "oem_1": 0xBA,
}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("union", _INPUTUNION)]


def _send_input(event: "_INPUT") -> None:
    ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))


def _send_mouse(flags: int) -> None:
    """Inject one mouse event at the current cursor position.

    The project's ``win32_input`` mouse helpers intentionally refuse to act
    while the physical button is down (they exist to keep voice hold gestures
    from getting stuck). A dictation button click has no such hazard, and
    inheriting that guard made the click fail whenever the user happened to be
    dragging something, so this module injects its own minimal event.
    """

    _send_input(
        _INPUT(type=_MOUSE_INPUT, union=_INPUTUNION(mi=_MOUSEINPUT(0, 0, 0, flags, 0, 0)))
    )


def virtual_key_for(token: str) -> int:
    """Resolve a hotkey token such as ``lctrl`` or ``f8`` to a virtual key."""

    text = str(token).strip().lower()
    if text in _VK_BY_TOKEN:
        return _VK_BY_TOKEN[text]
    if len(text) == 1:
        code = ord(text.upper())
        if 0x30 <= code <= 0x5A:
            return code
    if text.startswith("f") and text[1:].isdigit():
        number = int(text[1:])
        if 1 <= number <= 24:
            return 0x70 + number - 1
    raise AppVoiceTargetError(f"unsupported hotkey token: {token!r}")


def _send_key(vk: int, *, up: bool) -> None:
    flags = _KEYEVENTF_KEYUP if up else 0
    if vk in _EXTENDED_VKS:
        flags |= _KEYEVENTF_EXTENDEDKEY
    _send_input(
        _INPUT(
            type=_KEY_INPUT,
            union=_INPUTUNION(ki=_KEYBDINPUT(vk, 0, flags, 0, 0)),
        )
    )


def release_all_modifiers() -> None:
    """Emit key-up for every modifier, whether or not we think any is down.

    Cheap insurance: a dropped release edge, a killed process or an extended-key
    mismatch all leave a modifier logically held, and a held Alt/Win turns every
    later keystroke into a menu accelerator. Sending an extra key-up for a key
    that is already up is a no-op.
    """

    if os.name != "nt":
        return
    for vk in _MODIFIER_VKS:
        _send_key(vk, up=True)


def send_hotkey_down(tokens: Sequence[str]) -> None:
    for token in tokens:
        _send_key(virtual_key_for(token), up=False)


def send_hotkey_up(tokens: Sequence[str]) -> None:
    for token in reversed(tuple(tokens)):
        _send_key(virtual_key_for(token), up=True)


def send_hotkey_tap(tokens: Sequence[str]) -> None:
    send_hotkey_down(tokens)
    time.sleep(0.04)
    send_hotkey_up(tokens)


def type_text(text: str) -> None:
    """Type text through unicode key events, leaving the clipboard alone."""

    for char in text:
        code = ord(char)
        _send_input(
            _INPUT(type=_KEY_INPUT, union=_INPUTUNION(ki=_KEYBDINPUT(0, code, _KEYEVENTF_UNICODE, 0, 0)))
        )
        _send_input(
            _INPUT(
                type=_KEY_INPUT,
                union=_INPUTUNION(ki=_KEYBDINPUT(0, code, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, 0, 0)),
            )
        )
        time.sleep(0.01)


def _move_cursor(x: int, y: int) -> None:
    _ensure_dpi_aware()
    ctypes.windll.user32.SetCursorPos(int(x), int(y))


def is_foreground(hwnd: int) -> bool:
    return os.name == "nt" and ctypes.windll.user32.GetForegroundWindow() == hwnd


def _require_foreground(hwnd: int) -> None:
    """Never inject a click while another app owns the screen.

    Clicking by coordinate is only safe when the target window is actually in
    front; otherwise the same coordinates land on whatever happens to be on
    top (the Doubao window, in the first live run). Failing loudly is the whole
    point of this guard.
    """

    if not is_foreground(hwnd):
        raise TargetWindowNotFoundError(
            "target window is not in the foreground; refusing to click"
        )


def click_control(hit: ControlHit, hwnd: int) -> None:
    _require_foreground(hwnd)
    _move_cursor(*hit.center)
    _send_mouse(_MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.05)
    _send_mouse(_MOUSEEVENTF_LEFTUP)


def press_control(hit: ControlHit, hwnd: int) -> None:
    _require_foreground(hwnd)
    _move_cursor(*hit.center)
    _send_mouse(_MOUSEEVENTF_LEFTDOWN)


def release_control(hwnd: Optional[int] = None) -> None:
    if hwnd is not None and not is_foreground(hwnd):
        # The pointer may have moved to another app; still release so the
        # physical button cannot stay logically down, but never press again.
        pass
    _send_mouse(_MOUSEEVENTF_LEFTUP)


def parse_hotkey(raw: str) -> tuple[str, ...]:
    """Split ``"lctrl+lshift+["`` into ordered key tokens."""

    return tuple(part.strip() for part in str(raw).split("+") if part.strip())


def hotkey_tokens(target: AppVoiceTarget) -> tuple[str, ...]:
    raw = target.hotkey.strip()
    if not raw:
        raise AppVoiceTargetError(f"{target.display_name} has no hotkey configured")
    return parse_hotkey(raw)


def session_chord(target: AppVoiceTarget, direction: str) -> tuple[str, ...]:
    """Resolve one conversation-switching chord, or refuse to invent one.

    An unknown chord must never fall back to a plausible default: the tokens
    are injected into whatever window is focused, so a guess turns into text
    inside the user's editor.
    """

    if direction == "prev":
        raw = target.session_prev
    elif direction == "next":
        raw = target.session_next
    elif direction == "search":
        raw = target.session_search
    else:
        raise AppVoiceTargetError(f"unknown session direction: {direction!r}")
    tokens = parse_hotkey(raw) if raw.strip() else ()
    if not tokens:
        raise AppVoiceTargetError(
            f"{target.display_name} has no verified conversation {direction} shortcut yet"
        )
    return tokens


_EDIT_CONTROL_TYPE = 50004
_DOCUMENT_CONTROL_TYPE = 50030





# --------------------------------------------------------------------------
# Session facade used by the app and by the probe script
# --------------------------------------------------------------------------


class AppVoiceSession:
    """Press/release a chosen target while remembering what must be undone."""

    def __init__(self, overrides: Optional[dict] = None) -> None:
        self._overrides = overrides or {}
        self._active: Optional[AppVoiceTarget] = None
        self._active_hwnd: Optional[int] = None
        self.last_error: Optional[BaseException] = None
        self.last_launched = False
        self.last_composer = ""

    @property
    def active_target(self) -> Optional[AppVoiceTarget]:
        return self._active

    def target(self, target_id: object) -> AppVoiceTarget:
        base = target_for(target_id)
        return apply_overrides(base, self._overrides.get(base.target_id))

    def status(self, target_id: object) -> dict[str, object]:
        target = self.target(target_id)
        if os.name != "nt":
            return {"target": target.target_id, "running": False, "window": None}
        pids = running_process_ids(target)
        hwnd = find_window(target, pids) if pids else None
        return {
            "target": target.target_id,
            "running": bool(pids),
            "pids": pids,
            "window": hwnd,
            "trigger": target.trigger,
        }

    def _focus_or_raise(self, target: AppVoiceTarget, hwnd: int) -> None:
        for attempt in range(3):
            if focus_window(hwnd):
                time.sleep(0.12)
                if is_foreground(hwnd):
                    return
            time.sleep(0.18 * (attempt + 1))
        raise TargetWindowNotFoundError(
            f"{target.display_name} could not be brought to the foreground"
        )

    def activate(self, target_id: object) -> bool:
        """Bring the target forward and put the caret in its composer.

        This is the TRIGGER_FOCUS half only: it never speaks. The caller runs
        the existing microphone pipeline afterwards, so the configured voice
        program types into the window that is focused at that moment.
        """

        self.last_error = None
        self.last_launched = False
        self.last_composer = ""
        try:
            target = self.target(target_id)
            if target.trigger != TRIGGER_FOCUS:
                raise AppVoiceTargetError(
                    f"{target.display_name} does not use the focus trigger"
                )
            hwnd, launched = ensure_window(target)
            self.last_launched = launched
            self._focus_or_raise(target, hwnd)
            # Enumerating every element of a Chromium window (FindAll over
            # descendants) can take minutes and never returns on a large chat
            # tree, so the composer is addressed by geometry: the input row of
            # every supported client sits a fixed distance above the window's
            # bottom edge.
            self.last_composer = self._click_composer(target, hwnd)
            return True
        except BaseException as error:  # noqa: BLE001 - reported through last_error
            self.last_error = error
            return False

    def _click_composer(self, target: AppVoiceTarget, hwnd: int) -> str:
        """Put the caret in the composer. Returns what was done, for reporting."""

        if target.composer_band <= 0:
            return "window-focus"
        window = window_rect(hwnd)
        _move_cursor(
            window[0] + (window[2] - window[0]) // 2,
            window[3] - target.composer_band,
        )
        time.sleep(0.05)
        _send_mouse(_MOUSEEVENTF_LEFTDOWN)
        time.sleep(0.04)
        _send_mouse(_MOUSEEVENTF_LEFTUP)
        time.sleep(0.12)
        return "band"

    def press(self, target_id: object) -> bool:
        """Hold/start the target's own voice entry. Returns True on success."""

        self.last_error = None
        self.last_launched = False
        try:
            target = self.target(target_id)
            if target.trigger == TRIGGER_NATIVE:
                raise AppVoiceTargetError(
                    f"{target.display_name} is driven by the built-in provider, not this module"
                )
            if target.trigger == TRIGGER_FOCUS:
                raise AppVoiceTargetError(
                    f"{target.display_name} only supports activation; use AppVoiceSession.activate"
                )
            hwnd, launched = ensure_window(target)
            self.last_launched = launched
            self._focus_or_raise(target, hwnd)
            if target.trigger == TRIGGER_HOTKEY:
                # Some clients only honour their own in-app chord while the
                # composer holds the caret (QQ: Win+Alt does nothing from the
                # 360 px panel, works with the chat input focused).  A target
                # declares composer_band when that is the case; WeChat leaves it
                # at 0 because its chord is processed window-wide.
                if target.composer_band > 0:
                    self._click_composer(target, hwnd)
                # Clear anything a previous run leaked before pressing again.
                release_all_modifiers()
                send_hotkey_down(hotkey_tokens(target))
            else:
                control = find_control(hwnd, target.control_names, target.control_timeout)
                if target.trigger == TRIGGER_HOLD:
                    press_control(control, hwnd)
                else:
                    click_control(control, hwnd)
            self._active = target
            self._active_hwnd = hwnd
            return True
        except BaseException as error:  # noqa: BLE001 - reported through last_error
            self.last_error = error
            self._active = None
            self._active_hwnd = None
            return False

    def open_session_search(
        self, target: AppVoiceTarget, query: str = "", *, submit: bool = False
    ) -> bool:
        """Focus ``target`` and open its conversation search box.

        This is the "jump to a named conversation without touching the mouse"
        half of the feature: clients that keep a searchable chat list behind a
        chord get that chord, instead of walking a sidebar tree that differs per
        app and per theme.  A client without a verified search chord refuses
        here rather than typing the query into its editor.
        """

        self.last_error = None
        self.last_launched = False
        try:
            tokens = session_chord(target, "search")
            hwnd, launched = ensure_window(target)
            self.last_launched = launched
            self._focus_or_raise(target, hwnd)
            send_hotkey_tap(tokens)
            time.sleep(_SESSION_SEARCH_SETTLE_SECONDS)
            if query:
                type_text(query)
                time.sleep(0.15)
            if submit:
                send_hotkey_tap(("enter",))
            return True
        except BaseException as error:  # noqa: BLE001
            self.last_error = error
            return False

    def step_session(self, target_id: object, direction: str) -> bool:
        """Flip to the previous or next conversation with the client's own chord.

        Codex ships "previous / next chat" (``Ctrl+Shift+[`` / ``]``); clients
        that never published such a chord stay empty in the registry, and this
        method reports that instead of sending a guessed combination.
        """

        self.last_error = None
        self.last_launched = False
        try:
            target = self.target(target_id)
            tokens = session_chord(target, direction)
            hwnd, launched = ensure_window(target)
            self.last_launched = launched
            self._focus_or_raise(target, hwnd)
            send_hotkey_tap(tokens)
            return True
        except BaseException as error:  # noqa: BLE001
            self.last_error = error
            return False

    def release(self) -> bool:
        """Undo a press. Safe to call when nothing is active."""

        target = self._active
        hwnd = self._active_hwnd
        self._active = None
        self._active_hwnd = None
        self.last_error = None
        try:
            if target is not None:
                action = release_action(target)
                if action == "hotkey_up":
                    send_hotkey_up(hotkey_tokens(target))
                elif action == "mouse_up":
                    release_control(hwnd)
        except BaseException as error:  # noqa: BLE001
            self.last_error = error
        finally:
            # Never leave a modifier behind, even when the target is unknown
            # (e.g. the session lives in another process than the press did).
            release_all_modifiers()
        return self.last_error is None


class AppVoiceRouter:
    """Non-blocking front end for the remote's press/release edges.

    Locating a window and a UI Automation control costs hundreds of
    milliseconds, which must not happen on the Raw Input callback: a blocked
    callback drops the release edge and leaves a hotkey held down. The router
    therefore runs each press on a short-lived worker and, when the button is
    released before that worker finishes, immediately releases afterwards.
    """

    def __init__(
        self,
        overrides: Optional[dict] = None,
        *,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.session = AppVoiceSession(overrides)
        self._logger = logger or logging.getLogger(__name__)
        self._lock = threading.Lock()
        self._press_thread: Optional[threading.Thread] = None
        self._release_requested = False
        self._target_id: Optional[str] = None
        self._watchdog: Optional[threading.Timer] = None

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._press_thread is not None

    def request_press(self, target_id: object) -> bool:
        """Start a press in the background; returns whether it was accepted."""

        try:
            resolved = self.session.target(target_id).target_id
        except AppVoiceTargetError as error:
            self._logger.warning("app voice target rejected: %s", error)
            return False
        with self._lock:
            if self._press_thread is not None:
                self._logger.info(
                    "app voice press ignored: %s is still starting", self._target_id
                )
                return False
            self._release_requested = False
            self._target_id = resolved
            thread = threading.Thread(
                target=self._run_press,
                args=(resolved,),
                name=f"app-voice-press-{resolved}",
                daemon=True,
            )
            self._press_thread = thread
        thread.start()
        # A dropped release edge must not leave Alt/Win held for the rest of the
        # day: after a generous ceiling the router releases on its own.
        self._arm_watchdog(resolved)
        return True

    def _arm_watchdog(self, target_id: str) -> None:
        self._cancel_watchdog()
        timer = threading.Timer(_APP_VOICE_MAX_HOLD_SECONDS, self._force_release, (target_id,))
        timer.daemon = True
        self._watchdog = timer
        timer.start()

    def _cancel_watchdog(self) -> None:
        timer, self._watchdog = self._watchdog, None
        if timer is not None:
            timer.cancel()

    def _force_release(self, target_id: str) -> None:
        self._logger.warning(
            "app voice held longer than %.0fs, forcing release: target=%s",
            _APP_VOICE_MAX_HOLD_SECONDS,
            target_id,
        )
        self.session.release()
        release_all_modifiers()

    def request_release(self) -> None:
        """Stop the active target; never waits for a press that is still starting.

        The release edge arrives on the input callback, so it must return
        immediately. The lock makes the hand-off race-free: either the worker
        has already finished (and the release runs here), or the worker is
        still running and honours the flag right after its press completes.
        """

        with self._lock:
            if self._press_thread is not None:
                self._release_requested = True
                return
        self._cancel_watchdog()
        self.session.release()

    def _run_press(self, target_id: str) -> None:
        started = False
        try:
            started = self.session.press(target_id)
            if started:
                self._logger.info("app voice press engaged: target=%s", target_id)
            else:
                self._logger.warning(
                    "app voice press failed: target=%s error=%s",
                    target_id,
                    self.session.last_error,
                )
        finally:
            with self._lock:
                release_now = self._release_requested
                self._press_thread = None
                self._release_requested = False
            if release_now:
                self._cancel_watchdog()
                self.session.release()
                self._logger.info("app voice released on deferred edge: target=%s", target_id)
            elif not started:
                # Nothing is held, so the watchdog is pointless; sweep in case
                # the failed press already put a modifier down.
                self._cancel_watchdog()
                release_all_modifiers()
