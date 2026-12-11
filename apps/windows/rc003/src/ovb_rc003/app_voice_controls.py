"""Own and operate native recording controls in a verified foreground app."""
from __future__ import annotations

import ctypes
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit

from . import doubao_input_profile_windows as window_input, voice_playback_session_windows as audio
from . import voice_program_manager, workbuddy_voice
from .chromecast_host_activity import CaptureWatch
from .sogou_submit_windows import _process_path, _visible_enabled, sha256

BACKEND = "app_voice_controls"
FLAG = "--app-voice-control"
_TIMEOUT = 4.5
_ELEMENT_UNAVAILABLE = -2147220991  # UIA_E_ELEMENTNOTAVAILABLE
_EVENT_SYSTEM_FOREGROUND = 3
_GA_ROOT = 2
_WM_QUIT = 0x0012


@dataclass(frozen=True)
class Preset:
    provider: str
    label: str
    enabled_setting: str
    exe: str
    renderer: str
    renderer_sha256: str
    max_capture_seconds: int | None = None


# The Doubao renderer can send at five minutes. Leave time to cancel first.
DOUBAO = Preset(
    "doubao_chat", "豆包电脑版", "doubao_chat_voice_enabled", "doubao.exe",
    "local_webcontents/biz/biz.pak",
    "F0AED5931A6399EFB6A4F1F5C3CDD8FD4D5D72023D783462103B5676908E01B8", 285,
)
# These UI Automation controls have no stable public automation IDs.
CODEX = Preset(
    "codex_dictation", "Codex", "codex_native_voice_enabled", "chatgpt.exe",
    "resources/webview.asar",
    "5609FFC31BE92C3FEA3193BEC625386595BDB74B84C48916C096D6EBE191C578",
)
WORKBUDDY = Preset(
    "workbuddy", "WorkBuddy", workbuddy_voice.ENABLED_SETTING, "workbuddy-app.exe",
    "resources/app.asar",
    "8C2D0F605073D1C3BFF211CB5DF86CBBD257F0954F81AC6665F5C60F49C4301E",
)
PRESETS = {preset.provider: preset for preset in (DOUBAO, CODEX, WORKBUDDY)}

_DOUBAO_CONTROLS = {
    "start": "relative flex items-center justify-around bg-dbx-fill-trans-20 ",
    "cancel": "asr-overlay-tab-content-cancel-aVWoOq ",
    "complete": "asr-overlay-tab-content-send-quS_6i ",
}
_CODEX_CONTROLS = {
    "start": {"听写", "Dictate"},
    "cancel": {"取消听写", "Cancel dictation"},
    "complete": {"停止听写", "Stop dictation"},
}
_CODEX_MODE_NAMES = {"切换模式，当前模式：Codex", "Switch mode, current mode: Codex"}
_CODEX_COMPOSER_LAYOUTS = {"thread-scroll-container", "group/home-composer-layout"}
_WORKBUDDY_CONTROLS = {
    "语音输入 Ctrl+D 或长按 Alt": "start",
    "结束语音输入": "complete",
}


def _process_ids(preset):
    return {process.pid for process in voice_program_manager._iter_windows_processes(names={preset.exe})}


def _root_window(user, hwnd):
    if not hwnd:
        return None
    ancestor = user.GetAncestor
    ancestor.argtypes = (wintypes.HWND, wintypes.UINT)
    ancestor.restype = wintypes.HWND
    return ancestor(hwnd, _GA_ROOT)


def _foreground_window():
    user = window_input._user32()
    hwnd = _root_window(user, user.GetForegroundWindow())
    if hwnd:
        pid = wintypes.DWORD()
        tid = user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if tid and pid.value:
            return window_input.InputTarget(hwnd, pid.value, tid, 0, 0, 0)
    raise OSError("Native voice foreground window is unavailable")


