"""Windows execution helpers for semantic RC003 actions.

The reference project separates an action such as ``openCodex`` from a
recorded shortcut.  This module provides the corresponding Windows boundary:
application actions resolve a real installed executable and launch it, while
keyboard/system actions stay in :mod:`win32_input`.  The resolver is kept
dependency-injectable so the action contract can be tested without starting a
real application.
"""

from __future__ import annotations

import json
import ctypes
from ctypes import wintypes
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional, Sequence, Tuple

from . import key_mapping, product_identity, shell_targets


Command = Tuple[str, ...]
Launcher = Callable[[Sequence[str]], object]
UriLauncher = Callable[[str], object]

_MISSING_COMMAND_CACHE_SECONDS = 30.0
_application_command_cache: Dict[
    key_mapping.ActionKind, Tuple[float, Optional[Command]]
] = {}
_application_command_cache_lock = threading.Lock()
_program_launch_lock = threading.Lock()


def request_program_launch(
    action: key_mapping.ButtonAction,
    *,
    logger: Optional[logging.Logger] = None,
) -> bool:
    """Accept one launch, without blocking input on UAC or a Shell error dialog.

    There is no pending queue or retry. While Windows is processing the request,
    further requests are ignored rather than accumulating delayed launches.
    """
    if action.kind != key_mapping.ActionKind.OPEN_PROGRAM:
        return False
    path = key_mapping.normalize_program_path(action.program_path)
    if not _program_launch_lock.acquire(blocking=False):
        return False
    log = logger or logging.getLogger(__name__)

    def run() -> None:
        try:
            _shell_open_program(path)
            log.info("user program launch accepted by Windows")
        except Exception as exc:
            log.warning("user program launch failed: error_type=%s winerror=%s",
                        type(exc).__name__, getattr(exc, "winerror", None))
            # Cancelling Windows authorization needs no second dialog. Keep
            # the launch guard until any failure message has been dismissed.
            if getattr(exc, "winerror", None) != 1223:
                try:
                    _show_program_launch_error(path, exc)
                except Exception:
                    log.warning("user program launch error dialog unavailable")
        finally:
            _program_launch_lock.release()

    worker = threading.Thread(target=run, name="mapped-program-launch", daemon=True)
    try:
        worker.start()
    except Exception:
        _program_launch_lock.release()
        raise
    return True


