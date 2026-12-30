"""A keyboard session owned by one remote microphone gesture."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from contextlib import suppress
from functools import lru_cache

from . import chromecast_host_activity as activity
from . import config
from . import doubao_input_profile_windows as focus
from . import voice_compatibility
from . import voice_hotkey_sync_windows as hotkeys
from . import voice_program_manager as programs
from . import win32_input


SUPPORTED_VERSIONS = frozenset(("v1.0.0.23", "v1.1.1.12", "v1.1.1.13"))
SERVICE_VERSIONS = {
    "d47bde1bf082d8a67d3a34673bfeeb7f46f8ce25283cc314352d94e9eb8d2813": "1.1.3.7",
    "4b45f2c6e2062c793b8290a7c45f05b342ea22c8800ae4c20c22c2818290324b": "1.2.0.15",
    "231612784fac1ee1c289aa06c091e5d6a1deb0ffcada9cfd0e6fe2ee0d9d4414": "1.2.1.9",
    "5c3b61175933888584061acb3f5b49fdbf784e4dffaea261f71553dde4fa33c8": "1.2.1.12",
    "fac8a7639e10bbcf63628fe34aa0dd7035444e593ef3497d42319a659a9864cb": "1.2.2.16",
}
BUILT_IN_SERVICE_HASHES = frozenset(SERVICE_VERSIONS)
START_READY_SECONDS = 8.0
SETTLED_KEYBOARD_RESULTS = (0, 3, 5)

# The helper only reports faults. An older helper can still be diagnosed by
# its exit status. Neither stdout nor exception messages are logged verbatim.
_NATIVE_STEPS = frozenset((
    "load", "open_backend", "build_profile", "list_devices", "create_controller",
    "wait_keyboard", "listen", "wait_start", "check_field", "check_keys",
    "press_modifiers", "press_trigger", "wait_finish", "release",
))
_NATIVE_REASONS = frozenset((
    "access_denied", "file_missing", "module_load", "win32", "timeout", "cancelled",
    "io_error", "field_changed", "not_enumerated", "keys_busy", "release_unconfirmed", "exception",
))
_STEPS = _NATIVE_STEPS | {"prepare", "launch", "start", "poll", "confirm", "stop", "read_report"}
_REASONS = _NATIVE_REASONS | {
    "shortcut_unsupported", "shortcut_mismatch", "shortcut_unreadable", "keyboard_not_ready",
    "capture_active", "capture_unconfirmed", "service_missing", "helper_exit",
    "helper_result", "detail_invalid", "stop_focus", "stop_failed", "owner_busy",
}
_NUMBERS = ("helper_pid", "native_code", "hresult", "exit_code", "helper_result")


def valid_failure(fields):
    return (isinstance(fields, dict) and fields.keys() == {"step", "reason", "attempt", *_NUMBERS}
            and isinstance(fields["step"], str) and fields["step"] in _STEPS
            and isinstance(fields["reason"], str) and fields["reason"] in _REASONS
            and type(fields["attempt"]) is int and 0 <= fields["attempt"] <= 2**31
            and all(type(fields[k]) is int and -1 <= fields[k] <= 0xffffffff for k in _NUMBERS))


def report_failure(report, step, *, reason=None, error=None, owner=None, attempt=0,
                   hresult=-1, native_code=-1):
    """Best effort only. Never poll the process or inspect the input field for logging."""
    if report is None:
        return
    try:
        if getattr(error, "keyboard_launch", False):
            # An on-demand replacement may still point at the retired owner.
            step, owner = "launch", None
        process = getattr(owner, "process", None)
        code = getattr(process, "returncode", None)
        if error is not None:
            if isinstance(error, KeyboardTargetChanged):
                reason = "field_changed"
            elif isinstance(error, KeyboardStartError):
                reason = error.code if error.code != "start" else "helper_result"
            elif isinstance(error, TimeoutError):
                reason = "timeout"
            elif isinstance(error, PermissionError):
                reason = "access_denied"
            elif isinstance(error, FileNotFoundError):
                reason = "file_missing"
            elif isinstance(error, OSError):
                reason = "io_error"
            else:
                reason = getattr(error, "keyboard_reason", None) or "exception"
            number = getattr(error, "winerror", None)
            if type(number) is int:
                native_code = number & 0xffffffff
        if step == "poll" and type(code) is int and reason == "helper_result":
            reason = "helper_exit"
        fields = dict(step=step, reason=reason, attempt=attempt,
                      helper_pid=getattr(process, "pid", -1), native_code=native_code,
                      hresult=hresult, exit_code=code & 0xffffffff if type(code) is int else -1,
                      helper_result=getattr(error, "helper_result", -1))
        if valid_failure(fields):
            report(**fields)
    except Exception:
        pass  # A diagnostic failure must never change the voice/cleanup result.


def _failure(reason, message):
    error = RuntimeError(message)
    error.keyboard_reason = reason
    return error


class KeyboardStartError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _start_error(result):
    code, message = {
        2: ("shortcut_unsupported", "内置键盘无法解析快捷键"),
        4: ("keyboard_not_ready", "Windows 尚未识别内置键盘"),
        5: ("keys_busy", "快捷键所需按键状态不适合发送"),
        7: ("keyboard_not_ready", "内置键盘尚未准备好"),
    }.get(result, ("start", "内置键盘提前退出"))
    error = KeyboardTargetChanged("原输入框已切换") if result == 3 else KeyboardStartError(code, message)
    if type(result) is int:
        error.helper_result = result & 0xffffffff
    return error


def _compatibility_snapshot():
    return voice_compatibility.snapshot_for(
        config.config_root(), voice_compatibility.Scope.DOUBAO_IME
    )


def _image_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@lru_cache(maxsize=8)
def _service_digest(image, stamp):
    # Startup polls for ImeService repeatedly. Re-read its bytes only when the
    # installation changes, and ignore a file that changed during the read.
    with image.open("rb") as stream:
        if _image_stamp(os.fstat(stream.fileno())) != stamp:
            raise OSError("Doubao service image changed")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if _image_stamp(os.fstat(stream.fileno())) != stamp:
            raise OSError("Doubao service image changed")
        return digest


def registered_service():
    if sys.platform != "win32" or os.environ.get("RC003_DISABLE_LIVE_INPUT") == "1":
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\DoubaoIME") as key:
            path = Path(winreg.QueryValueEx(key, "VersionDir")[0])
    except (OSError, TypeError, ValueError):
        return None
    if not path.is_absolute():
        return None
    return path / "ImeService.exe"


def service_state(image, catalog):
    built_in = image.parent.name.casefold() in SUPPORTED_VERSIONS
    if built_in and not catalog.withdrawn:
        return "matched"
    try:
        stamp = _image_stamp(image.stat())
        digest = _service_digest(image, stamp)
        if _image_stamp(image.stat()) != stamp:
            return "unknown"
    except OSError:
        return "unknown"
    return catalog.build_state(digest, built_in=built_in or digest in BUILT_IN_SERVICE_HASHES)


def installed_service(catalog=None):
    image = registered_service()
    if image is None:
        return None
    if catalog is None:
        catalog = _compatibility_snapshot()
    return image if service_state(image, catalog) == "matched" else None


def service_pid(catalog=None):
    image = installed_service(catalog)
    if image is None:
        return None
    matches = [p.pid for p in programs._iter_windows_processes() if p.executable == image]
    return matches[0] if len(matches) == 1 else None


def runtime_directory():
    root = getattr(sys, "_MEIPASS", None)
    return (Path(root) if root else Path(__file__).resolve().parents[2] / ".build") / "keyboard-runtime"


class _KeyboardProcess:
    report = None

    def _launch(self, arguments):
        bundle = runtime_directory()
        command = [str(bundle / "dotnet/dotnet.exe"), str(bundle / "VoiceKeyboard.dll"),
                   *arguments]
        env = {k:v for k,v in os.environ.items() if not k.upper().startswith(("DOTNET_", "CORECLR_", "COMPLUS_", "COR_"))}
        try:
            self.process = subprocess.Popen(command, cwd=bundle, env=env, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                            creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as error:
            error.keyboard_launch = True
            raise
        self.messages = queue.SimpleQueue()
        self.press_reported = False
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        owned = None
        with self.process.stdout as stream:
            for line in stream:
                state = line.strip()
                if state in (b"modifier", b"chord"):
                    owned = state
                elif state == b"neutral":
                    owned = None
                elif state.startswith(b"fault "):
                    self._native_fault(state)
                else:
                    self.messages.put(state)
        if owned:
            self._release_interrupted_chord(owned)

    def _native_fault(self, state):
        # Report directly from the existing reader. A short-lived helper may
        # already have been replaced when its last line reaches this thread.
        try:
            if len(state) > 128:
                raise ValueError
            _, step, reason, hr, native = state.decode("ascii").split()
            hr, native = int(hr), int(native)
            if (step not in _NATIVE_STEPS or reason not in _NATIVE_REASONS
                    or not 0 <= hr <= 0xffffffff or not -1 <= native <= 0xffffffff):
                raise ValueError
        except ValueError:
            report_failure(self.report, "read_report", reason="detail_invalid", owner=self)
            return
        report_failure(self.report, step, reason=reason, owner=self, hresult=hr, native_code=native)

    def _release_interrupted_chord(self, owned):
        # Only restore keys claimed by this device if it lost its output pipe
        # before Windows confirmed key-up. This path never presses a key.
        from ctypes import windll
        user = windll.user32
        modifiers, trigger = self.chord_keys
        keys = (*modifiers, trigger) if owned == b"chord" else modifiers
        releases = [(key, True) for key in reversed(keys) if user.GetAsyncKeyState(key) & 0x8000]
        if releases:
            win32_input._real_send_input_batch(releases)

    def _send(self, value):
        self.process.stdin.write(value + b"\n")
        self.process.stdin.flush()



class Session(_KeyboardProcess):
    def __init__(self, target, mode, prepared=None, *, host=None):
        self.catalog = _compatibility_snapshot()
        self.pid = service_pid(self.catalog)
        if not self.pid or target is None or not focus.target_is_current(target):
            raise _failure("service_missing" if not self.pid else "field_changed", "原输入框或豆包已切换")
        self.target, self.mode = target, mode
        self.identity = None
        if self.active():
            raise _failure("capture_active", "豆包已在录音")
        detected = hotkeys.read_provider_hotkey("doubao_ime", trigger=mode)
        settings = config.load_config(config.config_path())
        source = config.voice_hotkey_source_for_provider(settings, "doubao_ime", trigger=mode)
        if source == config.VOICE_HOTKEY_SOURCE_MANUAL:
            self.shortcut = config.voice_hotkey_for_provider(settings, "doubao_ime", trigger=mode)
        elif detected.ok:
            self.shortcut = detected.hotkey
        else:
            raise KeyboardStartError("shortcut_unreadable", "未读取到豆包快捷键，请刷新或手动录入")
        try:
            modifiers, trigger, _ = hotkeys.doubao_keyboard_chord(self.shortcut)
        except ValueError as exc:
            raise KeyboardStartError("shortcut_unsupported", str(exc)) from exc
        if (source == config.VOICE_HOTKEY_SOURCE_MANUAL and detected.ok
                and not hotkeys.doubao_shortcuts_match(self.shortcut, detected.hotkey)):
            raise KeyboardStartError("shortcut_mismatch", "无线麦手动快捷键和豆包设置不一致")
        self.chord_keys = modifiers, trigger
        self.shortcut_read = detected.ok
        self.arguments = [mode, self.shortcut, str(target.hwnd), str(target.focus_hwnd),
                          str(target.pid), str(target.focus_pid)]
        self.host = host
        self.prepared = host.keyboard if host is not None else prepared
        self.started_keyboard = False
        self.number = None
        self.finish_sent = False
        if self.prepared is None:
            if host is None:
                self._launch(self.arguments)
            else:
                self.prepared = host.start_for(self.arguments)
                self.started_keyboard = True
        self.sent = False
        self.ending = False
        self.stop_ok = True
        self.stop_deadline = 0.0
        self.capture_deadline = None
        self.start_deadline = time.monotonic() + START_READY_SECONDS

    def _launch(self, arguments):
        _, _, report = hotkeys.doubao_keyboard_chord(arguments[1])
        super()._launch([arguments[0], report, *arguments[2:]])

    def active(self):
        return {s.identity for s in activity.read_doubao_capture_for_pid(self.pid) if s.state == 1}

    def confirm(self):
        captures = self.active()
        if not self.sent or len(captures) != 1 or not focus.target_is_current(self.target):
            return False
        self.identity, = captures
        return True

    def healthy(self):
        owner = self.prepared or self
        return (self.sent and not self.ending and owner.process.poll() is None
                and focus.target_is_current(self.target))

    def take_press_report(self):
        device = getattr(self, "prepared", None)
        reported = (self.sent and device.press_reported) if device is not None else self.press_reported
        if not reported or getattr(self, "_press_report_consumed", False):
            return False
        self._press_report_consumed = True
        return True

    def poll_start(self, starting):
        if getattr(self, "prepared", None) is not None:
            device = self.prepared
            try:
                device.refresh()
            except (KeyboardStartError, KeyboardTargetChanged):
                # refresh reports an exited process after reading its final
                # acknowledgements. A prior poll could miss an exit here.
                settled = (device.number == device.completed
                           and device.result in (None, *SETTLED_KEYBOARD_RESULTS))
                if self.sent or not starting or not (device.released_after_exit or settled):
                    raise
                host = getattr(self, "host", None)
                if host is not None and self.started_keyboard:
                    raise  # One on-demand creation per gesture.
                if host is not None and device.number == 0:
                    report_failure(getattr(host, "report", None), "prepare", reason="helper_exit", owner=device)
                if not focus.target_is_current(self.target):
                    raise KeyboardTargetChanged("原输入框已切换")
                if self.active():
                    raise _failure("capture_active", "豆包已在录音")
                if host is None:
                    self.prepared = None
                    self._launch(self.arguments)
                else:
                    self.prepared = host.start_for(self.arguments, replacing=device)
                    self.started_keyboard = True
                self.start_deadline = time.monotonic() + START_READY_SECONDS
                return
            if self.sent and device.completed == self.number:
                raise _start_error(device.result)
            if not self.sent and starting and device.ready:
                if not focus.target_is_current(self.target):
                    raise KeyboardTargetChanged("原输入框已切换")
                if self.active():
                    raise _failure("capture_active", "豆包已在录音")
                self.number = device.begin(self.arguments)
                self.sent = True
            if not self.sent and time.monotonic() > self.start_deadline:
                raise _failure("timeout", "内置虚拟键盘未就绪")
            return
        while not self.messages.empty():
            message = self.messages.get()
            if message == b"started":
                self.press_reported = True
            elif message == b"ready" and starting and not self.sent:
                if not focus.target_is_current(self.target):
                    raise KeyboardTargetChanged("原输入框已切换")
                if self.active():
                    raise _failure("capture_active", "豆包已在录音")
                self._send(b"start")
                self.sent = True
        code = self.process.poll()
        if code is not None:
            self.reader.join(timeout=.5)
            raise _start_error(code)
        if not self.sent and time.monotonic() > self.start_deadline:
            raise _failure("timeout", "内置虚拟键盘未就绪")

    def finish(self):
        if not self.ending:
            self.ending = True
            self.stop_deadline = time.monotonic() + 1.3
        self.stop_waiting_for_field = False
        device = getattr(self, "prepared", None)
        pending = not self.finish_sent and (device is not None or not self.process.stdin.closed)
        if pending:
            submit = False
            try:
                if self.mode == "toggle" and self.sent:
                    captures = self.active()
                    if not captures and self.identity is None and time.monotonic() < self.stop_deadline:
                        return None
                    if (self.identity is not None and captures == {self.identity}
                            and service_pid(self.catalog) == self.pid):
                        if not focus.target_is_current(self.target):
                            # Retain this session's stop request until its own field is back.
                            # The native helper independently checks the field before pressing.
                            self.stop_waiting_for_field = True
                            return None
                        submit = True
            except (OSError, RuntimeError):
                # Keep the stop request pending. An incomplete capture query
                # cannot authorize sending the toggle or cancelling its owner.
                return False
            self.finish_sent = True
            if device:
                if self.sent:
                    device.end(self.number, submit or self.mode == "hold")
            else:
                try:
                    if submit:
                        self._send(b"finish")
                except OSError:
                    pass  # Check the actual capture and key state below.
                finally:
                    with suppress(OSError):
                        self.process.stdin.close()
        if device:
            try:
                device.refresh()
            except (OSError, RuntimeError):
                if device.process.poll() is None:
                    return False
            if not self.sent:
                return self.stop_ok
            if device.completed != self.number and device.process.poll() is None:
                return None
        else:
            if self.process.poll() is None or self.reader.is_alive():
                return None
        if not self.keys_released():
            return False
        if self.sent:
            try:
                captures = self.active()
                still_recording = bool(captures) if self.identity is None else self.identity in captures
            except OSError:
                return False
            if still_recording:
                if self.capture_deadline is None:
                    self.capture_deadline = time.monotonic() + 1.5
                return None if time.monotonic() < self.capture_deadline else False
        if self.stop_ok and device is not None and device.process.poll() is not None:
            device.released_after_exit = True
        return self.stop_ok

    def abandon(self):
        if getattr(self, "prepared", None) is not None:
            if self.sent and not self.finish_sent:
                self.prepared.end(self.number, False)
                self.finish_sent = True
            return
        # EOF asks the helper to release its own held chord.
        if not self.process.stdin.closed:
            self.process.stdin.close()

    def keys_released(self):
        if not self.sent:
            return True
        device = getattr(self, "prepared", None)
        if device is not None:
            if device.number != self.number:
                return False
            if device.completed == self.number and device.result in SETTLED_KEYBOARD_RESULTS:
                return True
        owner = device or self
        code = owner.process.poll()
        if code is None or owner.reader.is_alive():
            return False
        if device is None and code in SETTLED_KEYBOARD_RESULTS:
            return True
        # Even after a failed acknowledgement, the exited helper can no longer
        # press keys. Its pipe reader has finished any emergency release.
        modifiers, trigger, _ = hotkeys.doubao_keyboard_chord(self.shortcut)
        keys = (*modifiers, trigger)
        return win32_input._verified_released_raw_keys(keys) == keys


class KeyboardTargetChanged(RuntimeError):
    pass


class PreparedKeyboard(_KeyboardProcess):
    """One idle keyboard per receiving process. The gesture supplies the field."""
    def __init__(self, arguments=None, *, report=None):
        self.report = report
        self.shortcut = ""
        self.ready = False
        self.number = self.completed = 0
        self.result = None
        self.released_after_exit = False
        if arguments is None:
            self._launch(["--standby"])
        else:
            _, _, report = hotkeys.doubao_keyboard_chord(arguments[1])
            self._launch(["--prepare", arguments[0], report, *arguments[2:]])

    def refresh(self):
        while not self.messages.empty():
            row = self.messages.get().split()
            if row == [b"ready"]:
                self.ready = True
            elif row == [b"started"]:
                self.press_reported = True
            elif len(row) == 3 and row[0] == b"idle" and row[1] == str(self.number).encode():
                self.completed = self.number
                self.result = int(row[2])
                self.ready = self.result in SETTLED_KEYBOARD_RESULTS
        code = self.process.poll()
        if code is not None:
            raise _start_error(code)

    def begin(self, arguments):
        if not self.ready:
            raise _failure("keyboard_not_ready", "内置虚拟键盘未就绪")
        modifiers, trigger, report = hotkeys.doubao_keyboard_chord(arguments[1])
        self.number += 1
        self.chord_keys = modifiers, trigger
        self.press_reported = False
        self.ready = False
        self._send(" ".join(["begin", str(self.number), arguments[0], report, *arguments[2:]]).encode("ascii"))
        return self.number

    def end(self, number, finish):
        if number == self.number and self.completed != number and self.process.poll() is None:
            command = "finish" if finish else "cancel"
            try:
                self._send(f"{command} {number}".encode("ascii"))
            except OSError:
                pass  # refresh/close still require the helper's actual exit or acknowledgement.

    def close(self):
        if not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            if self.number and self.completed != self.number:
                raise RuntimeError("虚拟键盘尚未确认松开")
            # This process is idle or still preparing an already installed device.
            self.process.terminate()
            self.process.wait(timeout=2)
        self.reader.join(timeout=1)
        if self.reader.is_alive():
            raise RuntimeError("虚拟键盘清理尚未完成")


class KeyboardHost:
    """Keep the first usable keyboard owned by this receiver until it stops."""

    def __init__(self, report=None):
        self.keyboard = None
        self.report = report

    def warm_up(self):
        device = self.keyboard
        if device is not None and device.number == 0 and device.process.poll() is not None:
            # No gesture has ever owned this preparation. A connection becoming
            # ready can retry it once, without deferring creation to the press.
            # Never replace an owner that might still owe a key release.
            report_failure(self.report, "prepare", reason="helper_exit", owner=device)
            self.close()
        if self.keyboard is None:
            self.keyboard = PreparedKeyboard(report=self.report)

    def preparation_status(self):
        device = self.keyboard
        if device is None:
            return "not_started"
        if device.number:
            return "in_use"
        try:
            device.refresh()
        except KeyboardStartError:
            code = device.process.poll()
            return f"failed/{code}" if type(code) is int else "failed"
        return "ready" if device.ready else "pending"

    def start_for(self, arguments, *, replacing=None):
        if self.keyboard is not replacing or (
            replacing is not None and replacing.process.poll() is None
        ):
            raise _failure("owner_busy", "上一轮虚拟键盘仍在运行")
        self.close()
        self.keyboard = PreparedKeyboard(arguments, report=self.report)
        return self.keyboard

    def close(self):
        if self.keyboard is not None:
            self.keyboard.close()
            self.keyboard = None