@dataclass(frozen=True)
class HoldTarget:
    window: window_input.InputTarget
    preset: Preset

    def is_current(self):
        return _foreground_is(self.window.hwnd, self.window.pid)

    def can_press(self):
        return self.is_current()

    def capture_watch(self):
        if _active_capture(self.window.pid, self.preset):
            return None  # An already active microphone belongs to the app.
        watch = CaptureWatch(self.read_capture, fast_start=True)
        watch.begin()
        return watch if watch.baseline == set() else None

    def read_capture(self):
        return tuple(session for session in audio.read_capture_sessions(_process_ids(self.preset))
                     if workbuddy_voice._is_cable_capture(session.endpoint_id))


def foreground_target(settings, trigger):
    enabled = [preset for preset in PRESETS.values() if settings.get(preset.enabled_setting) is True]
    if enabled and trigger == "hold":
        try:
            window = _foreground_window()
            executable = _process_path(window.pid)
            for preset in enabled:
                if _matches_executable(executable, preset):
                    return HoldTarget(window, preset)
        except OSError:
            pass
    return None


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
        if _root_window(user, hwnd) != self.target.window.hwnd:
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


class Recording:
    """Own one native recording and consume completion permission on first close."""

    def __init__(self, target):
        self.target = target
        self.focus = ForegroundWatch(target)
        self.binding = None
        self.capture = None
        self.audio_failed = False
        self.closing = False
        self.completion_pending = False
        self.start_details = {}

    def start(self, *, cancelled=None):
        if not self.focus.start():
            self.start_details["reason"] = "focus_watch_not_ready"
            self.focus.close()
            return False
        cancellation = _Cancellation(self, cancelled)
        # WorkBuddy can open the microphone after the UI Automation call returns.
        # Let the worker record ownership even if a disconnect interrupts startup.
        cancel_event = None if self.target.preset is WORKBUDDY else cancellation
        reason = cancellation.reason()
        outcome = {} if reason else self._request("start", cancel_event=cancel_event)
        self.binding = outcome.get("binding")
        self.start_details = dict(outcome.get("diagnostic", {}))
        self.start_details["worker_state"] = outcome.get("state", "no_result")
        if outcome.get("state") == "started":
            reason = cancellation.reason()
            if not reason:
                return True
        self.start_details["reason"] = reason or "worker_start_failed"
        self.start_details["cleanup_confirmed"] = self.stop()
        return False

    def can_continue(self):
        started = self.binding.get("started_at") if self.binding else None
        limit = self.target.preset.max_capture_seconds
        return (self.focus.is_current()
                and (limit is None or started is None or time.monotonic() - started < limit))

    def confirm_capture(self, identity):
        if self.target.preset is WORKBUDDY and tuple(self.binding["capture"]) != identity:
            return False
        self.capture = identity
        return True

    def stop(self, *, complete=False, cancelled=None):
        if self.binding is None:
            self.focus.close()
            return True
        if self.target.preset is WORKBUDDY:
            self.closing = True
            outcome = self._request("stop")
            if outcome.get("state") in {"closed", "target_gone"}:
                self._clear()
                return True
            return False
        cancellation = _Cancellation(self, cancelled)
        can_complete = complete and not self.closing and self.capture and not cancellation.is_set()
        self.closing = True
        if self.completion_pending:
            if self._request("confirm_stop").get("state") == "closed":
                self._clear()
                return True
            return False
        if can_complete:
            outcome = self._request("complete", cancel_event=cancellation)
            if outcome.get("state") == "completed":
                self._clear()
                return True
            if outcome.get("state") == "completion_pending":
                self.completion_pending = True
                return False
        outcome = self._request("cancel")
        if outcome.get("state") in {"cancelled", "closed"}:
            self._clear()
            return True
        return False

    def _clear(self):
        self.binding = None
        self.focus.close()

    def _request(self, action, *, cancel_event=None):
        from . import windows_diagnostics

        target = self.target.window
        payload = dict(action=action, provider=self.target.preset.provider, hwnd=target.hwnd, pid=target.pid,
                       binding=self.binding, capture=self.capture)
        try:
            with tempfile.TemporaryDirectory(prefix="remote-mic-native-voice-") as directory:
                request = Path(directory) / "request.json"
                result = Path(directory) / "result.json"
                request.write_text(json.dumps(payload), encoding="utf-8")
                command = [sys.executable]
                if not getattr(sys, "frozen", False):
                    command += ["-m", "ovb_rc003"]
                command += [FLAG, str(request), str(result)]
                try:
                    return windows_diagnostics._run_ble_diagnostics_subprocess(
                        command, result_path=str(result), cancel_event=cancel_event or threading.Event(),
                        timeout=_TIMEOUT, poll_interval=.025, terminate_wait=.25, kill_wait=.25,
                        result_reader=_read_result,
                    )
                except (windows_diagnostics.BleDiscoveryCancelledError,
                        windows_diagnostics.BleDiscoverySubprocessShutdownUnconfirmedError,
                        RuntimeError) as exc:
                    # The child journals ownership before invoking start.
                    # An uncertain completion is never reissued.
                    if self.target.preset is WORKBUDDY and action == "start":
                        state = "worker_failed"
                        if isinstance(exc, windows_diagnostics.BleDiscoverySubprocessShutdownUnconfirmedError):
                            state = "worker_exit_unconfirmed"
                        elif isinstance(exc, windows_diagnostics.BleDiscoveryCancelledError):
                            state = "worker_timeout"  # WorkBuddy start has no external cancel event.
                        saved = _read_result(result, 1) if result.exists() else {}
                        return {**saved, "state": state}
                    return _read_result(result, 1)
        except (OSError, ValueError) as exc:
            if self.target.preset is WORKBUDDY and action == "start":
                return {"state": "request_unavailable", "diagnostic": {"error_type": type(exc).__name__}}
            return {}


