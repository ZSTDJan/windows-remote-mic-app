"""One normal finish for a Google-owned WeType toggle capture, never a toggle.

Private message ABI is pinned to inspected binaries. Unknown versions decline.
No transcription text, process-memory reads, foreground changes or key injection.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
import hashlib
from pathlib import Path
import time

from .chromecast_host_activity import read_wetype_capture
from .chromecast_pipe_windows import inspect_peer, _bind
from . import voice_compatibility

# Exact build -> display version and whether the summary window needs a title check.
VERIFIED_BUILDS = {
    "7aae1bd693bd1e94fd2da9ccf577c8c92bfa88d87b719df3b9330fa81d19c292": ("2.1.4.6", False),
    "99ee9c3b517275c3be1ac6bc941a70d78ee7bc1139dba1bf9df9275d7de4d1ab": ("2.1.4.10", False),
    "30c235d59ca403c0fdad6c1cae57001d450fc71c5bbcf2e48d59d4d0a82dbffe": ("3.0.0.38", True),
    "df84ba7a6fe51156360ff739a944b83e090baecfa38b368c65a5616bf75d7898": ("3.0.2.36", True),
    "50e9b3818ea2cfcacab558b1f39f4d22f9ce61f7b182b8cd1d56b3bedff93d96": ("3.0.2.39", True),
    "9b3b39493eca671b5362cab8e77d763099049989908e568cd63b847d8bd5b2d8": ("3.0.3.6", True),
    "6ea7ad4374eccf399c54545dda1a8b96715d6f2a72d137c8852e27c9df922a69": ("3.0.3.8", True),
    "ca6a28ad11f1918f72e4eaf2e2b8224a3f55686a08bad6962c6206d31a51210a": ("3.0.3.11", True),
    "99067a1f5b3ee6893b323b34e32b5fddf527e02ce0819a8e1ccefbfcff4fae94": ("3.0.4.12", True),
    "4cf22b4fa9d3de8cacd691b1de50ed37ce0cc92c3a1994292ae9d9df1bb65dcf": ("3.0.4.16", True),
    "6fddfd0a7f8fe4a2febd1f164e019bd6f6c804557f492ec15f105f84ab19b869": ("3.0.4.27", True),
    "0fdaac16d27a3fa1f3dc5fa42920361ef26a20f2dced92c0c5cb10c598814228": ("3.0.4.44", True),
    "93fe6578b40dd06e59887b520550ef0a18ee271858ecf260c53ff44a15e55dd4": ("3.0.4.47", True),
    "7cc693c1d04279f9d721bb5e01917ff2bdfb7ace6c79d5fa12501845404a372a": ("3.0.4.51", True),
    "20a3894ae08762a64b34287601ea6e1196706018b80ee5fd0b3c2a0bb3b568a2": ("3.0.5.10", True),
    "1890025feb51ded5f04d357548c1711b0069823df8950f865cbee4919597596a": ("3.0.5.21", True),
    "0221cf2e255f97475ee73a0cd92be9e383816e8ed0539bcdaf8ca2b0551ba483": ("3.0.5.49", True),
}
_VERIFIED = {digest: strict for digest, (_, strict) in VERIFIED_BUILDS.items()}
STOP_WINDOW_SECONDS = 1.0
BIND_WINDOW_SECONDS = 1.0
BIND_POLL_SECONDS = .25
# In the verified binaries, StatusBarWnd and ConfigMenuWindow also carry
# WeTypeVoiceOwnUi. Only VoiceBridge's Flutter window is a finish target;
# the ordinary settings window shares this class but does not have the mark.
_VOICE_WINDOW_CLASS = "wetype.flutter.setting"
# Verified 3.x builds also mark summary windows of this class, so they
# require the ordinary VoiceBridge title in addition to the class and mark.
_VOICE_WINDOW_TITLE = "语音输入"


@dataclass(frozen=True)
class Target:
    identity: tuple
    peer: object
    hwnd: int
    image_stamp: tuple
    require_voice_title: bool = False


def _api():
    u = C.WinDLL("user32", use_last_error=True)
    callback = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    _bind(u, "EnumWindows", W.BOOL, callback, W.LPARAM)
    _bind(u, "IsWindowVisible", W.BOOL, W.HWND)
    _bind(u, "GetWindowThreadProcessId", W.DWORD, W.HWND, C.POINTER(W.DWORD))
    _bind(u, "GetPropW", W.HANDLE, W.HWND, W.LPCWSTR)
    _bind(u, "GetClassNameW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
    _bind(u, "GetWindowTextW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
    _bind(u, "SendMessageTimeoutW", C.c_ssize_t, W.HWND, W.UINT, W.WPARAM,
          W.LPARAM, W.UINT, W.UINT, C.POINTER(C.c_size_t))
    return u, callback


class _VoiceWindowTitlePending(OSError):
    def __init__(self, hwnd):
        super().__init__("voice window title pending")
        self.hwnd = hwnd


def _windows(pid, *, require_voice_title=False):
    u, callback = _api()
    found = []
    pending = []
    class_unavailable = False

    @callback
    def visit(hwnd, _):
        nonlocal class_unavailable
        owner = W.DWORD()
        u.GetWindowThreadProcessId(hwnd, C.byref(owner))
        if (owner.value == pid and u.IsWindowVisible(hwnd)
                and u.GetPropW(hwnd, "WeTypeVoiceOwnUi") == 1):
            name = C.create_unicode_buffer(256)
            length = u.GetClassNameW(hwnd, name, len(name))
            if length <= 0 or length >= len(name) - 1:
                class_unavailable = True
                return False
            if name.value == _VOICE_WINDOW_CLASS:
                if require_voice_title:
                    title = C.create_unicode_buffer(256)
                    C.set_last_error(0)
                    length = u.GetWindowTextW(hwnd, title, len(title))
                    if length == 0 and C.get_last_error() == 0:
                        pending.append(int(hwnd))
                        return True
                    if length <= 0 or length >= len(title) - 1:
                        class_unavailable = True
                        return False
                    if title.value != _VOICE_WINDOW_TITLE:
                        return True
                found.append(int(hwnd))
        return True

    if not u.EnumWindows(visit, 0) or class_unavailable:
        raise OSError("window enumeration failed")
    if pending:
        if len(pending) == 1 and not found:
            raise _VoiceWindowTitlePending(pending[0])
        raise OSError("voice window ambiguous")
    return tuple(found)


def _active():
    return {s.identity for s in read_wetype_capture() if s.state == 1}


def _stamp(path):
    s = path.stat()
    return s.st_size, s.st_mtime_ns


def bind(identity, *, expected_peer=None, expected_stamp=None, catalog=voice_compatibility.EMPTY):
    """Verify one target; a delayed window must retain the original owner."""
    if identity is None:
        return None, "capture_unbound"
    try:
        peer = inspect_peer(identity[2])
        if expected_peer is not None and peer != expected_peer:
            return None, "process_changed"
        path = Path(peer.image)
        if path.name.casefold() != "wetype_update.exe":
            return None, "process_unverified"
        before = _stamp(path)
        if expected_stamp is not None and before != expected_stamp:
            return None, "process_changed"
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if (catalog.build_state(digest, built_in=digest in _VERIFIED) != "matched"
                or _stamp(path) != before):
            return None, "version_unverified"
        # Check capture continuity even when the window is missing, so a gap
        # cannot be mistaken for a reason to keep retrying.
        if _active() != {identity}:
            return None, "capture_mismatch"
        require_voice_title = _VERIFIED.get(digest, True)
        windows = _windows(peer.pid, require_voice_title=require_voice_title)
        if not windows:
            return None, "voice_window_missing"
        if len(windows) != 1:
            return None, "voice_window_ambiguous"
        if _active() != {identity}:
            return None, "capture_mismatch"
        if inspect_peer(peer.pid) != peer:
            return None, "process_changed"
        return Target(identity, peer, windows[0], before, require_voice_title), "bound"
    except _VoiceWindowTitlePending as pending:
        try:
            if inspect_peer(peer.pid) == peer and _active() == {identity}:
                return Target(identity, peer, pending.hwnd, before, True), "voice_window_title_pending"
        except Exception:
            pass
        return None, "capture_mismatch"
    except Exception:
        return None, "unavailable"


class TargetBinding:
    """Non-blocking window discovery for one uninterrupted capture only."""

    def __init__(self, catalog=voice_compatibility.EMPTY):
        self.catalog = catalog
        self.target = None
        self.identity = None
        self.peer = None
        self.image_stamp = None
        self.pending_window = None
        self.deadline = None
        self.next_poll = 0.0
        self.done = False

    def poll(self, identity, state, now):
        if self.deadline is not None and (identity != self.identity or state != "tracking"):
            was_live = self.target is not None or not self.done
            self.take_target()
            return "capture_changed" if was_live else None
        if self.done or state != "tracking":
            return None
        if self.deadline is None:
            self.identity = identity
            self.deadline = now + BIND_WINDOW_SECONDS
            try:
                self.peer = inspect_peer(identity[2])
                self.image_stamp = _stamp(Path(self.peer.image))
            except Exception:
                self.done = True
                return "unavailable"
        if now >= self.deadline:
            self.done = True
            return "window_wait_expired"
        if now < self.next_poll:
            return None
        self.next_poll = now + BIND_POLL_SECONDS
        candidate, outcome = bind(
            identity, expected_peer=self.peer, expected_stamp=self.image_stamp, catalog=self.catalog)
        if self.pending_window is not None and (candidate is None or candidate.hwnd != self.pending_window):
            self.done = True
            return "window_changed"
        if outcome == "voice_window_title_pending":
            self.pending_window = candidate.hwnd
            return outcome
        self.target = candidate
        self.done = outcome != "voice_window_missing"
        return outcome

    def take_target(self):
        target, self.target = self.target, None
        self.done = True
        return target


def _send(hwnd):
    u, _ = _api()
    result = C.c_size_t()
    C.set_last_error(0)
    # WM_USER+100/event 8: force=false, hands_free_esc_stop, direct delivery.
    # This is not Esc injection, cancellation, event 3 (toggle), or WM_CLOSE.
    sent = u.SendMessageTimeoutW(hwnd, 0x464, 8, 0, 0x23, 100, C.byref(result))
    return bool(sent), C.get_last_error()


def finish(target, *, deadline, cancelled):
    """Return request and observation separately. Never retry an uncertain send."""
    if target is None:
        return "unbound", "unobserved", 0
    sent = False
    error = 0
    try:
        if cancelled() or time.monotonic() >= deadline:
            return "expired_or_cancelled", "unobserved", 0
        if (inspect_peer(target.peer.pid) != target.peer
                or _stamp(Path(target.peer.image)) != target.image_stamp):
            return "process_changed", "unobserved", 0
        if (_windows(target.peer.pid, require_voice_title=target.require_voice_title)
                != (target.hwnd,) or _active() != {target.identity}):
            return "target_changed", "unobserved", 0
        if cancelled() or time.monotonic() >= deadline:
            return "expired_or_cancelled", "unobserved", 0
        sent, error = _send(target.hwnd)
        if not sent:
            return "send_unconfirmed", "unobserved", error
        # Observation only: no second message even if the host remains active.
        until = min(deadline, time.monotonic() + .35)
        while True:
            if target.identity not in _active():
                return "requested", "capture_ended", error
            if cancelled() or time.monotonic() >= until:
                return "requested", "capture_still_active", error
            time.sleep(.05)
    except Exception:
        return "requested" if sent else "unavailable", "unobserved", error