def _shell_open_program(path: str) -> None:
    """Open a literal EXE with normal Windows security and failure feedback."""
    if sys.platform != "win32":
        raise OSError("Windows program launch is unavailable")
    if not Path(path).is_file():
        raise FileNotFoundError("Configured program file is unavailable")
    if shell_targets.open_through_desktop_shell(path, directory=str(Path(path).parent)):
        return

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    ole = ctypes.WinDLL("ole32", use_last_error=True)
    shell.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
    shell.ShellExecuteExW.restype = wintypes.BOOL
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole.CoInitializeEx.restype = ctypes.c_long
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    result = ole.CoInitializeEx(None, 0x2 | 0x4)  # STA, disable OLE1 DDE
    if result < 0:
        raise OSError("Cannot initialize the Windows program launcher")
    try:
        info = ShellExecuteInfo()
        info.cbSize = ctypes.sizeof(info)
        # The short-lived worker must finish Shell/DDE work before exiting.
        # Provide one actionable error below. UAC/security prompts are still
        # handled by Windows; SEE_MASK_FLAG_NO_UI does not suppress them.
        info.fMask = 0x00000100 | 0x00000400  # NOASYNC | FLAG_NO_UI
        info.lpVerb = "open"
        info.lpFile = path
        info.lpDirectory = str(Path(path).parent)
        info.nShow = 1  # SW_SHOWNORMAL; do not hide a requested application.
        if not shell.ShellExecuteExW(ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        ole.CoUninitialize()


def _show_program_launch_error(path: str, error: Exception) -> None:
    code = getattr(error, "winerror", None)
    if isinstance(error, FileNotFoundError) or code in (2, 3):
        message = "找不到程序，请在按键映射中重新填写或浏览选择 .exe 文件。"
    elif code == 5:
        message = "没有权限打开程序，请检查该文件的访问权限。"
    elif code in (193, 216):
        message = "此文件不是可运行的 Windows 程序，或与当前系统不兼容，请重新选择。"
    else:
        message = "程序启动失败，请检查路径，并尝试在文件资源管理器中双击该文件。"
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user.MessageBoxW.restype = ctypes.c_int
    user.MessageBoxW(None, message + "\n\n" + path,
                     product_identity.DISPLAY_NAME + "：无法打开程序", 0x30 | 0x10000)


# These are executable names rather than guessed window titles.  We resolve
# them through PATH and the normal per-user/system Windows program roots so a
# different install location does not break the mapping.
_APPLICATION_EXECUTABLES: Dict[key_mapping.ActionKind, Tuple[str, ...]] = {
    key_mapping.ActionKind.OPEN_CODEX: ("Codex.exe", "codex.exe"),
    key_mapping.ActionKind.OPEN_CLAUDE: ("Claude.exe", "claude.exe"),
    key_mapping.ActionKind.OPEN_CMUX: ("cmux.exe", "cmux"),
    key_mapping.ActionKind.OPEN_WECHAT: ("WeChat.exe", "Weixin.exe"),
    key_mapping.ActionKind.OPEN_CURSOR: ("Cursor.exe", "cursor.exe"),
    key_mapping.ActionKind.OPEN_SLACK: ("slack.exe", "Slack.exe"),
    key_mapping.ActionKind.OPEN_WECOM: ("WXWork.exe", "WeCom.exe"),
    key_mapping.ActionKind.OPEN_NETEASE_MUSIC: (
        "cloudmusic.exe",
        "CloudMusic.exe",
    ),
    key_mapping.ActionKind.OPEN_CHROME: ("chrome.exe", "Chrome.exe"),
    key_mapping.ActionKind.OPEN_EDGE: ("msedge.exe", "MicrosoftEdge.exe"),
    key_mapping.ActionKind.OPEN_ZED: ("Zed.exe", "zed.exe"),
}

_APPLICATION_SHORTCUT_NAMES: Dict[key_mapping.ActionKind, Tuple[str, ...]] = {
    key_mapping.ActionKind.OPEN_CODEX: ("Codex",),
    key_mapping.ActionKind.OPEN_CLAUDE: ("Claude",),
    key_mapping.ActionKind.OPEN_CMUX: ("cmux",),
    key_mapping.ActionKind.OPEN_WECHAT: ("微信", "WeChat", "Weixin"),
    key_mapping.ActionKind.OPEN_CURSOR: ("Cursor",),
    key_mapping.ActionKind.OPEN_SLACK: ("Slack",),
    key_mapping.ActionKind.OPEN_WECOM: ("企业微信", "WeCom", "WXWork"),
    key_mapping.ActionKind.OPEN_NETEASE_MUSIC: ("网易云音乐", "NetEase Cloud Music"),
    key_mapping.ActionKind.OPEN_CHROME: ("Google Chrome", "Chrome"),
    key_mapping.ActionKind.OPEN_EDGE: ("Microsoft Edge", "Edge"),
    key_mapping.ActionKind.OPEN_ZED: ("Zed",),
}


def is_application_action(action: key_mapping.ButtonAction) -> bool:
    return action.kind in key_mapping.APPLICATION_ACTIONS


def _windows_roots() -> Iterable[Path]:
    # Preserve order: per-user installs are the most common for the desktop
    # tools named in the reference repository, followed by machine installs.
    seen = set()
    for variable in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        raw = os.environ.get(variable, "").strip()
        if not raw:
            continue
        root = Path(raw)
        if root not in seen:
            seen.add(root)
            yield root


def _candidate_paths(executable_names: Sequence[str]) -> Iterable[Path]:
    # ``where``/PATH is the least opinionated lookup and also covers package
    # managers that intentionally install outside the usual roots.
    for executable_name in executable_names:
        resolved = shutil.which(executable_name)
        if resolved:
            yield Path(resolved)

    common_relative_directories = (
        Path("Programs"),
        Path("Programs", "Common"),
        Path("Google", "Chrome", "Application"),
        Path("Microsoft", "Edge", "Application"),
        Path("Tencent", "WeChat"),
        Path("Tencent", "WeCom"),
        Path("WXWork"),
        Path("Netease", "CloudMusic"),
    )
    for root in _windows_roots():
        for directory in common_relative_directories:
            for executable_name in executable_names:
                yield root / directory / executable_name


def _start_menu_shortcuts(names: Sequence[str]) -> Iterable[Path]:
    roots = []
    for variable in ("APPDATA", "PROGRAMDATA"):
        raw = os.environ.get(variable, "").strip()
        if not raw:
            continue
        roots.append(
            Path(raw) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        )
    wanted = tuple(name.casefold() for name in names)
    for root in roots:
        if not root.is_dir():
            continue
        try:
            shortcuts = root.rglob("*.lnk")
            for shortcut in shortcuts:
                stem = shortcut.stem.casefold()
                # A substring also matches uninstallers, updaters and other
                # applications. Only the known product names/aliases may launch.
                if stem in wanted:
                    yield shortcut
        except OSError:
            continue


def _path_is_file(path: Path) -> bool:
    return path.is_file()


def _is_agent_cli_path(kind: key_mapping.ActionKind, path: Path) -> bool:
    parts = tuple(part.casefold() for part in path.parts)
    if kind == key_mapping.ActionKind.OPEN_CODEX:
        return "openai" in parts and "codex" in parts and "bin" in parts
    if kind == key_mapping.ActionKind.OPEN_CLAUDE:
        return len(parts) >= 3 and parts[-3:-1] == (".local", "bin")
    return False


def _packaged_desktop_command(kind: key_mapping.ActionKind) -> Optional[Command]:
    # Store apps need their registered AppID. Their embedded codex.exe or
    # claude.exe may be a command-line tool rather than a desktop launcher.
    names = {
        key_mapping.ActionKind.OPEN_CODEX: "Codex",
        key_mapping.ActionKind.OPEN_CLAUDE: "Claude",
    }
    name = names.get(kind)
    if name is None or sys.platform != "win32":
        return None
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "Get-StartApps | Where-Object { $_.Name -eq 'Codex' -or $_.Name -eq 'Claude' } | "
             "Select-Object Name,AppID | ConvertTo-Json -Compress"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        entries = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("Name") != name:
            continue
        app_id = entry.get("AppID")
        if (isinstance(app_id, str) and "!" in app_id
                and not any(char in app_id for char in "\r\n\x00")):
            explorer = Path(os.environ.get("WINDIR", r"C:\Windows")) / "explorer.exe"
            if explorer.is_file():
                return (str(explorer), "shell:AppsFolder\\" + app_id)
    return None


def _resolve_application_command_uncached(
    action: key_mapping.ButtonAction,
    *,
    executable_exists: Callable[[Path], bool],
) -> Optional[Command]:
    """Resolve an application action to an executable command.

    ``open_remote_mic`` reuses this EXE and opens the settings window.  Other
    actions are resolved by executable name.  No path or device identity is
    persisted in the config file.
    """

    if action.kind == key_mapping.ActionKind.OPEN_REMOTE_MIC:
        executable = Path(sys.executable)
        if getattr(sys, "frozen", False) and executable_exists(executable):
            return (str(executable), "--settings")
        return None

    names = _APPLICATION_EXECUTABLES.get(action.kind)
    if not names:
        return None
    if action.kind in {
        key_mapping.ActionKind.OPEN_CODEX,
        key_mapping.ActionKind.OPEN_CLAUDE,
    }:
        for shortcut in _start_menu_shortcuts(
            _APPLICATION_SHORTCUT_NAMES.get(action.kind, ())
        ):
            if executable_exists(shortcut):
                return (str(shortcut),)
    for candidate in _candidate_paths(names):
        if not _is_agent_cli_path(action.kind, candidate) and executable_exists(candidate):
            return (str(candidate),)
    for shortcut in _start_menu_shortcuts(_APPLICATION_SHORTCUT_NAMES.get(action.kind, ())):
        if executable_exists(shortcut):
            return (str(shortcut),)
    if action.kind in {
        key_mapping.ActionKind.OPEN_CODEX,
        key_mapping.ActionKind.OPEN_CLAUDE,
    }:
        return _packaged_desktop_command(action.kind)
    return None


def clear_application_command_cache(
    action_kind: Optional[key_mapping.ActionKind] = None,
) -> None:
    with _application_command_cache_lock:
        if action_kind is None:
            _application_command_cache.clear()
        else:
            _application_command_cache.pop(action_kind, None)


def resolve_application_command(
    action: key_mapping.ButtonAction,
    *,
    executable_exists: Callable[[Path], bool] = _path_is_file,
) -> Optional[Command]:
    """Resolve an application action with a process-local install cache."""

    if executable_exists is not _path_is_file:
        return _resolve_application_command_uncached(
            action,
            executable_exists=executable_exists,
        )

    now = time.monotonic()
    with _application_command_cache_lock:
        cached = _application_command_cache.get(action.kind)
    if cached is not None:
        cached_at, command = cached
        if command is not None:
            if _path_is_file(Path(command[0])):
                return command
            clear_application_command_cache(action.kind)
        elif now - cached_at < _MISSING_COMMAND_CACHE_SECONDS:
            return None

    command = _resolve_application_command_uncached(
        action,
        executable_exists=_path_is_file,
    )
    with _application_command_cache_lock:
        _application_command_cache[action.kind] = (now, command)
    return command


def open_configured_application(
    action: key_mapping.ButtonAction,
    *,
    launcher: Optional[Launcher] = None,
) -> bool:
    """Launch one configured application action and report whether it started."""

    command = resolve_application_command(action)
    if command is None:
        return False
    starter = launcher or (
        _launch_cmux_command
        if action.kind == key_mapping.ActionKind.OPEN_CMUX
        else _launch_command
    )
    try:
        starter(command)
    except Exception:
        clear_application_command_cache(action.kind)
        raise
    return True


def open_quicker_uri(
    action: key_mapping.ButtonAction,
    *,
    launcher: Optional[UriLauncher] = None,
) -> bool:
    """Open one validated Quicker action URI through the Windows handler."""

    if action.kind != key_mapping.ActionKind.QUICKER_URI:
        return False
    uri = key_mapping.normalize_quicker_uri(action.uri)
    starter = launcher or _launch_uri
    starter(uri)
    return True


def _launch_uri(uri: str) -> None:
    if sys.platform != "win32" or not hasattr(os, "startfile"):
        raise OSError("Windows URI protocol launch is unavailable")
    # Passing the URI directly to Windows' registered protocol handler avoids
    # cmd.exe/PowerShell reinterpreting action parameters as shell syntax.
    if not shell_targets.open_through_desktop_shell(uri):
        os.startfile(uri)  # type: ignore[attr-defined]


def _launch_command(command: Sequence[str]) -> None:
    is_remote_mic = bool(getattr(sys, "frozen", False)) and Path(command[0]) == Path(sys.executable)
    if not is_remote_mic and shell_targets.open_through_desktop_shell(
        command[0], arguments=subprocess.list2cmdline(command[1:])
    ):
        return
    if len(command) == 1 and Path(command[0]).suffix.casefold() == ".lnk":
        os.startfile(command[0])  # type: ignore[attr-defined]
        return
    creation_flags = 0
    if sys.platform == "win32":
        creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=(sys.platform != "win32"),
        creationflags=creation_flags,
    )


def _launch_cmux_command(command: Sequence[str]) -> None:
    # The Windows cmux build is a terminal program. It needs its own visible
    # console and standard handles; _launch_command would discard its UI.
    if shell_targets.open_through_desktop_shell(
        command[0], arguments=subprocess.list2cmdline(command[1:])
    ):
        return
    if len(command) == 1 and Path(command[0]).suffix.casefold() == ".lnk":
        os.startfile(command[0])  # type: ignore[attr-defined]
        return
    subprocess.Popen(
        list(command),
        close_fds=(sys.platform != "win32"),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        if sys.platform == "win32" else 0,
    )