class _Cancellation:
    def __init__(self, recording, cancelled):
        self.recording = recording
        self.cancelled = cancelled

    def reason(self):
        if not self.recording.can_continue():
            return "foreground_lost"
        if self.cancelled and self.cancelled():
            return "host_cancelled"
        return None

    def is_set(self):
        return self.reason() is not None


def _read_result(path, returncode):
    if returncode and not Path(path).exists():
        return {"state": "worker_exit"}
    with Path(path).open(encoding="utf-8") as stream:
        result = json.loads(stream.read(4096))
    if not isinstance(result, dict):
        return {}
    if returncode and result.get("state") != "completion_pending":
        return {"state": "worker_exit", "binding": result.get("binding")}
    return result


def _runtime_id(control):
    return list(control.Element.GetRuntimeId())


def _read_controls(hwnd, pid, preset, auto, *, allow_hidden=False, executable=None, diagnostic=None):
    root = auto.ControlFromHandle(hwnd)
    if root.ProcessId != pid:
        return None, {}

    def usable(control):
        return control.IsEnabled if allow_hidden else _visible_enabled(control)

    if preset is CODEX:
        names = _CODEX_CONTROLS["cancel"] if allow_hidden else _CODEX_MODE_NAMES.union(*_CODEX_CONTROLS.values())
        buttons = _named_buttons(root, auto, names)
        return _find_codex_composer(buttons, auto, usable, cancelling=allow_hidden)
    if preset is WORKBUDDY:
        return _find_workbuddy_composer(_named_buttons(root, auto, _WORKBUDDY_CONTROLS),
                                        executable, auto, usable, diagnostic)
    return _find_doubao_chat(root, auto, usable)


