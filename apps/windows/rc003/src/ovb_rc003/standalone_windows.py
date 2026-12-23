"""Single EXE sessions. All executable state belongs to the protected host root.

The launcher writes a one-use session before starting the unchanged directory
build. Nothing here accepts a cache path or an executable from a release note,
the user configuration, the command line or an environment variable.
"""
from __future__ import annotations

import ctypes as c
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from . import __version__, application_update as updates, dev_session, hid_elevation_windows, product_identity

_DOWNLOAD = re.compile(r"RemoteMicRC003-\d+\.\d+\.\d+(?:-candidate(?:\.\d+)?)?"
                       r"-standalone-unsigned\.exe(?:\.part(?:\.json)?)?")
_IDLE_MS = 300_000


def _plain(path):
    if updates._path_is_link_like(path) or (path.is_file() and path.stat().st_nlink != 1):
        raise OSError("unexpected redirect")
    return path


def _write(path, text):
    tmp = _plain(path.with_name(path.name + ".new"))
    tmp.unlink(missing_ok=True)
    with tmp.open("x", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _plain(path))


def _sha(path):
    with _plain(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def current_session():
    if not getattr(sys, "frozen", False) or dev_session.is_isolated():
        return None
    token = os.environ.pop("RC003_SINGLE_SESSION", "")
    if not re.fullmatch("[a-f0-9]{32}", token):
        return None
    root = (hid_elevation_windows._program_files_root() / "RemoteMic" / "RC003"
            / ("Single-" + hid_elevation_windows.current_user_sid()))
    app = Path(sys.executable)
    if (app.parent.parent != root or app.parent.name not in ("0", "1")
            or app.name != product_identity.windows_executable_name(__version__)):
        return None
    for path in (*root.parents, root, app.parent):
        _plain(path)
    return Session(app.parent, token)


class Session:
    def __init__(self, slot, token):
        self.slot = slot
        self.root = slot.parent
        self.downloads = self.root / "downloads"
        self.token = token
        fields = _plain(slot / "launch").read_text(encoding="utf-8").splitlines()
        if (len(fields) != 4 or fields[0] != token or not re.fullmatch("[a-f0-9]{64}", fields[1])
                or fields[1] != _plain(slot / "complete").read_text(encoding="ascii")
                or any(not Path(p).is_absolute() or Path(p).suffix.lower() != ".exe" for p in fields[2:])):
            raise OSError("invalid launcher session")
        _, self.digest, self.entry, self.previous = fields
        self.auto = not (self.root / "auto.txt").exists() or (
            _plain(self.root / "auto.txt").read_text(encoding="ascii") == "1")
        self.ready = False
        self.scheduled = False
        self.last_check_rate_limited = False
        self.removal = None
        self.request = uuid.uuid4().hex

    def activate(self):
        _write(self.slot / "ready", self.token)
        deadline = time.monotonic() + 45
        go = _plain(self.slot / "go")
        while not go.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        command = go.read_text(encoding="ascii") if go.exists() else ""
        # The recovery manager starts the retained version with a plain token.
        if command not in (self.token, "activate-" + self.token):
            raise OSError("launcher cancelled")
        self._active()
        if command != self.token:
            _write(self.slot / "ready", command)

    def _active(self):
        current = _plain(self.root / "active.txt").read_text(encoding="utf-8").splitlines()
        if current != [self.slot.name, self.digest, __version__, self.entry]:
            raise OSError("another copy is active")

    def set_auto(self, enabled):
        self._active()
        _write(self.root / "auto.txt", "1" if enabled else "0")
        self.auto = enabled

    def _prune(self, keep=None):
        self._active()
        if _plain(self.downloads).exists():
            for path in self.downloads.iterdir():
                if _DOWNLOAD.fullmatch(path.name) and path.name not in (
                    keep, f"{keep}.part", f"{keep}.part.json"
                ):
                    _plain(path).unlink()
        _plain(self.root / "retired.exe").unlink(missing_ok=True)

    def remember(self, release):
        asset = release.portable
        data = dict(tag_name="v" + release.version.text, html_url=release.release_url,
                    draft=False, prerelease=release.version.is_prerelease, body=release.notes,
                    assets=[dict(name=a.name, size=a.size, browser_download_url=a.download_url,
                                 state="uploaded", digest="sha256:" + a.github_sha256)
                            for a in (asset, release.manifest)])
        self._prune(asset.name)
        _write(self.root / "offer.json", json.dumps(data))

    def _cached(self):
        path = _plain(self.root / "offer.json")
        if path.exists() and path.stat().st_size <= 256 * 1024:
            try:
                release, _, _ = updates._parse_release(
                    json.loads(path.read_text(encoding="utf-8")), standalone=True)
                current = updates.parse_application_version(__version__)
                if release and release.version > current and (
                        current.is_prerelease or not release.version.is_prerelease):
                    return updates.ApplicationUpdateCheck(
                        updates.UpdateCheckOutcome.UPDATE_AVAILABLE, current, release)
            except (ValueError, updates.ApplicationUpdateError):
                pass
        return None

    def _approval(self, release, mode):
        asset = release.portable
        return "\n".join((self.digest, asset.github_sha256, release.version.text, asset.name, mode))

    def check(self, online):
        """Worker only. Keep an explicitly approved build until its next launch."""
        self._active()
        self.last_check_rate_limited = False
        cached = self._cached()
        self.ready = self.scheduled = False
        approval = _plain(self.root / "approved.txt")
        if cached and approval.is_file():
            self.scheduled = (approval.read_text(encoding="utf-8")
                              == self._approval(cached.release, "next"))
        result = cached
        if online and not self.scheduled:
            try:
                result = updates.check_for_update(__version__, standalone=True)
            except updates.ApplicationUpdateError as exc:
                if not cached:
                    raise
                # An offline offer is still useful. Report throttling so the same
                # background worker does not continue with three more requests.
                self.last_check_rate_limited = exc.code == "rate_limited"
        if not result or result.outcome != updates.UpdateCheckOutcome.UPDATE_AVAILABLE:
            self._prune()
            _plain(self.root / "offer.json").unlink(missing_ok=True)
            return result
        self.remember(result.release)
        asset = result.release.portable
        path = _plain(self.downloads / asset.name)
        if path.exists():
            self.ready = path.stat().st_size == asset.size and _sha(path) == asset.github_sha256
            if not self.ready:
                path.unlink()
        if not self.ready and self.scheduled:
            approval.unlink(missing_ok=True)
            self.scheduled = False
        return result

    def download(self, release, cancel, progress):
        self.remember(release)
        result = updates.download_update_package(release, updates.PackageKind.PORTABLE,
                                                 self.downloads, cancel_event=cancel,
                                                 progress_callback=progress)
        self.ready = True
        return result

    def approve(self, release, later):
        self._active()
        asset = release.portable
        if (not self.ready or not asset.github_sha256 or asset.name != updates.standalone_name(release.version.text)
                or not _plain(self.downloads / asset.name).is_file()
                or not Path(self.entry).is_file()):
            raise OSError("missing entry or package")
        _write(self.root / "approved.txt", self._approval(release, "next" if later else "now"))
        self.scheduled = later

    def cancel_approval(self):
        _plain(self.root / "approved.txt").unlink(missing_ok=True)
        self.scheduled = False

    def _manager(self, action, *args):
        self._active()
        path = _plain(self.slot / "Manage.exe")
        row = next((row.split("\t") for row in _plain(self.slot / "files.tsv")
                    .read_text(encoding="utf-8").splitlines() if row.endswith("\tManage.exe")), [])
        if len(row) != 3 or row[0] != _sha(path):
            raise OSError("invalid manager")
        return subprocess.Popen([str(path), action, str(os.getpid()), *args], cwd=self.slot,
                                close_fds=True)

    def restart(self):
        self._manager("--apply")

    def ask_uninstall(self):
        self.request = uuid.uuid4().hex
        self.removal = self._manager("--from-app", self.request)

    def uninstall_confirmed(self):
        if self.removal is None or self.removal.poll() is not None:
            self.removal = None
            return False
        if not self.request:
            return False
        path = _plain(self.root / "uninstall.request")
        return path.exists() and path.read_text(encoding="ascii") == self.request

    def cancel_removal(self):
        # Keep polling the manager until it exits. A cancelled confirmation
        # must never be picked up by a later, unrelated desktop exit.
        token, self.request = self.request, None
        if token:
            try:
                path = _plain(self.root / "uninstall.request")
                if path.read_text(encoding="ascii") == token:
                    path.unlink()
            except OSError:
                pass  # Without the matching go file the manager cannot proceed.

    def authorize_removal(self):
        self._active()
        if not self.uninstall_confirmed():
            raise OSError("removal request expired")
        _write(self.root / "uninstall.go", self.request)


def _unmetered():
    # INetworkCostManager.GetCost(NULL destination). Treat unknown, roaming,
    # over-limit and provider-specific flags as unsuitable for automatic data.
    ole = c.WinDLL("ole32")
    if ole.CoInitializeEx(None, 0) < 0:
        return False
    manager = c.c_void_p()
    try:
        def guid(number):
            return c.create_string_buffer(uuid.UUID(number + "-570f-4a9b-8d69-199fdba5723b").bytes_le)
        if ole.CoCreateInstance(guid("dcb00c01"), None, 1, guid("dcb00008"), c.byref(manager)) < 0:
            return False
        methods = c.cast(manager, c.POINTER(c.POINTER(c.c_void_p))).contents
        try:
            cost = c.c_uint32()
            get_cost = c.WINFUNCTYPE(c.c_long, c.c_void_p, c.POINTER(c.c_uint32), c.c_void_p)(methods[3])
            return get_cost(manager, c.byref(cost), None) == 0 and cost.value == 1
        finally:
            c.WINFUNCTYPE(c.c_ulong, c.c_void_p)(methods[2])(manager)
    finally:
        ole.CoUninitialize()


def can_download_idle():
    try:
        info = (c.c_uint32 * 2)(8, 0)
        if not c.WinDLL("user32").GetLastInputInfo(c.byref(info)):
            return False
        elapsed = (c.WinDLL("kernel32").GetTickCount() - info[1]) & 0xffffffff
        return elapsed >= _IDLE_MS and _unmetered()
    except (OSError, AttributeError, ValueError):
        return False