def _find_doubao_chat(root, auto, usable):
    client = auto.uiautomation._AutomationClient.instance()
    automation = client.IUIAutomation
    descendants = client.UIAutomationCore.TreeScope_Descendants
    condition = automation.CreatePropertyCondition(auto.PropertyId.AutomationIdProperty, "RootWebArea")
    found = root.Element.FindAll(descendants, condition)
    documents = [auto.Control.CreateControlFromElement(found.GetElement(i)) for i in range(found.Length)]
    documents = [control for control in documents if usable(control)]
    if len(documents) != 1:
        return None, {}
    document = documents[0]
    value = document.GetPattern(auto.PatternId.ValuePattern)
    if not value:
        return None, {}
    address = value.Value
    url = urlsplit(address)
    if not _is_doubao_voice_page(url):
        return None, {}
    # Fetch the classes of invokable elements in one UIA query, even in long chats.
    condition = automation.CreatePropertyCondition(auto.PropertyId.IsInvokePatternAvailableProperty, True)
    cache = automation.CreateCacheRequest()
    cache.AddProperty(auto.PropertyId.ClassNameProperty)
    found = document.Element.FindAllBuildCache(descendants, condition, cache)
    controls = {}
    for i in range(found.Length):
        element = found.GetElement(i)
        class_name = element.CachedClassName or ""
        action = next((key for key, prefix in _DOUBAO_CONTROLS.items() if class_name.startswith(prefix)), None)
        if action is None:
            continue
        control = auto.Control.CreateControlFromElement(element)
        if (not control.ClassName.startswith(_DOUBAO_CONTROLS[action]) or not usable(control)
                or not control.GetPattern(auto.PatternId.InvokePattern)):
            continue
        if action in controls:
            raise OSError("Doubao recording control is ambiguous")
        controls[action] = control
    # This CEF document can survive navigation between conversations.
    location = hashlib.sha256(address.encode("utf-8")).hexdigest()
    return {"runtime": _runtime_id(document), "location": location}, controls


def _is_doubao_voice_page(url):
    if url.scheme != "chrome":
        return False
    if url.netloc == "doubao-launcher":
        if url.path == "/chat":
            return True
        parent, _, conversation_id = url.path.rpartition("/")
        return parent == "/chat" and conversation_id.isascii() and conversation_id.isdecimal()
    return url.netloc == "doubao-chat" and (url.path == "/chat" or url.path.startswith("/chat/"))


def _named_buttons(root, auto, names):
    # Search exact labels inside this HWND without traversing long chat histories.
    client = auto.uiautomation._AutomationClient.instance()
    automation = client.IUIAutomation
    by_name = [automation.CreatePropertyCondition(auto.PropertyId.NameProperty, name)
               for name in sorted(names)]
    condition = by_name[0]
    for match in by_name[1:]:
        condition = automation.CreateOrCondition(condition, match)
    button = automation.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty,
                                                 auto.ControlType.ButtonControl)
    found = root.Element.FindAll(client.UIAutomationCore.TreeScope_Descendants,
                                 automation.CreateAndCondition(button, condition))
    return [auto.Control.CreateControlFromElement(found.GetElement(i)) for i in range(found.Length)]


def _codex_composer(control, auto):
    composer = None
    in_composer_layout = False
    ancestor = control.GetParentControl()
    while ancestor is not None:
        classes = ancestor.ClassName
        if composer is None and classes == "contents":
            composer = ancestor
        if composer is not None and _CODEX_COMPOSER_LAYOUTS.intersection(classes.split()):
            in_composer_layout = True
        if ancestor.AutomationId == "RootWebArea":
            value = ancestor.GetPattern(auto.PatternId.ValuePattern)
            if in_composer_layout and value and value.Value == "app://-/index.html":
                return {"runtime": _runtime_id(ancestor), "composer": _runtime_id(composer)}
            return None
        ancestor = ancestor.GetParentControl()
    return None


def _find_codex_composer(buttons, auto, usable, *, cancelling):
    buttons = [control for control in buttons if usable(control)]
    if not cancelling and not any(control.Name in _CODEX_MODE_NAMES for control in buttons):
        return None, {}
    document = None
    controls = {}
    for action, names in _CODEX_CONTROLS.items():
        if cancelling and action != "cancel":
            continue
        for button in buttons:
            if button.Name not in names or not button.GetPattern(auto.PatternId.InvokePattern):
                continue
            view = _codex_composer(button, auto)
            if view is None:
                continue
            if action in controls or (document is not None and document != view):
                raise OSError("Codex recording controls are ambiguous")
            document = view
            controls[action] = button
    return document, controls


def _find_workbuddy_composer(buttons, executable, auto, usable, diagnostic=None):
    if len(buttons) != 1:
        return None, {}
    button = buttons[0]
    if not usable(button) or not button.GetPattern(auto.PatternId.LegacyIAccessiblePattern):
        return None, {}
    expected = (executable.parent / WORKBUDDY.renderer / "renderer/index.html").as_uri()
    composer = button.GetParentControl()
    document = composer
    while document is not None and document.ControlType != auto.ControlType.DocumentControl:
        document = document.GetParentControl()
    if document is None:
        return None, {}
    value = document.GetPattern(auto.PatternId.ValuePattern)
    url = urlsplit(value.Value) if value else None
    if (url is None or url.scheme != "file" or url.netloc
            or unquote(url.path).casefold() != unquote(urlsplit(expected).path).casefold()):
        return None, {}
    # Electron can replace the label after FindAll matched the old button.
    # The existing bounded polling loop must read the controls again.
    action = _WORKBUDDY_CONTROLS.get(button.Name)
    if action is None:
        if diagnostic is not None:
            diagnostic["changed_labels"] += 1
        return None, {}
    return ({"runtime": _runtime_id(document), "composer": _runtime_id(composer)}, {action: button})


def _foreground_is(hwnd, pid):
    try:
        current = _foreground_window()
        return (current.hwnd, current.pid) == (hwnd, pid)
    except OSError:
        return False


def _active_capture(pid, preset):
    pids = _process_ids(preset)
    if pid not in pids:
        return set()
    return {item.identity for item in audio.read_capture_sessions(pids) if item.state == 1}


def _owned_capture_active(payload, preset):
    capture = tuple(payload.get("capture") or ())
    if capture:
        # The recording renderer can outlive its window or main process.
        return any(item.state == 1 and item.identity == capture
                   for item in audio.read_capture_sessions({capture[2]}))
    pids = _process_ids(preset) | {payload["pid"]}
    return any(item.state == 1 for item in audio.read_capture_sessions(pids))


def _wait_for_capture_stop(payload, preset):
    deadline = time.monotonic() + .6
    while _owned_capture_active(payload, preset):
        if time.monotonic() >= deadline:
            return False
        time.sleep(.05)
    return True


def _invoke(control, auto):
    return bool(control.GetPattern(auto.PatternId.InvokePattern).Invoke(waitTime=0))


def _matches_executable(executable, preset):
    if executable is None or executable.name.casefold() != preset.exe:
        return False
    if preset is CODEX:
        package = executable.parent.parent.name.casefold()
        return (executable.parent.name.casefold() == "app"
                and package.startswith("openai.codex_") and package.endswith("_2p2nqsd0c76g0"))
    return True


def _verified_executable(pid, hwnd, preset):
    executable = _process_path(pid)
    if not _matches_executable(executable, preset):
        return None
    owner = wintypes.DWORD()
    window_input._user32().GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    return executable if owner.value == pid else None


def _accessible_default_action(control, auto):
    # Invoke can activate a background chat. Run the bound button's default
    # action directly so stopping a recording preserves the user's foreground.
    pattern = control.GetPattern(auto.PatternId.LegacyIAccessiblePattern)
    return bool(pattern and pattern.DoDefaultAction(waitTime=0))


def _stop_workbuddy(payload, auto, read_controls):
    pid, binding = payload["pid"], payload["binding"]
    expected = tuple(binding.get("capture", ()))
    deadline = time.monotonic() + 1.2
    invoked = False
    while True:
        document, controls = read_controls(allow_hidden=True)
        capture = _active_capture(pid, WORKBUDDY)
        stop = controls.get("complete") if document == binding["document"] else None
        if stop is not None and "complete" in binding and _runtime_id(stop) != binding["complete"]:
            stop = None
        owned_capture = expected in capture if expected else bool(capture)
        if not owned_capture and stop is None:
            # A start interrupted before binding the stop button may still open the mic.
            if expected or invoked or time.monotonic() >= binding["started_at"] + 3.6:
                return {"state": "closed"}
        if stop is not None and not invoked and (not capture or (
                len(capture) == 1 and (not expected or capture == {expected}))):
            invoked = _accessible_default_action(stop, auto)
            if not invoked:
                return {"state": "stop_unknown"}
            deadline = time.monotonic() + .8
        if time.monotonic() >= deadline:
            return {"state": "stop_pending"}
        time.sleep(.05)


def _perform(payload, auto, journal, diagnostic=None):
    action, hwnd, pid = (payload[name] for name in ("action", "hwnd", "pid"))
    preset = PRESETS[payload["provider"]]

    def cancel_without_button():
        # During an interrupted start, give the original recording time to
        # appear before accepting an empty capture snapshot.
        if (not payload.get("capture")
                and time.monotonic() < payload["binding"]["started_at"] + 3.6):
            return {"state": "cancel_pending"}
        return {"state": "cancel_pending" if _owned_capture_active(payload, preset) else "closed"}

    if action == "confirm_stop":
        return {"state": "completion_pending" if _owned_capture_active(payload, preset) else "closed"}
    executable = _verified_executable(pid, hwnd, preset)
    if executable is None:
        if action == "cancel":
            return cancel_without_button()
        if preset is WORKBUDDY and action == "stop":
            capture = tuple(payload["binding"].get("capture", ()))
            if capture:
                # The renderer can outlive the frame that owned the button.
                if any(item.state == 1 and item.identity == capture
                       for item in audio.read_capture_sessions({capture[2]})):
                    return {"state": "stop_pending"}
            elif _active_capture(pid, preset):
                return {"state": "stop_pending"}
        return {"state": "target_gone"}
    verify_renderer = action in {"start", "complete"}
    if verify_renderer and not _foreground_is(hwnd, pid):
        return {"state": "unsupported_or_not_foreground"}

    def read_controls(allow_hidden=False):
        if preset is WORKBUDDY:
            try:
                return _read_controls(hwnd, pid, preset, auto, allow_hidden=allow_hidden,
                                      executable=executable, diagnostic=diagnostic)
            except Exception as exc:
                if getattr(exc, "hresult", None) != _ELEMENT_UNAVAILABLE:
                    raise
                return None, {}
        return _read_controls(hwnd, pid, preset, auto, allow_hidden=allow_hidden)

    with ExitStack() as resources:
        # Overlap the file read with UIA startup and discovery. Only read the UI
        # until this worker has verified the installed renderer for this action.
        if verify_renderer:
            pool = resources.enter_context(ThreadPoolExecutor(max_workers=1))
            digest = pool.submit(sha256, executable.parent / preset.renderer)
        if auto is None:
            import uiautomation as auto
        resources.enter_context(auto.UIAutomationInitializerInThread())
        if action == "stop":
            return _stop_workbuddy(payload, auto, read_controls)
        if diagnostic is not None:
            diagnostic["stage"] = "read_start_button"
        document, controls = read_controls(allow_hidden=action == "cancel")
        if verify_renderer and (digest.result() != preset.renderer_sha256 or not _foreground_is(hwnd, pid)):
            return {"state": "unsupported_or_not_foreground"}
        if action == "start":
            if preset is WORKBUDDY:
                ready_deadline = time.monotonic() + .5
                while not controls and _foreground_is(hwnd, pid) and time.monotonic() < ready_deadline:
                    time.sleep(.05)
                    document, controls = read_controls()
            if (document is None or set(controls) != {"start"} or _active_capture(pid, preset)
                    or not _foreground_is(hwnd, pid)):
                return {"state": "not_ready"}
            binding = {"document": document, "started_at": time.monotonic()}
            journal({"state": "starting", "binding": binding})
            if diagnostic is not None:
                diagnostic["stage"] = "press_start"
            start_button = _accessible_default_action if preset is WORKBUDDY else _invoke
            if not start_button(controls["start"], auto):
                return {"state": "start_unknown", "binding": binding}
            deadline = time.monotonic() + 2.2
            if diagnostic is not None:
                diagnostic["stage"] = "await_stop_button"
            while time.monotonic() < deadline:
                try:
                    view, active = read_controls(allow_hidden=preset is WORKBUDDY)
                except Exception as exc:
                    if getattr(exc, "hresult", None) != _ELEMENT_UNAVAILABLE:
                        raise
                    time.sleep(.05)
                    continue
                if ((view is not None and view != document)
                        or (preset is not WORKBUDDY and not _foreground_is(hwnd, pid))):
                    if diagnostic is not None:
                        diagnostic["stage"] = "composer_changed"
                    break
                if preset is WORKBUDDY and view == document and "complete" in active:
                    stop_id = _runtime_id(active["complete"])
                    if "complete" not in binding:
                        binding = {**binding, "complete": stop_id}
                        journal({"state": "starting", "binding": binding})
                    if stop_id != binding["complete"]:
                        if diagnostic is not None:
                            diagnostic["stage"] = "stop_button_changed"
                        break
                    if diagnostic is not None:
                        diagnostic["stage"] = "confirm_capture"
                    capture = _active_capture(pid, preset)
                    if len(capture) == 1:
                        binding["capture"] = next(iter(capture))
                        journal({"state": "starting", "binding": binding})
                        return {"state": "started", "binding": binding}
                if view == document and {"cancel", "complete"} <= active.keys():
                    binding = {**binding, "cancel": _runtime_id(active["cancel"]),
                               "complete": _runtime_id(active["complete"])}
                    return {"state": "started", "binding": binding}
                time.sleep(.05)
            return {"state": "start_unknown", "binding": binding}

        binding = payload["binding"]
        if action == "cancel" and "cancel" not in binding:
            deadline = min(time.monotonic() + 1.4, binding["started_at"] + 3.6)
            while (document in (None, binding["document"]) and "cancel" not in controls
                   and time.monotonic() < deadline):
                time.sleep(.05)
                document, controls = read_controls(allow_hidden=True)
        same_recording_control = ("cancel" in binding and "cancel" in controls
                                  and _runtime_id(controls["cancel"]) == binding["cancel"])
        if document != binding["document"] and not (action == "cancel" and same_recording_control):
            return cancel_without_button() if action == "cancel" else {"state": "complete_unavailable"}
        if "cancel" not in controls or ("cancel" in binding and not same_recording_control):
            # Never operate a replacement button, even if the old capture is active.
            return cancel_without_button() if action == "cancel" else {"state": "complete_unavailable"}
        if action == "cancel":
            if not _accessible_default_action(controls["cancel"], auto):
                return cancel_without_button()
            return {"state": "cancelled" if _wait_for_capture_stop(payload, preset) else "cancel_pending"}
        if ("complete" not in controls or _runtime_id(controls["complete"]) != binding.get("complete")
                or not payload["capture"] or _active_capture(pid, preset) != {tuple(payload["capture"])}
                or not _foreground_is(hwnd, pid)):
            return {"state": "complete_unavailable"}
        if not _invoke(controls["complete"], auto):
            return {"state": "complete_unknown"}
        # If the worker is interrupted while checking capture, the parent can
        # still wait for closure without touching either button again.
        journal({"state": "completion_pending"})
        return {"state": "completed" if _wait_for_capture_stop(payload, preset) else "completion_pending"}


def child_main(args):
    if len(args) != 2:
        return 2
    try:
        request, result = map(Path, args)
        if (not request.is_absolute() or not result.is_absolute() or request == result
                or result.exists() or request.stat().st_size > 8192):
            return 2
        payload = json.loads(request.read_text(encoding="utf-8"))
        preset = PRESETS.get(payload["provider"])
        actions = {"start", "stop"} if preset is WORKBUDDY else {"start", "complete", "cancel", "confirm_stop"}
        if (payload["action"] not in actions or preset is None
                or any(type(payload[name]) is not int or payload[name] <= 0 for name in ("hwnd", "pid"))):
            return 2

        def write(value):
            pending = result.with_suffix(".pending")
            pending.write_text(json.dumps(value), encoding="utf-8")
            pending.replace(result)

        if preset is WORKBUDDY and payload["action"] == "start":
            diagnostic = {"stage": "verify_target", "changed_labels": 0}
            try:
                outcome = _perform(payload, None, write, diagnostic)
            except Exception as exc:
                # Keep the journaled ownership so the parent can still close our mic.
                outcome = _read_result(result, 1) if result.exists() else {}
                outcome["state"] = "worker_error"
                diagnostic["error_type"] = type(exc).__name__
                if isinstance(getattr(exc, "hresult", None), int):
                    diagnostic["hresult"] = exc.hresult
            write({**outcome, "diagnostic": diagnostic})
        else:
            write(_perform(payload, None, write))
        return 0
    except Exception:
        return 1
