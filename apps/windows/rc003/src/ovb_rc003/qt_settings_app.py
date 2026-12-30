"""PySide6-Essentials + Qt Quick/QML settings window (XRBM-030/XRBM-031),
replacing the previous Tk view. Every validation/save/launch/log-status
decision below still goes straight through the same pure functions in
``settings_ui.py`` - this module only bridges them to QML via a
`QAbstractListModel` (``ButtonMappingModel``) and two `QObject`s
(``SettingsController``, ``DiagnosticsController``); it never duplicates
that logic.

This module deliberately does NOT import PySide6 at module import time.
``_load_qt_classes()`` performs that import lazily (and caches the result),
so merely importing ``ovb_rc003.qt_settings_app`` - e.g. transitively via
``settings_ui`` in a ``--dry-run`` smoke check, or from a pure test that
only needs ``remote_layout``/``shell_targets`` - never requires PySide6 to
be installed. ``run_settings_window()`` is the only real entry point, and
raises ``QtUnavailableError`` with an actionable message if PySide6-
Essentials is missing (source/dev runs only: the frozen build always bundles
the Qt runtime itself - see build/RemoteMicRC003.spec - so end users
never need to separately install Python or Qt).

``DiagnosticsController`` (XRBM-031's "检查与修复" fourth page) runs every
``windows_diagnostics.run_diagnostics()`` check on a plain background
``threading.Thread`` - never on the Qt GUI thread, so a slow WinRT/PortAudio
call can never freeze the window - and delivers the result back via a
cross-thread Qt signal (``Signal(object)``), which Qt automatically queues
onto the GUI thread because the receiving ``QObject`` was constructed there;
this is the standard, documented way to marshal a background-thread result
back to a Qt object living on a different thread, and needs no ``QThread``
subclass or extra locking. An ``_is_refreshing`` guard refuses to start a
second worker while one is already running (repeated "重新检测" clicks never
overlap).

Thread lifecycle at window close / process exit (XRBM-035, hardened again in
RETRY 1 - a real Windows CI crash, not merely a theoretical race,
superseded the previous "best-effort atexit join + daemon=True is good
enough" contract described here before): every background thread this
controller starts is tracked in ``_diagnostics_threads``, and
``_shutdown_diagnostics_workers()`` signals shutdown and makes a BOUNDED
join attempt on each (``_DIAGNOSTICS_THREAD_JOIN_TIMEOUT_SECONDS`` per
thread - DERIVED from ``windows_diagnostics.BLE_DISCOVERY_MAX_CANCELLATION_
SECONDS`` plus a safety margin, not an independently-guessed value - see
that constant's own definition below). The critical fix is WHEN this runs:
``run_settings_window()`` now calls it EXPLICITLY, synchronously, from a
``try/finally`` that starts right after ``DiagnosticsController`` is
constructed (i.e. right after its background worker could first exist) and
covers every exit path through ``app.exec()`` returning, ``engine.load()``
raising, or ``rootObjects()`` coming back empty - while every Qt/Python
object it built is still fully alive - not only via this module's
``atexit`` hook (``_shutdown_qt_settings_app_at_exit()``, still registered
as a defense-in-depth safety net for callers that bypass
``run_settings_window()``). A real Windows CI faulthandler dump proved the
old atexit-only timing insufficient: a background BLE-discovery worker was
still deep inside a native WinRT await when the interpreter itself began
finalizing, producing an ``0xC0000005`` access violation - daemon=True only
guarantees CPython does not block exit on a surviving thread, it says
nothing about whether that thread's native call can safely keep running
concurrently with interpreter teardown.

RETRY 1's independent review found the round-1 fix for the discovery side
itself - cancelling the asyncio Task awaiting ``discover_candidates()`` -
was ALSO insufficient: the locked pywinrt wrapper's own post-cancel wait is
itself unbounded (see ``windows_diagnostics.py``'s "-- BLE candidate --"
section for the exact source citation), so an in-process asyncio
cancellation request could never give a real hard bound either. BLE
candidate discovery therefore now runs in a genuinely separate, disposable
OS PROCESS (``windows_diagnostics._run_ble_diagnostics_subprocess()``) that
the parent can forcibly terminate/kill and CONFIRM dead within a real,
OS-enforced bound - the shutdown event doubles as that cancellation signal
(not just an emit-skip flag - see below), so a discovery attempt in flight
when shutdown begins is actually asked to stop and confirmed to have
stopped, giving the bounded join here a realistic chance to succeed instead
of only ever timing out. Every one of these threads is still created with
``daemon=True`` too, as a last-resort backstop if a future failure mode
ever defeats the process-level isolation above.

Shutdown-vs-teardown ordering (XRBM-031 RETRY 2, still true under XRBM-035):
a diagnostics worker still finishing around shutdown time must never emit
its result INTO a ``DiagnosticsController``/Qt runtime that
``_release_qt_classes_cache()`` may already have started tearing down. Two
things make this safe: ``_diagnostics_shutdown_event`` (a module-level
``threading.Event``) is set FIRST, before anything else, by
``_shutdown_diagnostics_workers()`` - ``refreshDiagnostics()`` refuses to
start a new worker once it is set, and a worker already running checks it
immediately before emitting and skips the emit entirely if it is set (any
exception the emit call raises anyway - the receiver could still be
mid-teardown despite the check - is caught and discarded, never crashing
the worker thread); and every worker's ``finally`` block unconditionally
calls ``_forget_diagnostics_thread()``, so the registry is cleaned up even
on that path. ``_shutdown_qt_settings_app_at_exit()`` still runs all three
shutdown steps (flag the shutdown, join outstanding workers, release the Qt
classes cache) in that explicit order, in one function - never relying on
Python's ``atexit`` LIFO-ordered execution of separately registered
functions (see that function's docstring for the full story).
"""

from __future__ import annotations

import atexit
from dataclasses import dataclass
import gc
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import (
    __version__,
    action_executor,
    app_voice_controls,
    application_update,
    audio_output,
    audio_playback,
    bridge_control_windows,
    bridge_launcher,
    bridge_runtime_status,
    config,
    dev_session,
    device_catalog,
    element_navigation_control_windows,
    element_navigation_runtime,
    hid_elevation_windows,
    hid_helper_consumers,
    hotkey_capture_windows,
    key_detection_bridge,
    key_mapping,
    local_transcription,
    model_voice,
    log_export,
    logging_setup,
    product_identity,
    raw_input_windows,
    remote_layout,
    remote_selection,
    resources,
    settings_audio,
    settings_capture,
    settings_configuration,
    settings_desktop,
    settings_devices,
    settings_diagnostics,
    settings_helper,
    settings_mapping,
    settings_service,
    settings_ui,
    settings_updates,
    settings_voice,
    settings_voice_hotkeys,
    shell_targets,
    single_instance,
    standalone_windows,
    startup_windows,
    vb_cable_bundle,
    voice_compatibility,
    voice_hotkey_sync_windows,
    voice_program_manager,
    voice_route,
    wetype_control_windows,
    win32_keys,
    window_chrome_windows,
    windows_diagnostics,
    workbuddy_voice,
)
from .settings_capture import _InputStartResult, _InputStopResult
from .settings_desktop import (
    _APPLICATION_EXIT_SAVE_WAIT_TIMEOUT_SECONDS,
    _APPLICATION_EXIT_WAIT_TIMEOUT_SECONDS,
    _SETTINGS_BACKGROUND_JOIN_TIMEOUT_SECONDS,
)
from .settings_operations import (
    _AnyEvent,
    _driver_action_active_event,
    _vb_cable_test_active_event,
)
from .settings_service import (
    _BRIDGE_RECONNECT_BUSY_TIMEOUT_MS,
    _BRIDGE_STATUS_MISSING_AFTER_SECONDS,
)
from .settings_voice_hotkeys import _VOICE_HOTKEY_TASK_TIMEOUT_MS, _VoiceHotkeyTransaction

if getattr(sys, "frozen", False):
    from . import xiaomi_input_reports as frida_compat
else:
    from . import frida_compat


_COMBO_MODIFIER_LABELS = {
    "tv": "TV",
    "menu": "菜单",
    "home": "主页",
}

class QtUnavailableError(RuntimeError):
    """Qt imports or the settings QML could not be loaded."""

    def __init__(self, message, *, qml_location=None):
        super().__init__(message)
        self.qml_location = qml_location


def _load_settings_root(engine, main_qml, url):
    # Qt normally returns an empty root list on load failure. Save only a
    # location in our own QML directory, never the warning text or full URL.
    location = (main_qml.name, None, None)

    def capture(warnings):
        nonlocal location
        for warning in warnings:
            path = Path(warning.url().toLocalFile())
            if (path.parent == main_qml.parent and path.suffix == ".qml"
                    and path.stem.isascii() and path.stem.isidentifier()):
                line, column = warning.line(), warning.column()
                location = (path.name, line if line > 0 else None, column if column > 0 else None)

    warnings = getattr(engine, "warnings", None)
    if warnings is not None:
        try:
            warnings.connect(capture)
        except (RuntimeError, TypeError):
            warnings = None  # Collecting diagnostics must not prevent loading.
    try:
        engine.load(url)
    finally:
        if warnings is not None:
            try:
                warnings.disconnect(capture)
            except (RuntimeError, TypeError):
                pass
    roots = engine.rootObjects()
    if roots:
        return roots[0]
    error = QtUnavailableError("无法加载设置界面。", qml_location=location)
    try:
        (main_qml.parent / location[0]).stat()
    except OSError as cause:
        raise error from cause
    raise error


def _apply_application_icon(app, window, icon_type, icon_path: Path) -> None:
    """Applies one state icon to Qt's default and the loaded native window."""

    icon = icon_type(str(icon_path))
    set_application_icon = getattr(app, "setWindowIcon", None)
    if callable(set_application_icon):
        set_application_icon(icon)
    set_window_icon = getattr(window, "setIcon", None)
    if callable(set_window_icon):
        set_window_icon(icon)


def _apply_application_identity(app) -> None:
    """Applies the shared user-visible name to Qt's process identity."""

    set_application_name = getattr(app, "setApplicationName", None)
    if callable(set_application_name):
        set_application_name(product_identity.DISPLAY_NAME)


def _connect_application_exit(app, controller) -> None:
    """Make full exit a host responsibility instead of relying only on QML."""

    controller.applicationExitReady.connect(app.quit)


def _qml_directory() -> Path:
    """Locates the ``qml/`` directory this module's QML files live in,
    mirroring resources.py's frozen-vs-source-checkout lookup: in a frozen
    (PyInstaller) build, ``build/RemoteMicRC003.spec`` collects the
    qml sources under ``ovb_rc003_qml`` inside the COLLECT output, which the
    bootloader exposes via ``sys._MEIPASS`` at runtime (see resources.py's
    module docstring for why ``sys._MEIPASS`` - not the exe's own directory
    - is the correct base path for bundled, non-Python data in a one-dir
    build). In an unfrozen (source checkout or ``pip install``) run, the
    qml/ directory is simply this module's own sibling directory.
    """

    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        return Path(frozen_root) / "ovb_rc003_qml"
    return Path(__file__).resolve().parent / "qml"


def _settings_window_handle(window: object) -> int:
    if sys.platform != "win32":
        return 0
    try:
        hwnd = int(window.winId())  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        return 0
    return hwnd if hwnd > 0 else 0


def _mark_settings_window_for_activation(
    window: object,
    *,
    hwnd: Optional[int] = None,
) -> bool:
    """Mark the real native QML window for duplicate-launch reactivation."""

    resolved_hwnd = _settings_window_handle(window) if hwnd is None else int(hwnd)
    if not resolved_hwnd:
        return False
    return single_instance.mark_settings_window(resolved_hwnd)


_qt_classes_cache: Optional[dict] = None

# Every background diagnostics worker thread DiagnosticsController.
# refreshDiagnostics() starts is appended here (and discarded once it
# finishes - see _forget_diagnostics_thread()), purely so tests/diagnostics
# can observe how many are currently tracked. This is NOT what makes thread
# cleanup safe - see module docstring's "Thread lifecycle at process exit"
# section (XRBM-031 RETRY 1 item 6): _join_diagnostics_threads_at_exit()
# below only ever makes a bounded, best-effort join attempt; the actual
# safety property (process exit is never blocked indefinitely) comes from
# every one of these threads being created with daemon=True.
_diagnostics_threads: "list[threading.Thread]" = []
_diagnostics_threads_lock = threading.Lock()

# Set exactly once, by _begin_diagnostics_shutdown() (only ever called from
# _shutdown_qt_settings_app_at_exit() in production - see that function's
# docstring), BEFORE anything else happens at process exit (XRBM-031 RETRY
# 2). refreshDiagnostics() refuses to start a new worker once this is set;
# a worker already running checks it immediately before emitting its result
# and skips the emit entirely if it is set, so a diagnostics result can
# never be delivered into a DiagnosticsController/Qt runtime that may
# already be mid-teardown. Tests that set this directly (rather than via
# _shutdown_qt_settings_app_at_exit()) MUST .clear() it afterward - it is
# process-global, persistent state, not per-test.
_diagnostics_shutdown_event = threading.Event()

# Safety margin on top of the longest diagnostics-child cancellation bound
# below. It covers the worker thread's own small amount of Python cleanup
# after the BLE or active-audio subprocess has been confirmed stopped.
_DIAGNOSTICS_THREAD_JOIN_SAFETY_MARGIN_SECONDS = 2.0

# Per-thread bound for the best-effort atexit join below - a module-level
# constant (rather than a literal inline) specifically so a test can lower
# it and prove the join is genuinely bounded/non-hanging without waiting
# out the real default (see tests/test_qt_settings_app.py).
#
# XRBM-035 RETRY 1 P1 #2: derive this from the subprocess layer's own
# cancellation constants, rather than an independent flat guess. The max()
# keeps both BLE discovery and the explicit VB-CABLE child inside the same
# bounded shutdown contract if either implementation changes later.
_VB_CABLE_BRIDGE_RECOVERY_SECONDS = (
    bridge_control_windows.DEFAULT_EXIT_TIMEOUT_SECONDS
    + bridge_launcher.DEFAULT_GRACE_CHECKS
    * bridge_launcher.DEFAULT_POLL_INTERVAL_SECONDS
)
_DIAGNOSTICS_THREAD_JOIN_TIMEOUT_SECONDS = (
    max(
        windows_diagnostics.BLE_DISCOVERY_MAX_CANCELLATION_SECONDS,
        windows_diagnostics.VB_CABLE_LOOPBACK_MAX_CANCELLATION_SECONDS
        + _VB_CABLE_BRIDGE_RECOVERY_SECONDS,
        windows_diagnostics.OUTPUT_ENDPOINT_PREFLIGHT_MAX_CANCELLATION_SECONDS,
    )
    + _DIAGNOSTICS_THREAD_JOIN_SAFETY_MARGIN_SECONDS
)



@dataclass(frozen=True)
class _VbCableTestWorkflowResult:
    loopback_result: object = None
    bridge_was_running: bool = False
    stop_error: str = ""
    restart_result: object = None
    restart_skipped_for_exit: bool = False


def _remember_diagnostics_thread(thread: "threading.Thread") -> None:
    with _diagnostics_threads_lock:
        _diagnostics_threads.append(thread)


def _forget_diagnostics_thread(thread: "threading.Thread") -> None:
    with _diagnostics_threads_lock:
        if thread in _diagnostics_threads:
            _diagnostics_threads.remove(thread)


def _begin_diagnostics_shutdown() -> None:
    """Flags that process shutdown has begun - see
    ``_diagnostics_shutdown_event``'s own comment above and
    ``_shutdown_qt_settings_app_at_exit()``'s docstring below for the full
    ordering contract this is one step of. Idempotent (``Event.set()`` is
    always safe to call more than once); kept as its own tiny function
    purely so a test can call/assert on this ONE step in isolation from the
    join/cache-release steps that follow it.
    """

    _diagnostics_shutdown_event.set()


def _join_diagnostics_threads_at_exit() -> None:
    """Best-effort courtesy only - see module docstring's "Thread lifecycle
    at process exit" section. Never treat this function returning as proof
    every thread it attempted to join has actually stopped. Deliberately
    does NOT itself touch ``_diagnostics_shutdown_event`` (that is
    ``_begin_diagnostics_shutdown()``'s job, called separately, first, by
    ``_shutdown_qt_settings_app_at_exit()``) - kept orthogonal so tests can
    still call this function alone (as XRBM-031 RETRY 1's tests already do)
    without it leaving global shutdown state behind for later tests.
    """

    with _diagnostics_threads_lock:
        threads = list(_diagnostics_threads)
    for thread in threads:
        thread.join(timeout=_DIAGNOSTICS_THREAD_JOIN_TIMEOUT_SECONDS)


def _release_qt_classes_cache() -> None:
    """Drops this module's cached dynamically-created
    ``QObject``/``QAbstractListModel`` subclasses and asks the cyclic
    garbage collector to reclaim them while the interpreter is still fully
    alive, rather than leaving that to CPython's own shutdown-time
    finalization pass. Only ever called from
    ``_shutdown_qt_settings_app_at_exit()`` below (see that function's
    docstring for why it must run LAST, after diagnostics shutdown/join).

    Root cause this works around: ``PySide6.QtCore.Property`` descriptors
    hold a reference cycle back to their owning class that shiboken's C
    extension type does not fully support ``tp_clear`` for - reproduced
    with a minimal, completely unrelated repro (a single trivial
    ``Property``-having ``QObject`` subclass, left referenced at module
    scope with no closures, no caching, nothing else from this project
    involved). ``gc.collect()`` called explicitly *before* shutdown resolves
    that same cycle cleanly; the identical cycle left for ``Py_FinalizeEx``'s
    own final collection pass instead prints
    ``ResourceWarning: gc: N uncollectable objects at shutdown`` - a
    substring this project's ``windows-rc003-ci.yml`` test-suite step
    explicitly greps for and fails the build on (see
    tests/test_qt_lifecycle_cleanup.py for the subprocess-based regression
    proving this exact command stays clean).

    A deliberate no-op whenever ``_load_qt_classes()`` was never actually
    called in this process (the cache is still ``None``), which covers
    every non-Qt test process and ``--dry-run``.
    """

    global _qt_classes_cache
    if _qt_classes_cache is None:
        return
    _qt_classes_cache = None
    gc.collect()


def _shutdown_diagnostics_workers() -> None:
    """The ONE production shutdown contract for in-flight diagnostics
    workers (XRBM-035): flag shutdown, THEN bounded-wait for every tracked
    worker thread - steps 1+2 of ``_shutdown_qt_settings_app_at_exit()``'s
    three steps, factored out into their own function so both
    ``run_settings_window()`` (called explicitly right after ``app.exec()``
    returns, while every Qt/Python object it built is still fully alive -
    see that function) and the real QML load probe
    (``tests/test_qt_settings_app.py``'s ``_QML_LOAD_PROBE_SCRIPT``, which
    reproduces a settings window closing before a real background BLE
    discovery finishes) call the EXACT SAME helper, instead of each
    reimplementing shutdown or relying solely on this module's ``atexit``
    hook.

    Why this matters (XRBM-034 REPLAN, XRBM-035 red evidence): a Windows CI
    run's faulthandler dump showed the real crash thread still deep inside
    ``ble_transport_winrt.discover_candidates()``'s WinRT
    ``find_all_async_aqs_filter`` await, called from a
    ``DiagnosticsController`` background worker, well after this module's
    own ``atexit``-only join had already returned (its 2-second best-effort
    bound elapsing without the thread actually stopping) - by the time the
    interpreter itself began finalizing, that native WinRT call was still
    running concurrently with CPython/shiboken teardown, producing the
    observed ``0xC0000005`` access violation. Calling this function
    EXPLICITLY, synchronously, at the natural point the window is closing
    (not only via ``atexit``, which can fire arbitrarily late relative to
    Qt/native object teardown) gives every in-flight BLE discovery a real,
    bounded chance to be forcibly terminated and CONFIRMED dead at the OS
    process level (see
    ``windows_diagnostics._run_ble_diagnostics_subprocess()``) before that
    teardown ever begins - not merely a best-effort join on a thread nothing
    ever asked to stop.

    Idempotent - ``_begin_diagnostics_shutdown()`` is (``Event.set()`` is
    always safe to call more than once) and ``_join_diagnostics_threads_at_
    exit()`` is (an empty/already-finished registry joins instantly) - safe
    to call once here and again later via ``_shutdown_qt_settings_app_at_
    exit()`` as a defense-in-depth safety net for any path that does not go
    through ``run_settings_window()``.
    """

    _begin_diagnostics_shutdown()
    _join_diagnostics_threads_at_exit()


def _shutdown_qt_settings_app_at_exit() -> None:
    """The ONLY function this module registers via ``atexit`` (XRBM-031
    RETRY 2). Runs every shutdown step in one explicit, hard-coded order:

    1.-2. ``_shutdown_diagnostics_workers()`` - flags shutdown, then makes a
       bounded join attempt on every tracked worker thread (see that
       function's own docstring for why this is also called explicitly by
       ``run_settings_window()``, not only reached here);
    3. ``_release_qt_classes_cache()`` - only now, after every worker has
       either finished or had its bounded join time out, release the
       cached Qt classes.

    Why this is ONE function instead of separately ``atexit.register()``-ing
    each step (which is what the original XRBM-031 submission and its RETRY
    1 fix both did): ``atexit`` runs its registered functions in LIFO order
    (last registered, first executed) - registering the join hook first and
    the cache-release hook second, as before, meant the cache release
    actually ran FIRST at real process exit, the reverse of the order this
    module's own docstring already claimed. A diagnostics worker finishing
    right around that window could then emit its result into a
    ``DiagnosticsController``/Qt runtime whose cached classes were already
    being torn down. Collapsing every step into one function and
    registering that ONE function removes the dependency on ``atexit``'s
    LIFO ordering (and the silent-breakage risk of some future edit
    reordering two separate ``atexit.register()`` calls) entirely - the
    order is just ordinary, explicit Python statement order here.

    This remains registered as a defense-in-depth safety net (e.g. for a
    caller that never reaches ``run_settings_window()``'s own explicit
    call) - production windows must never depend on ``atexit`` alone; see
    ``_shutdown_diagnostics_workers()``'s docstring for why.
    """

    _shutdown_diagnostics_workers()
    _release_qt_classes_cache()


atexit.register(_shutdown_qt_settings_app_at_exit)


def _load_qt_classes() -> dict:
    """Imports PySide6 and defines every QObject/QAbstractListModel
    subclass this module needs, INSIDE this function body - not at module
    level - so that importing ``qt_settings_app`` itself never requires
    PySide6 (see module docstring). Cached after the first successful call
    within a process; a missing-PySide6 failure is never cached, so a
    caller that installs PySide6 into the same running process (unlikely in
    practice, but exercised by tests) would see a subsequent call succeed.
    """

    global _qt_classes_cache
    if _qt_classes_cache is not None:
        return _qt_classes_cache

    try:
        from PySide6.QtCore import (
            Property,
            QAbstractListModel,
            QByteArray,
            QEvent,
            QModelIndex,
            QObject,
            QStandardPaths,
            QTimer,
            Qt,
            QUrl,
            Signal,
            Slot,
        )
        from PySide6.QtGui import QIcon
        from PySide6.QtQml import QQmlApplicationEngine, qmlRegisterSingletonInstance
        from PySide6.QtQuick import QQuickWindow
        from PySide6.QtQuickControls2 import QQuickStyle
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:
        raise QtUnavailableError(
            "PySide6-Essentials 未安装，无法打开 Qt 设置界面。源码运行请先在本项目"
            "的虚拟环境中执行 `pip install -r requirements.txt`（已包含 "
            f"PySide6-Essentials）；打包后的 {product_identity.windows_executable_name(__version__)} 自带 Qt 运行"
            "时，不需要终端用户单独安装 Python 或 Qt。"
        ) from exc

    _DisplayRole = Qt.ItemDataRole.DisplayRole
    _UserRole = Qt.ItemDataRole.UserRole

    _QT_MODIFIER_KEY_TOKENS = {
        Qt.Key.Key_Control.value: "ctrl",
        Qt.Key.Key_Shift.value: "shift",
        Qt.Key.Key_Alt.value: "alt",
        Qt.Key.Key_AltGr.value: "alt",
        Qt.Key.Key_Meta.value: "win",
        Qt.Key.Key_Super_L.value: "win",
        Qt.Key.Key_Super_R.value: "win",
    }
    _QT_MODIFIER_FLAG_TOKENS = (
        (Qt.KeyboardModifier.ControlModifier.value, "ctrl"),
        (Qt.KeyboardModifier.ShiftModifier.value, "shift"),
        (Qt.KeyboardModifier.AltModifier.value, "alt"),
        (Qt.KeyboardModifier.MetaModifier.value, "win"),
    )
    _QT_SPECIAL_KEY_TOKENS = {
        Qt.Key.Key_Backspace.value: "backspace",
        Qt.Key.Key_Tab.value: "tab",
        Qt.Key.Key_Backtab.value: "tab",
        Qt.Key.Key_Return.value: "enter",
        Qt.Key.Key_Enter.value: "numpad_enter",
        Qt.Key.Key_Escape.value: "escape",
        Qt.Key.Key_Space.value: "space",
        Qt.Key.Key_PageUp.value: "page_up",
        Qt.Key.Key_PageDown.value: "page_down",
        Qt.Key.Key_End.value: "end",
        Qt.Key.Key_Home.value: "home",
        Qt.Key.Key_Left.value: "left",
        Qt.Key.Key_Up.value: "up",
        Qt.Key.Key_Right.value: "right",
        Qt.Key.Key_Down.value: "down",
        Qt.Key.Key_Insert.value: "insert",
        Qt.Key.Key_Delete.value: "delete",
        Qt.Key.Key_Menu.value: "apps",
        Qt.Key.Key_CapsLock.value: "caps_lock",
        Qt.Key.Key_NumLock.value: "num_lock",
        Qt.Key.Key_ScrollLock.value: "scroll_lock",
        Qt.Key.Key_Print.value: "print_screen",
        Qt.Key.Key_Pause.value: "pause",
        Qt.Key.Key_Back.value: "browser_back",
        Qt.Key.Key_Forward.value: "browser_forward",
        Qt.Key.Key_MediaNext.value: "media_next",
        Qt.Key.Key_MediaPrevious.value: "media_previous",
        Qt.Key.Key_MediaStop.value: "media_stop",
        Qt.Key.Key_MediaPlay.value: "media_play_pause",
        Qt.Key.Key_VolumeMute.value: "volume_mute",
        Qt.Key.Key_VolumeDown.value: "volume_down",
        Qt.Key.Key_VolumeUp.value: "volume_up",
    }
    _QT_KEYPAD_TOKENS = {
        Qt.Key.Key_Plus.value: "numpad_add",
        Qt.Key.Key_Minus.value: "numpad_subtract",
        Qt.Key.Key_Asterisk.value: "numpad_multiply",
        Qt.Key.Key_Slash.value: "numpad_divide",
        Qt.Key.Key_Period.value: "numpad_decimal",
        Qt.Key.Key_Comma.value: "numpad_decimal",
        Qt.Key.Key_Enter.value: "numpad_enter",
        Qt.Key.Key_Return.value: "numpad_enter",
        Qt.Key.Key_Clear.value: "numpad_clear",
        Qt.Key.Key_PageUp.value: "numpad_page_up",
        Qt.Key.Key_PageDown.value: "numpad_page_down",
        Qt.Key.Key_End.value: "numpad_end",
        Qt.Key.Key_Home.value: "numpad_home",
        Qt.Key.Key_Left.value: "numpad_left",
        Qt.Key.Key_Up.value: "numpad_up",
        Qt.Key.Key_Right.value: "numpad_right",
        Qt.Key.Key_Down.value: "numpad_down",
        Qt.Key.Key_Insert.value: "numpad_insert",
        Qt.Key.Key_Delete.value: "numpad_delete",
    }

    def _qt_hotkey_token(
        key: int,
        text: str,
        modifiers: int,
        *,
        native_virtual_key: int = 0,
        native_scan_code: int = 0,
    ) -> str:
        key = int(key)
        # A forwarded hook-health probe can also reach Qt. Qt does not retain
        # LLKHF_INJECTED; VK_NONAME is reserved and cannot be a user key here.
        if native_virtual_key == hotkey_capture_windows.VK_NONAME:
            return ""
        keypad_token = (_QT_KEYPAD_TOKENS.get(key)
                        if modifiers & Qt.KeyboardModifier.KeypadModifier.value else None)
        if keypad_token in win32_keys.UNSUPPORTED_KEY_MESSAGES:
            return keypad_token
        # Native identity survives Ctrl control characters, IMEs and layouts.
        # The same decoder is used by the low-level hook and the Qt fallback.
        if sys.platform == "win32" and native_virtual_key:
            flags = (hotkey_capture_windows.LLKHF_EXTENDED
                     if native_scan_code & 0xFF00 == 0xE000 else 0)
            if native_virtual_key == 0x0D and (key == Qt.Key.Key_Enter.value
                                            or modifiers & Qt.KeyboardModifier.KeypadModifier.value):
                flags |= hotkey_capture_windows.LLKHF_EXTENDED
            return hotkey_capture_windows.token_for_keyboard_event(
                native_virtual_key, native_scan_code, flags
            )
        if modifiers & Qt.KeyboardModifier.KeypadModifier.value:
            if keypad_token is not None:
                return keypad_token
            if Qt.Key.Key_0.value <= key <= Qt.Key.Key_9.value:
                return f"numpad{chr(key)}"
            return "unsupported_key"
        token = _QT_MODIFIER_KEY_TOKENS.get(key) or _QT_SPECIAL_KEY_TOKENS.get(key)
        if token is not None:
            return token
        if Qt.Key.Key_F1.value <= key <= Qt.Key.Key_F24.value:
            return f"f{key - Qt.Key.Key_F1.value + 1}"
        if Qt.Key.Key_0.value <= key <= Qt.Key.Key_9.value:
            return chr(key)
        if Qt.Key.Key_A.value <= key <= Qt.Key.Key_Z.value:
            return chr(key).lower()
        if 0 <= key <= 0x10ffff:
            symbol = chr(key)
            token = win32_keys.KEY_SYMBOL_TOKENS.get(symbol)
            if token is None and modifiers & Qt.KeyboardModifier.ShiftModifier.value:
                token = win32_keys.KEY_SHIFTED_SYMBOL_TOKENS.get(symbol)
            if token is not None:
                return token
        # Retain an unrecognized edge so a chord cannot silently lose a key.
        return "unsupported_key"

    class ButtonMappingModel(QAbstractListModel):
        """One row per physical RC003 button (13 total, in
        remote_layout.BUTTON_ORDER - 12 ordinary HID buttons plus mic),
        exposing its identity, current mapping texts and shared selected
        state to the full-width QML mapping matrix. Hotspot roles remain for
        compatibility with older consumers of the model, but the current
        settings page uses the matrix as its sole RC003 mapping view.
        """

        ButtonIdRole = _UserRole + 1
        DisplayNameRole = _UserRole + 2
        HidUsageRole = _UserRole + 3
        ActionTextRole = _UserRole + 4
        DoubleClickTextRole = _UserRole + 5
        LongPressTextRole = _UserRole + 6
        IsMicRole = _UserRole + 7
        IsSelectedRole = _UserRole + 8
        XRole = _UserRole + 9
        YRole = _UserRole + 10
        WidthRole = _UserRole + 11
        HeightRole = _UserRole + 12
        IsVoiceRole = _UserRole + 13
        SingleNoteRole = _UserRole + 14
        DoubleNoteRole = _UserRole + 15
        LongNoteRole = _UserRole + 16

        # Emitted whenever a QML combo box edits a row's action text
        # (button_id, new display text) - SettingsController does not need
        # this directly (it reads the model back at save time via
        # to_display_map()), but it is kept for any future listener/test.
        actionEdited = Signal(str, str)
        mappingEdited = Signal()

        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self._profile = device_catalog.RC003_ID
            self._initialize_rows()

        def set_profile(self, profile: str) -> None:
            if profile == self._profile:
                return
            self.beginResetModel()
            self._profile = profile
            self._initialize_rows()
            self.endResetModel()

        def _initialize_rows(self) -> None:
            self._button_ids: List[str] = list(remote_layout.button_order(self._profile))
            self._action_text: Dict[str, str] = {bid: "" for bid in self._button_ids}
            self._program_paths: Dict[str, Dict[str, str]] = {bid: {} for bid in self._button_ids}
            self._text_content: Dict[str, Dict[str, str]] = {
                bid: {} for bid in self._button_ids
            }
            self._text_input_modes: Dict[str, Dict[str, str]] = {bid: {} for bid in self._button_ids}
            self._secondary_action_text: Dict[str, Dict[str, str]] = {
                bid: {
                    key_mapping.ButtonTrigger.DOUBLE_CLICK.value: (
                        settings_ui.SECONDARY_UNCONFIGURED_DISPLAY
                    ),
                    key_mapping.ButtonTrigger.LONG_PRESS.value: (
                        settings_ui.SECONDARY_UNCONFIGURED_DISPLAY
                    ),
                }
                for bid in self._button_ids
            }
            self._display_notes: Dict[str, Dict[str, str]] = {
                bid: {
                    key_mapping.ButtonTrigger.SINGLE_CLICK.value: "",
                    key_mapping.ButtonTrigger.DOUBLE_CLICK.value: "",
                    key_mapping.ButtonTrigger.LONG_PRESS.value: "",
                }
                for bid in self._button_ids
            }
            self._selected_button_id: str = "ok"

        def rowCount(self, parent=QModelIndex()) -> int:  # noqa: B008 - QML model convention
            if parent.isValid():
                return 0
            return len(self._button_ids)

        def roleNames(self):
            return {
                self.ButtonIdRole: QByteArray(b"buttonId"),
                self.DisplayNameRole: QByteArray(b"displayName"),
                self.HidUsageRole: QByteArray(b"hidUsage"),
                self.ActionTextRole: QByteArray(b"actionText"),
                self.DoubleClickTextRole: QByteArray(b"doubleClickText"),
                self.LongPressTextRole: QByteArray(b"longPressText"),
                self.IsMicRole: QByteArray(b"isMic"),
                self.IsSelectedRole: QByteArray(b"isSelected"),
                self.XRole: QByteArray(b"hotspotX"),
                self.YRole: QByteArray(b"hotspotY"),
                self.WidthRole: QByteArray(b"hotspotWidth"),
                self.HeightRole: QByteArray(b"hotspotHeight"),
                self.IsVoiceRole: QByteArray(b"isVoice"),
                self.SingleNoteRole: QByteArray(b"singleNote"),
                self.DoubleNoteRole: QByteArray(b"doubleNote"),
                self.LongNoteRole: QByteArray(b"longNote"),
            }

        def data(self, index, role: int = _DisplayRole):
            if not index.isValid() or not (0 <= index.row() < len(self._button_ids)):
                return None
            button_id = self._button_ids[index.row()]
            hotspot = remote_layout.hotspot_for(button_id, self._profile)
            if role in (self.ButtonIdRole, _DisplayRole):
                return button_id
            if role == self.DisplayNameRole:
                return remote_layout.display_names(self._profile)[button_id]
            if role == self.HidUsageRole:
                if self._profile == device_catalog.CHROMECAST_ID:
                    code = remote_layout.CHROMECAST_REPORT_CODES.get(button_id)
                    return f"普通报告 0x{code:02X}" if code is not None else "ATVV 语音控制（非普通报告）"
                return remote_layout.hid_usage_display(button_id)
            if role == self.ActionTextRole:
                return settings_ui.format_action_text(self._action_text[button_id])
            if role == self.DoubleClickTextRole:
                return settings_ui.format_action_text(self._secondary_action_text[button_id][
                    key_mapping.ButtonTrigger.DOUBLE_CLICK.value
                ])
            if role == self.LongPressTextRole:
                return settings_ui.format_action_text(self._secondary_action_text[button_id][
                    key_mapping.ButtonTrigger.LONG_PRESS.value
                ])
            if role == self.IsMicRole:
                return button_id == "mic"
            if role == self.IsSelectedRole:
                return button_id == self._selected_button_id
            if role == self.XRole:
                return hotspot.x if hotspot else 0.0
            if role == self.YRole:
                return hotspot.y if hotspot else 0.0
            if role == self.WidthRole:
                return hotspot.width if hotspot else 0.0
            if role == self.HeightRole:
                return hotspot.height if hotspot else 0.0
            if role == self.IsVoiceRole:
                return bool(hotspot and hotspot.is_voice)
            if role == self.SingleNoteRole:
                return self._display_notes[button_id][
                    key_mapping.ButtonTrigger.SINGLE_CLICK.value
                ]
            if role == self.DoubleNoteRole:
                return self._display_notes[button_id][
                    key_mapping.ButtonTrigger.DOUBLE_CLICK.value
                ]
            if role == self.LongNoteRole:
                return self._display_notes[button_id][
                    key_mapping.ButtonTrigger.LONG_PRESS.value
                ]
            return None

        def load_display_map(
            self,
            display_map: Dict[str, str],
            secondary_display_map: Optional[Dict[str, Dict[str, str]]] = None,
            display_note_map: Optional[Dict[str, Dict[str, str]]] = None,
            text_content_map: Optional[Dict[str, Dict[str, str]]] = None,
            program_path_map: Optional[Dict[str, Dict[str, str]]] = None,
            text_input_mode_map: Optional[Dict[str, Dict[str, str]]] = None,
        ) -> None:
            """Apply persisted values without rebuilding QML delegates.

            The row identity/order never changes. Emitting only the roles
            whose text changed keeps cards, photo hotspots, selected state,
            and connector canvases alive across a save/reload.
            """

            for row, button_id in enumerate(self._button_ids):
                changed_roles = []
                self._text_content[button_id] = dict((text_content_map or {}).get(button_id, {}))
                self._text_input_modes[button_id] = dict((text_input_mode_map or {}).get(button_id, {}))
                self._program_paths[button_id] = dict((program_path_map or {}).get(button_id, {}))
                primary_text = display_map.get(button_id, "")
                if primary_text != self._action_text[button_id]:
                    self._action_text[button_id] = primary_text
                    changed_roles.append(self.ActionTextRole)
                trigger_map = (secondary_display_map or {}).get(button_id, {})
                next_secondary = {
                    key_mapping.ButtonTrigger.DOUBLE_CLICK.value: trigger_map.get(
                        key_mapping.ButtonTrigger.DOUBLE_CLICK.value,
                        settings_ui.SECONDARY_UNCONFIGURED_DISPLAY,
                    ),
                    key_mapping.ButtonTrigger.LONG_PRESS.value: trigger_map.get(
                        key_mapping.ButtonTrigger.LONG_PRESS.value,
                        settings_ui.SECONDARY_UNCONFIGURED_DISPLAY,
                    ),
                }
                current_secondary = self._secondary_action_text[button_id]
                if (
                    next_secondary[key_mapping.ButtonTrigger.DOUBLE_CLICK.value]
                    != current_secondary[key_mapping.ButtonTrigger.DOUBLE_CLICK.value]
                ):
                    changed_roles.append(self.DoubleClickTextRole)
                if (
                    next_secondary[key_mapping.ButtonTrigger.LONG_PRESS.value]
                    != current_secondary[key_mapping.ButtonTrigger.LONG_PRESS.value]
                ):
                    changed_roles.append(self.LongPressTextRole)
                self._secondary_action_text[button_id] = next_secondary
                raw_notes = (display_note_map or {}).get(button_id, {})
                next_notes = {
                    key_mapping.ButtonTrigger.SINGLE_CLICK.value: str(
                        raw_notes.get(
                            key_mapping.ButtonTrigger.SINGLE_CLICK.value, ""
                        )
                    ),
                    key_mapping.ButtonTrigger.DOUBLE_CLICK.value: str(
                        raw_notes.get(
                            key_mapping.ButtonTrigger.DOUBLE_CLICK.value, ""
                        )
                    ),
                    key_mapping.ButtonTrigger.LONG_PRESS.value: str(
                        raw_notes.get(
                            key_mapping.ButtonTrigger.LONG_PRESS.value, ""
                        )
                    ),
                }
                current_notes = self._display_notes[button_id]
                note_roles = {
                    key_mapping.ButtonTrigger.SINGLE_CLICK.value: self.SingleNoteRole,
                    key_mapping.ButtonTrigger.DOUBLE_CLICK.value: self.DoubleNoteRole,
                    key_mapping.ButtonTrigger.LONG_PRESS.value: self.LongNoteRole,
                }
                for trigger, role in note_roles.items():
                    if next_notes[trigger] != current_notes[trigger]:
                        changed_roles.append(role)
                self._display_notes[button_id] = next_notes
                if changed_roles:
                    model_index = self.index(row, 0)
                    self.dataChanged.emit(model_index, model_index, changed_roles)

        def to_display_map(self) -> Dict[str, str]:
            """Inverse of load_display_map() for build_save_model()."""

            return dict(self._action_text)

        def to_secondary_display_map(self) -> Dict[str, Dict[str, str]]:
            return {
                button_id: {
                    trigger: (
                        ""
                        if text == settings_ui.SECONDARY_UNCONFIGURED_DISPLAY
                        else text
                    )
                    for trigger, text in trigger_map.items()
                }
                for button_id, trigger_map in self._secondary_action_text.items()
            }

        def to_display_note_map(self) -> Dict[str, Dict[str, str]]:
            return {
                button_id: {
                    trigger: note.strip()
                    for trigger, note in trigger_map.items()
                    if note.strip()
                }
                for button_id, trigger_map in self._display_notes.items()
                if any(note.strip() for note in trigger_map.values())
            }

        def to_program_path_map(self) -> Dict[str, Dict[str, str]]:
            return {button: dict(paths) for button, paths in self._program_paths.items()}

        @Slot(int, str, result=str)
        def programPathAt(self, row: int, trigger: str) -> str:
            if not 0 <= row < len(self._button_ids):
                return ""
            return self._program_paths[self._button_ids[row]].get(trigger, "")

        @Slot(int, str, str)
        def setProgramPathAt(self, row: int, trigger: str, path: str) -> None:
            if not 0 <= row < len(self._button_ids):
                return
            if trigger not in {item.value for item in key_mapping.ButtonTrigger}:
                return
            paths = self._program_paths[self._button_ids[row]]
            if paths.get(trigger, "") == path:
                return
            paths[trigger] = path
            self.mappingEdited.emit()

        def to_text_content_map(self) -> Dict[str, Dict[str, str]]:
            return {button: dict(contents) for button, contents in self._text_content.items()}

        def to_text_input_mode_map(self) -> Dict[str, Dict[str, str]]:
            return {button: dict(modes) for button, modes in self._text_input_modes.items()}

        @Slot(int, str, result=str)
        def textInputModeAt(self, row: int, trigger: str) -> str:
            if not 0 <= row < len(self._button_ids):
                return "typing"
            return self._text_input_modes[self._button_ids[row]].get(trigger, "typing")

        @Slot(int, str, result=str)
        def textContentAt(self, row: int, trigger: str) -> str:
            if not 0 <= row < len(self._button_ids):
                return ""
            return self._text_content[self._button_ids[row]].get(trigger, "")

        @Slot(int, str, str)
        @Slot(int, str, str, str)
        def setTextContentAt(self, row: int, trigger: str, content: str, mode: Optional[str] = None) -> None:
            if not 0 <= row < len(self._button_ids):
                return
            if trigger not in {item.value for item in key_mapping.ButtonTrigger}:
                return
            contents = self._text_content[self._button_ids[row]]
            modes = self._text_input_modes[self._button_ids[row]]
            mode_changed = mode is not None and modes.get(trigger, "") != mode
            if contents.get(trigger, "") == content and not mode_changed:
                return
            if content:
                contents[trigger] = content
            else:
                contents.pop(trigger, None)
            if mode_changed:
                if mode:
                    modes[trigger] = mode
                else:
                    modes.pop(trigger, None)
            self.mappingEdited.emit()

        def index_of(self, button_id: str) -> int:
            try:
                return self._button_ids.index(button_id)
            except ValueError:
                return -1

        @Slot(str, result=int)
        def indexOfButton(self, button_id: str) -> int:
            return self.index_of(button_id)

        @Slot(int, str)
        def setActionTextAt(self, row: int, text: str) -> None:
            if not (0 <= row < len(self._button_ids)):
                return
            button_id = self._button_ids[row]
            original = self._action_text[button_id]
            if settings_ui.action_text_matches_original(text, original):
                return
            text = settings_ui.normalize_action_text(text)
            if text == self._action_text[button_id]:
                return
            self._action_text[button_id] = text
            model_index = self.index(row, 0)
            self.dataChanged.emit(model_index, model_index, [self.ActionTextRole])
            self.actionEdited.emit(button_id, text)
            self.mappingEdited.emit()

        @Slot(int, str, str)
        def setSecondaryActionTextAt(self, row: int, trigger: str, text: str) -> None:
            if not (0 <= row < len(self._button_ids)):
                return
            if trigger not in {
                key_mapping.ButtonTrigger.DOUBLE_CLICK.value,
                key_mapping.ButtonTrigger.LONG_PRESS.value,
            }:
                return
            button_id = self._button_ids[row]
            original = self._secondary_action_text[button_id][trigger]
            if settings_ui.action_text_matches_original(text, original):
                return
            text = settings_ui.normalize_action_text(text)
            if text == self._secondary_action_text[button_id][trigger]:
                return
            self._secondary_action_text[button_id][trigger] = text
            model_index = self.index(row, 0)
            role = (
                self.DoubleClickTextRole
                if trigger == key_mapping.ButtonTrigger.DOUBLE_CLICK.value
                else self.LongPressTextRole
            )
            self.dataChanged.emit(model_index, model_index, [role])
            self.mappingEdited.emit()

        @Slot(int, str, str)
        def setDisplayNoteAt(self, row: int, trigger: str, text: str) -> None:
            if not (0 <= row < len(self._button_ids)):
                return
            valid_roles = {
                key_mapping.ButtonTrigger.SINGLE_CLICK.value: self.SingleNoteRole,
                key_mapping.ButtonTrigger.DOUBLE_CLICK.value: self.DoubleNoteRole,
                key_mapping.ButtonTrigger.LONG_PRESS.value: self.LongNoteRole,
            }
            if trigger not in valid_roles:
                return
            button_id = self._button_ids[row]
            clean_text = str(text).strip()
            if clean_text == self._display_notes[button_id][trigger]:
                return
            self._display_notes[button_id][trigger] = clean_text
            model_index = self.index(row, 0)
            self.dataChanged.emit(
                model_index, model_index, [valid_roles[trigger]]
            )
            self.mappingEdited.emit()

        def set_selected_button(self, button_id: str) -> None:
            if button_id == self._selected_button_id or button_id not in self._action_text:
                return
            old_row = self.index_of(self._selected_button_id)
            self._selected_button_id = button_id
            new_row = self.index_of(button_id)
            for row in (old_row, new_row):
                if row >= 0:
                    model_index = self.index(row, 0)
                    self.dataChanged.emit(model_index, model_index, [self.IsSelectedRole])

        def selected_button_id(self) -> str:
            return self._selected_button_id

    class SettingsController(QObject):
        """QML-facing adapter over settings_ui.py's pure functions plus
        config.py/audio_output.py/bridge_launcher.py/logging_setup.py/
        shell_targets.py - every slot below is a thin wrapper that performs
        no validation or business logic of its own.
        """

        mappingPresetsChanged = Signal()
        hotkeyTextChanged = Signal()
        holdVoiceHotkeyTextChanged = Signal()
        endpointOptionsChanged = Signal()
        recommendedEndpointIndexChanged = Signal()
        selectedEndpointIndexChanged = Signal()
        outputEndpointPersisted = Signal()
        bridgeRunningChanged = Signal()
        bridgeConnectedChanged = Signal()
        bridgeConnectionStateChanged = Signal()
        bridgeInputStateChanged = Signal()
        deviceButtonStateChanged = Signal()
        deviceMicTestChanged = Signal()
        remoteBatteryChanged = Signal()
        voiceRuntimeStatusChanged = Signal()
        localVoiceFeedback = Signal("QVariantMap")
        bridgeLaunchPhaseChanged = Signal()
        bridgeLaunchElapsedSecondsChanged = Signal()
        bridgeRestartRecommendedChanged = Signal()
        outputEndpointRestartRequiredChanged = Signal()
        bridgeReconnectAvailableChanged = Signal()
        bridgeReconnectBusyChanged = Signal()
        desktopBehaviorChanged = Signal()
        trayStateChanged = Signal()
        maintenanceExitRequested = Signal()
        windowRestoreRequested = Signal()
        applicationExitReady = Signal()
        applicationExitFailed = Signal(str)
        windowHideReady = Signal()
        windowHideFailed = Signal(str)
        launchStatusTextChanged = Signal()
        statusMessageChanged = Signal()
        errorMessageChanged = Signal()
        settingsDirtyChanged = Signal()
        mappingDirtyChanged = Signal()
        settingsSaveBusyChanged = Signal()
        mappingAutoSaveRetryAvailableChanged = Signal()
        activePageIndexChanged = Signal()
        tutorialUnreadChanged = Signal()
        feedbackPageIndexChanged = Signal()
        currentPageFeedbackChanged = Signal()
        selectedButtonIdChanged = Signal()
        selectedDeviceIndexChanged = Signal()
        selectedDeviceChanged = Signal()
        remoteSelectionChanged = Signal()
        xiaomiButtonDriverChanged = Signal()
        _xiaomiButtonDriverFinished = Signal(object)
        _remoteDevicesReady = Signal(object)
        _deviceBluetoothReady = Signal(object)
        _remoteSwitchReady = Signal(object)
        _chromecastSetupReady = Signal(object)
        selectedVoiceProgramIndexChanged = Signal()
        voiceProgramOptionsChanged = Signal()
        workBuddyNativeVoiceChanged = Signal()
        doubaoChatVoiceChanged = Signal()
        codexNativeVoiceChanged = Signal()
        voiceProgramCustomPathChanged = Signal()
        voiceProgramLaunchOnBridgeStartChanged = Signal()
        voiceProgramLaunchElevatedChanged = Signal()
        voiceProgramSettingsDirtyChanged = Signal()
        voiceProgramStatusTextChanged = Signal()
        voiceProgramStatusCodeChanged = Signal()
        voiceProgramVersionChanged = Signal()
        voiceProgramElevationStatusChanged = Signal()
        voiceHotkeyBusyChanged = Signal()
        voiceHotkeySaveStateChanged = Signal()
        voiceHotkeySourceChanged = Signal()
        voiceMappingReadyChanged = Signal()
        localVoiceChanged = Signal()
        modelTestFinished = Signal(str, str)
        localDownloadUpdate = Signal(int)
        _modelMoveFinished = Signal(object)
        _localRemovalFinished = Signal(str, bool)
        endpointPreflightBusyChanged = Signal()
        hidHelperStateChanged = Signal()
        hidHelperRepairBusyChanged = Signal()
        keyDetectionActiveChanged = Signal()
        keyDetectionTextChanged = Signal()
        hotkeyCaptureActiveChanged = Signal()
        inputOperationChanged = Signal()
        _rawKeyDetected = Signal(str, str)
        _hidTapDetectionStatus = Signal(str, str)
        hotkeyCaptured = Signal(str)
        hotkeyCaptureError = Signal(str)
        inputCleanupReady = Signal()
        inputCleanupFailed = Signal(str)
        saveSettingsAndExitFinished = Signal(bool)
        applicationUpdateChanged = Signal()
        applicationUpdateDialogRequested = Signal()
        applicationUpdateNotificationRequested = Signal(str)
        logExportBusyChanged = Signal()
        _logExportReady = Signal(object)
        _hotkeyCaptureResult = Signal(object)
        _hotkeyCaptureFailed = Signal(object)
        _endpointOptionsRefreshReady = Signal(object)
        _voiceProgramStatusRefreshReady = Signal(object)
        _voiceCatalogChanged = Signal(object)
        _voiceProgramOptionsRefreshReady = Signal(object)
        _voiceHotkeyTaskReady = Signal(object)
        _voiceProgramLaunchReady = Signal(object)
        _endpointPreflightReady = Signal(object)
        _hidHelperRepairReady = Signal(object)
        _hidHelperRemovalReady = Signal(object)
        _inputOperationReady = Signal(object)
        _applicationExitStopReady = Signal(object)
        _bridgeRestartStopReady = Signal(object)
        _applicationUpdateCheckReady = Signal(object)
        _applicationUpdateDownloadReady = Signal(object)
        _applicationUpdateProgressReady = Signal(object)
        _idleDownloadReady = Signal(bool)
        standaloneRemovalRequested = Signal()

        _TRIGGER_MODE_ORDER = (key_mapping.VoiceTriggerMode.HOLD,)
        _DEVICE_ORDER = (device_catalog.RC003_ID, device_catalog.CHROMECAST_ID)
        _DEVICE_PAGE_INDEX = 0
        _BUTTONS_PAGE_INDEX = 1
        _VOICE_PAGE_INDEX = 2
        _SUPPORT_PAGE_INDEX = 3
        _DESKTOP_BEHAVIOR_PAGE_INDEX = _DEVICE_PAGE_INDEX
        _KEY_DETECTION_TIMEOUT_SECONDS = key_detection_bridge.STALE_AFTER_SECONDS
        _KEY_DETECTION_USAGE_TO_BUTTON = {
            usage: button_id
            for usage, button_id in frida_compat.TAP_USAGE_TO_BUTTON.items()
            if button_id in remote_layout.BUTTON_DISPLAY_NAMES
        }

        def __init__(
            self,
            model: "ButtonMappingModel",
            parent=None,
            *,
            start_hidden: bool = False,
            start_bridge: bool = False,
            background_task_runner: Optional[
                Callable[[Callable[[], None], str], None]
            ] = None,
        ) -> None:
            super().__init__(parent)
            self._model = model
            self._available_mapping_app_labels: Optional[set[str]] = None
            self._background_task_runner = background_task_runner
            self._background_shutdown_event = threading.Event()
            self._wetype_hotkey_refresh_cancel = None
            self._background_threads: set[threading.Thread] = set()
            # Tests inject a same-thread runner, so emitting a result may
            # synchronously submit the next serialized hotkey step while this
            # guard is held. Production signals are queued across threads.
            self._background_threads_lock = threading.RLock()
            settings_diagnostics.initialize(self)
            settings_updates.connect_signals(self)
            settings_capture.initialize_worker(self)
            self._hid_helper_repair_busy = False
            self._config_root = config.config_root()
            self._single = standalone_windows.current_session()
            self._config, self._bindings, self._configuration_issues = (
                config.load_window_settings(self._config_root)
            )
            self._model_testing = ""
            self._model_tests = {}
            settings_voice.initialize_local_voice(self)
            self._local_components.select(model_voice.preferences(self._config)["speech"])
            self._voice_catalogs = tuple(
                voice_compatibility.store_for(self._config_root, scope)
                for scope in voice_compatibility.Scope
            )
            application_update.cleanup_obsolete_update_downloads(
                self._config_root / "updates",
                __version__,
            )
            settings_helper.initialize(self)
            settings_configuration.describe_load_issues(self)
            settings_devices.initialize(self)
            settings_helper.initialize_prompt(self)
            self._start_hidden = bool(start_hidden) and not self.configurationReadOnly
            self._start_bridge_requested = bool(start_bridge)
            self._launch_bridge_on_app_start = bool(
                self._config.get("launch_bridge_on_app_start", False)
            ) and not dev_session.is_isolated()
            self._diagnostic_trace_enabled = bool(
                self._config.get("diagnostic_trace_enabled", False)
            )
            settings_desktop.initialize_desktop(self)
            self._removed_voice_bindings = config.normalize_voice_product_boundary(
                self._config,
                self._bindings,
            )
            settings_voice.initialize_provider(self)
            settings_voice_hotkeys.initialize(self)
            self._voiceProgramLaunchReady.connect(self._on_voice_program_launch_ready)
            settings_audio.initialize_preflight(self)
            settings_service.initialize(self)
            settings_desktop.initialize_feedback(self)
            removed_windows_dictation = bool(
                self._config.get(config.RUNTIME_REMOVED_WINDOWS_DICTATION_KEY)
            )
            settings_updates.initialize(self)
            settings_configuration.initialize_revision(self)
            settings_mapping.initialize(self)
            self._active_page_index = self._DEVICE_PAGE_INDEX
            self._feedback_page_index = self._DEVICE_PAGE_INDEX
            self._selected_button_id = "ok"
            settings_devices.initialize_selection(self)
            settings_capture.initialize(self)

            settings_audio.initialize_endpoints(self)
            self._load_bindings_into_model()
            self._model.mappingEdited.connect(self._on_mapping_edited)
            self._model.set_selected_button(self._selected_button_id)
            if not self.localVoiceSelected:
                self._request_endpoint_options_refresh()
                self._request_voice_program_status_refresh()
            if removed_windows_dictation and not self.localVoiceSelected:
                self._set_status_message(
                    "Windows 语音输入入口已取消，请在语音页重新选择实际使用的语音程序。",
                    self._VOICE_PAGE_INDEX,
                )
            if self._removed_voice_bindings:
                affected = "、".join(
                    remote_layout.BUTTON_DISPLAY_NAMES.get(button_id, button_id)
                    for button_id in sorted(self._removed_voice_bindings)
                )
                self._set_status_message(
                    f"旧语音配置已停用（{affected}）。请重新选择动作；完成后会自动保存；"
                    "停用前不会执行该按钮的单击、双击或长按动作。",
                    self._BUTTONS_PAGE_INDEX,
                )

        # -- internal helpers -------------------------------------------------

        def _start_background_task(
            self, target: Callable[[], None], name: str
        ) -> None:
            return settings_desktop.start_background_task(self, target, name)

        def _emit_background_result(self, signal, payload: object) -> bool:
            return settings_desktop.emit_background_result(self, signal, payload)

        def _record_input_worker_result(
            self, token: int, action: str, result: object
        ) -> None:
            return settings_desktop.record_input_worker_result(self, token, action, result)

        def _take_input_worker_result(self):
            return settings_desktop.take_input_worker_result(self)

        def _clear_input_worker_result(self, token: int, action: str) -> None:
            return settings_desktop.clear_input_worker_result(self, token, action)

        def shutdownBackgroundTasks(self) -> bool:
            return settings_desktop.shutdown_background_tasks(
                self,
                _SETTINGS_BACKGROUND_JOIN_TIMEOUT_SECONDS,
            )

        def shutdownForProcessExit(self) -> bool:
            return settings_desktop.shutdown_for_process_exit(self)

        def _endpoint_options_payload(self, config_snapshot: dict) -> dict:
            return settings_audio.endpoint_options_payload(config_snapshot)

        def _apply_endpoint_options_payload(self, payload: dict) -> None:
            return settings_audio.apply_endpoint_options_payload(self, payload)

        def _request_endpoint_options_refresh(self) -> None:
            return settings_audio.request_endpoint_options_refresh(self)

        def _on_endpoint_options_refresh_ready(self, result: object) -> None:
            return settings_audio.on_endpoint_options_refresh_ready(self, result)

        def _load_bindings_into_model(self) -> None:
            return settings_mapping.load_bindings_into_model(self)

        def _selected_device_id(self) -> str:
            return settings_devices.selected_device_id(self)

        def _remote_selection(self) -> dict:
            from . import remote_selection
            return remote_selection.normalize(self._config.get(remote_selection.KEY))

        @Property(str, notify=remoteSelectionChanged)
        def activeRemoteKey(self) -> str:
            return self._remote_selection()["active"]

        @Property(str, notify=remoteSelectionChanged)
        def activeRemoteLabel(self) -> str:
            return settings_devices.active_remote_label(self)

        @Property(str, notify=remoteSelectionChanged)
        def activeRemoteProfile(self) -> str:
            from . import remote_selection
            return remote_selection.active_profile(self._config)

        @Property(bool, notify=remoteSelectionChanged)
        def activeRemoteReady(self) -> bool:
            from . import remote_selection
            return remote_selection.runtime_ready(self.activeRemoteProfile)

        @Property(bool, notify=xiaomiButtonDriverChanged)
        def xiaomiEnhancedKeys(self) -> bool:
            return bool(self._driver_binding_key == self.activeRemoteKey
                        and self._xiaomi_driver_binding and self._xiaomi_driver_binding.enhanced)

        @Property(bool, notify=xiaomiButtonDriverChanged)
        def xiaomiButtonDriverAvailable(self) -> bool:
            return settings_devices.xiaomi_button_driver_available(self)

        @Property(bool, notify=xiaomiButtonDriverChanged)
        def xiaomiButtonDriverBusy(self) -> bool:
            return self._xiaomi_driver_busy

        @Property(bool, notify=xiaomiButtonDriverChanged)
        def chromecastEnhancedKeysOption(self) -> bool:
            return self._chromecast_driver_selected()

        @Property(bool, notify=xiaomiButtonDriverChanged)
        def chromecastBackupPackageInstalled(self) -> bool:
            return bool(self._driver_binding_key == self.activeRemoteKey
                        and self._chromecast_backup_package_installed)

        def _chromecast_driver_selected(self) -> bool:
            return settings_devices.chromecast_driver_selected(self)

        def _button_driver_page_index(self) -> int:
            return self._SUPPORT_PAGE_INDEX if self._chromecast_driver_selected() else self._BUTTONS_PAGE_INDEX

        @Slot()
        def refreshXiaomiButtonDriver(self) -> None:
            return settings_devices.refresh_xiaomi_button_driver(self)

        @Slot(bool)
        def setXiaomiEnhancedKeys(self, enabled: bool) -> None:
            return settings_devices.set_xiaomi_enhanced_keys(self, enabled)

        def _on_xiaomi_button_driver_finished(self, payload):
            return settings_devices.on_xiaomi_button_driver_finished(self, payload)

        @Property(str, notify=remoteSelectionChanged)
        def activeRemotePairingState(self) -> str:
            return settings_devices.active_remote_pairing_state(self)

        @Property(str, notify=remoteSelectionChanged)
        def activeRemoteBluetoothState(self) -> str:
            return settings_devices.active_remote_bluetooth_state(self)

        @Slot()
        def refreshDeviceBluetoothState(self) -> None:
            return settings_devices.refresh_device_bluetooth_state(self)

        def _on_device_bluetooth_ready(self, payload: object) -> None:
            return settings_devices.on_device_bluetooth_ready(self, payload)

        @Property(bool, notify=bridgeLaunchPhaseChanged)
        def deviceRemoteConnectionFailed(self) -> bool:
            return self._has_explicit_launch_result and self._bridge_launch_phase == "failed"

        @Property(str, notify=deviceButtonStateChanged)
        def deviceButtonReceiptState(self) -> str:
            return settings_devices.device_button_receipt_state(self)

        @Property(bool, notify=deviceButtonStateChanged)
        def deviceButtonRetryAvailable(self) -> bool:
            return settings_devices.device_button_retry_available(self)

        @Slot()
        def retryDeviceButtonReception(self) -> None:
            return settings_devices.retry_device_button_reception(self)

        @Property(bool, notify=deviceMicTestChanged)
        def deviceMicTestRunning(self) -> bool:
            return self._device_mic_request is not None

        @Property(bool, notify=deviceMicTestChanged)
        def deviceMicTestPassed(self) -> bool:
            return self._device_mic_passed and self._bridge_connected

        @Slot()
        def startDeviceMicTest(self) -> None:
            return settings_devices.start_device_mic_test(self)

        @Slot()
        def stopDeviceMicTest(self) -> None:
            return settings_devices.stop_device_mic_test(self)

        def _reset_device_mic_test(self) -> None:
            return settings_devices.reset_device_mic_test(self)

        @Slot()
        def pollDeviceMicTest(self) -> None:
            return settings_devices.poll_device_mic_test(self)

        @Property(str, notify=remoteSelectionChanged)
        def chromecastSetupError(self) -> str:
            return self._chromecast_setup_error

        @Property(str, notify=bridgeInputStateChanged)
        def chromecastReceiverFailureText(self) -> str:
            from .chromecast_client import message
            return message(self._raw_input_state.removeprefix("chromecast_"))

        @Property(str, notify=remoteSelectionChanged)
        def currentRemoteModelName(self) -> str:
            return device_catalog.profile_for(self._selected_device_id()).display_name

        @Property(bool, notify=localVoiceChanged)
        def modelDisplayOnly(self) -> bool:
            return model_voice.preferences(self._config)["display"]

        @Property("QVariantMap", notify=localVoiceChanged)
        def modelOptions(self):
            options = model_voice.view(self._config, self._model_testing, self._model_tests)
            options["speech"].update(self._local_components.view())
            options["polish"].update(self._local_components.polish.view())
            return options

        @Slot(str, str, result=bool)
        def editModel(self, field, value):
            return settings_voice.edit_model(self, field, value)

        @Slot(str, str, str, str, bool, result=bool)
        def configureModelService(self, key, url, model, token, remove):
            return settings_voice.configure_service(self, key, url, model, token, remove)

        @Slot(str)
        def testModelService(self, key):
            settings_voice.test_service(self, key)

        @Slot(str, str)
        def _on_model_test_finished(self, key, message):
            if key == self._model_testing:
                self._model_testing = ""
                self._model_tests[key] = message
                self.localVoiceChanged.emit()

        @Slot(bool)
        def setModelDisplayOnly(self, display):
            settings_voice.save_model(self, {**model_voice.preferences(self._config), "display": display})

        @Property(str, notify=localVoiceChanged)
        def modelPrivacy(self):
            return model_voice.privacy(model_voice.preferences(self._config))

        @Property(bool, notify=localVoiceChanged)
        def localVoiceSelected(self) -> bool:
            return voice_route.uses_local(self._config)

        @Property(bool, notify=localVoiceChanged)
        def localVoiceReady(self) -> bool:
            opts = model_voice.preferences(self._config)
            if opts["enabled"] and opts["polish"] == model_voice.LOCAL_POLISH:
                if not self._local_components.polish.ready:
                    return False
            return not model_voice.missing_service(opts) and (
                opts["speech"] in model_voice.CLOUD or self._local_components.ready)

        @Property(bool, notify=localVoiceChanged)
        def speechInstalled(self):
            return self._local_components.ready

        @Property(int, notify=localVoiceChanged)
        def localVoiceProgress(self) -> int:
            return self._local_components.active.progress

        @Property(bool, notify=localVoiceChanged)
        def localVoiceRemoving(self) -> bool:
            active = self._local_components.active
            return active.removing or active.moving

        @Slot(bool, str)
        def changeModelFolder(self, polish, url):
            settings_voice.change_model_folder(self, polish, url)

        @Slot(object)
        def _on_model_move_finished(self, result):
            settings_voice.on_model_move_finished(self, result)

        @Property(str, notify=localVoiceChanged)
        def localVoiceStorage(self) -> str:
            return self._local_components.storage

        @Slot()
        @Slot(bool)
        def openLocalVoiceFolder(self, polish=False) -> None:
            return settings_voice.open_local_voice_folder(self, polish)

        def _can_remove_local_voice(self, polish=False) -> bool:
            return settings_voice.can_remove_local_voice(self, polish)

        @Slot(result=str)
        @Slot(bool, result=str)
        def prepareLocalVoiceRemoval(self, polish=False) -> str:
            return settings_voice.prepare_local_voice_removal(self, polish)

        @Slot()
        @Slot(bool)
        def cancelLocalVoiceRemoval(self, polish=False) -> None:
            settings_voice._components(self, polish).cancel_removal()

        @Slot()
        @Slot(bool)
        def removeLocalVoice(self, polish=False) -> None:
            return settings_voice.remove_local_voice(self, polish)

        @Slot(str, bool)
        def _on_local_removal_finished(self, error: str, deferred: bool = False) -> None:
            return settings_voice.on_local_removal_finished(self, error, deferred)

        @Slot(bool)
        def selectLocalVoice(self, enabled: bool) -> None:
            return settings_voice.select_local_voice(self, enabled)

        @Slot()
        @Slot(bool)
        def downloadLocalVoice(self, polish=False) -> None:
            return settings_voice.download_local_voice(self, polish)

        @Slot(int)
        def _on_local_download_update(self, value: int) -> None:
            return settings_voice.on_local_download_update(self, value)

        @Slot(result="QVariantMap")
        def voiceBubbleArea(self):
            return settings_voice.voice_bubble_area()

        @Slot(str, result=bool)
        def copyVoiceResult(self, text):
            return settings_voice.copy_voice_result(text)

        @Property(str, notify=voiceRuntimeStatusChanged)
        def localVoiceStatus(self) -> str:
            return self._local_components.status(self._voice_runtime_provider, self._voice_runtime_state, self._config)

        @Property(int, notify=remoteSelectionChanged)
        def remoteRecordingModeIndex(self) -> int:
            return 1 if self._config.get("remote_recording_mode", "hold") == "toggle" else 0

        @Property(str, notify=remoteSelectionChanged)
        def remoteRecordingModeText(self) -> str:
            return "开关型" if self.remoteRecordingModeIndex else "按住型"

        @Property(bool, notify=workBuddyNativeVoiceChanged)
        def workBuddyNativeVoiceEnabled(self) -> bool:
            return self._config.get(workbuddy_voice.ENABLED_SETTING) is True

        @Slot(bool)
        def setWorkBuddyNativeVoiceEnabled(self, enabled: bool) -> None:
            return settings_voice.set_work_buddy_native_voice_enabled(self, enabled)

        @Property(bool, notify=doubaoChatVoiceChanged)
        def doubaoChatVoiceEnabled(self) -> bool:
            return self._config.get(app_voice_controls.DOUBAO.enabled_setting) is True

        @Slot(bool)
        def setDoubaoChatVoiceEnabled(self, enabled: bool) -> None:
            return settings_voice.set_doubao_chat_voice_enabled(self, enabled)

        @Property(bool, notify=codexNativeVoiceChanged)
        def codexNativeVoiceEnabled(self) -> bool:
            return self._config.get(app_voice_controls.CODEX.enabled_setting) is True

        @Slot(bool)
        def setCodexNativeVoiceEnabled(self, enabled: bool) -> None:
            return settings_voice.set_codex_native_voice_enabled(self, enabled)

        def _set_application_voice_enabled(self, key, enabled, label):
            return settings_voice.set_application_voice_enabled(self, key, enabled, label)

        @Property(int, notify=remoteSelectionChanged)
        def remoteRecordingLimitIndex(self) -> int:
            from .chromecast_voice import LIMITS, DEFAULT_LIMIT
            return LIMITS.index(self._config.get("remote_recording_limit_seconds", DEFAULT_LIMIT))

        @Property("QStringList", notify=remoteSelectionChanged)
        def remoteRecordingLimitOptions(self) -> list:
            from .chromecast_voice import LIMITS
            return [f"{seconds // 60} 分钟" for seconds in LIMITS]

        @Slot(int, int)
        def setRemoteRecordingPreferences(self, mode_index: int, limit_index: int) -> None:
            return settings_voice.set_remote_recording_preferences(self, mode_index, limit_index)

        @Property(bool, notify=remoteSelectionChanged)
        def remoteSelectionBusy(self) -> bool:
            return self._remote_selection_busy

        @Property(str, notify=remoteSelectionChanged)
        def remoteSelectionMessage(self) -> str:
            return self._remote_selection_message

        @Property("QVariantList", notify=remoteSelectionChanged)
        def remoteDeviceChoices(self) -> list:
            return settings_devices.remote_device_choices(self)

        @Property(bool, notify=remoteSelectionChanged)
        def remoteDevicesRefreshing(self) -> bool:
            return self._remote_scan_busy

        @Slot()
        def refreshRemoteDevices(self) -> None:
            return settings_devices.refresh_remote_devices(self)

        def _on_remote_devices_ready(self, payload: object) -> None:
            return settings_devices.on_remote_devices_ready(self, payload)

        def _save_remote_selection(self, selection: dict, *, allow_legacy_binding=True,
                                   restore_unassigned=False) -> bool:
            return settings_devices.save_remote_selection(
                self,
                selection,
                allow_legacy_binding=allow_legacy_binding,
                restore_unassigned=restore_unassigned,
            )

        @Slot(str)
        def useRemoteDevice(self, key: str) -> None:
            self._use_remote_device(key)

        @Slot(str)
        def restoreLegacyRemoteSettings(self, key: str) -> None:
            return settings_devices.restore_legacy_remote_settings(self, key)

        def _use_remote_device(self, key: str, *, restore_unassigned=False) -> None:
            return settings_devices.use_remote_device(
                self,
                key,
                restore_unassigned=restore_unassigned,
            )

        def _change_active_remote(self, updated: dict, *, allow_legacy_binding=True,
                                  restore_unassigned=False) -> None:
            return settings_devices.change_active_remote(
                self,
                updated,
                allow_legacy_binding=allow_legacy_binding,
                restore_unassigned=restore_unassigned,
            )

        def _on_remote_switch_ready(self, payload: object) -> None:
            return settings_devices.on_remote_switch_ready(self, payload)

        def _prepare_chromecast_selection(self, was_running: bool) -> None:
            return settings_devices.prepare_chromecast_selection(self, was_running)

        def _on_chromecast_setup_ready(self, payload: object) -> None:
            return settings_devices.on_chromecast_setup_ready(self, payload)

        def _set_launch_status(self, text: str) -> None:
            return settings_service.set_launch_status(self, text)

        def _set_bridge_running(self, value: bool) -> None:
            return settings_service.set_bridge_running(self, value)

        def _set_bridge_connected(self, value: bool) -> None:
            return settings_service.set_bridge_connected(self, value)

        def _set_bridge_connection_state(self, value: str) -> None:
            return settings_service.set_bridge_connection_state(self, value)

        def _set_bridge_input_states(
            self,
            status: Optional[bridge_runtime_status.BridgeRuntimeStatus],
        ) -> None:
            return settings_service.set_bridge_input_states(self, status)

        @staticmethod
        def _runtime_status_requires_restart(
            status: bridge_runtime_status.BridgeRuntimeStatus,
        ) -> bool:
            return settings_service.runtime_status_requires_restart(status)

        def _set_bridge_restart_recommended(self, value: bool) -> None:
            return settings_service.set_bridge_restart_recommended(self, value)

        def _record_saved_output_change(self, saved_config: dict) -> None:
            return settings_audio.record_saved_output_change(self, saved_config)

        def _set_bridge_reconnect_available(self, value: bool) -> None:
            return settings_service.set_bridge_reconnect_available(self, value)

        def _set_bridge_reconnect_busy(self, value: bool) -> None:
            return settings_service.set_bridge_reconnect_busy(self, value)

        def _can_reconnect_bridge_now(
            self,
            status: Optional[bridge_runtime_status.BridgeRuntimeStatus],
        ) -> bool:
            return settings_service.can_reconnect_bridge_now(self, status)

        def _describe_runtime_status(
            self,
            status: bridge_runtime_status.BridgeRuntimeStatus,
        ) -> str:
            return settings_service.describe_runtime_status(self, status)

        def _update_bridge_restart_recommendation(
            self,
            status: Optional[bridge_runtime_status.BridgeRuntimeStatus],
            *,
            schedule_recovery: bool,
            status_missing_timed_out: bool = False,
        ) -> None:
            return settings_service.update_bridge_restart_recommendation(
                self,
                status,
                schedule_recovery=schedule_recovery,
                status_missing_timed_out=status_missing_timed_out,
            )

        def _persist_desktop_behavior(
            self, key: str, value: object, *, page_index: int = _DESKTOP_BEHAVIOR_PAGE_INDEX
        ) -> bool:
            return settings_desktop.persist_desktop_behavior(self, key, value, page_index=page_index)

        def _button_receiver_usable(self) -> bool:
            return settings_service.button_receiver_usable(self)

        def _tray_icon_state(self) -> str:
            return settings_desktop.tray_icon_state(self)

        def _tray_icon_source(self) -> str:
            return settings_desktop.tray_icon_source(self)

        def _tray_tooltip(self) -> str:
            return settings_desktop.tray_tooltip(self)

        def _set_bridge_launch_phase(self, value: str) -> None:
            return settings_service.set_bridge_launch_phase(self, value)

        def _sync_bridge_connection_status(self, running: bool) -> None:
            return settings_service.sync_bridge_connection_status(self, running)

        def _refresh_bridge_status(self) -> bool | None:
            return settings_service.refresh_bridge_status(self)

        def _set_page_feedback(
            self, page_index: int, *, status: Optional[str] = None, error: Optional[str] = None
        ) -> None:
            return settings_desktop.set_page_feedback(self, page_index, status=status, error=error)

        def _set_status_message(self, text: str, page_index: Optional[int] = None) -> None:
            return settings_desktop.set_status_message(self, text, page_index)

        def _set_error_message(self, text: str, page_index: Optional[int] = None) -> None:
            return settings_desktop.set_error_message(self, text, page_index)

        def _set_settings_dirty(self, value: bool) -> None:
            return settings_configuration.set_settings_dirty(self, value)

        def _set_mapping_dirty(self, value: bool) -> None:
            return settings_configuration.set_mapping_dirty(self, value)

        def _set_settings_save_busy(self, value: bool) -> None:
            return settings_configuration.set_settings_save_busy(self, value)

        def _set_mapping_auto_save_retry_available(self, value: bool) -> None:
            return settings_configuration.set_mapping_auto_save_retry_available(self, value)

        def _hid_helper_needs_repair(self) -> bool:
            return settings_helper.hid_helper_needs_repair(self)

        def _hid_helper_account_unsupported(self) -> bool:
            return settings_helper.hid_helper_account_unsupported(self)

        def _hid_helper_cleanup_pending(self) -> bool:
            return settings_helper.hid_helper_cleanup_pending(self)

        def _hid_helper_repair_available(self) -> bool:
            return settings_helper.hid_helper_repair_available(self)

        def _hid_helper_setup_required(self) -> bool:
            return settings_helper.hid_helper_setup_required(self)

        def _set_hid_helper_repair_busy(self, value: bool) -> None:
            return settings_helper.set_hid_helper_repair_busy(self, value)

        def _set_hid_helper_state(
            self, state: hid_elevation_windows.HidHelperState
        ) -> None:
            return settings_helper.set_hid_helper_state(self, state)

        def _bump_settings_revision(self) -> None:
            return settings_configuration.bump_settings_revision(self)

        def _mark_settings_dirty(self, page_index: int) -> None:
            return settings_configuration.mark_settings_dirty(self, page_index)

        def _mark_mapping_dirty(self) -> None:
            return settings_mapping.mark_mapping_dirty(self)

        def _queue_mapping_auto_save(self, delay_ms: int = 0) -> None:
            return settings_mapping.queue_mapping_auto_save(self, delay_ms)

        def _on_mapping_edited(self) -> None:
            return settings_mapping.on_mapping_edited(self)

        def _mapping_auto_save_temporarily_blocked(self) -> bool:
            return settings_mapping.mapping_auto_save_temporarily_blocked(self)

        def _mapping_save_status_suffix(self) -> str:
            return settings_mapping.mapping_save_status_suffix(self)

        def _has_unsaved_non_mapping_settings(self) -> bool:
            return settings_configuration.has_unsaved_non_mapping_settings(self)

        def _refresh_settings_dirty_state(self) -> None:
            return settings_configuration.refresh_settings_dirty_state(self)

        def _run_mapping_auto_save(self) -> None:
            return settings_mapping.run_mapping_auto_save(self)

        def _set_voice_program_settings_dirty(self, value: bool) -> None:
            return settings_voice.set_voice_program_settings_dirty(self, value)

        def _set_voice_hotkey_busy(self, value: bool) -> None:
            return settings_voice_hotkeys.set_voice_hotkey_busy(self, value)

        def _set_voice_hotkey_save_state(self, value: str) -> None:
            return settings_voice_hotkeys.set_voice_hotkey_save_state(self, value)

        def _request_endpoint_preflight(
            self,
            endpoint_name: str,
            endpoint_host_api: str,
            completion: Callable[[bool, str], None],
        ) -> bool:
            return settings_audio.request_endpoint_preflight(
                self,
                endpoint_name,
                endpoint_host_api,
                completion,
            )

        def _on_endpoint_preflight_ready(self, result: object) -> None:
            return settings_audio.on_endpoint_preflight_ready(self, result)

        def _submit_voice_hotkey_step(
            self,
            callback: Callable[[], object],
            completion: Callable[[bool, object], None],
            *,
            timeout_ms: int = _VOICE_HOTKEY_TASK_TIMEOUT_MS,
            cancel_event: Optional[threading.Event] = None,
            retain_on_timeout: bool = False,
            transaction: Optional[_VoiceHotkeyTransaction] = None,
        ) -> None:
            return settings_voice_hotkeys.submit_voice_hotkey_step(
                self,
                callback,
                completion,
                timeout_ms=timeout_ms,
                cancel_event=cancel_event,
                retain_on_timeout=retain_on_timeout,
                transaction=transaction,
            )

        def _on_voice_hotkey_task_ready(self, result: object) -> None:
            return settings_voice_hotkeys.on_voice_hotkey_task_ready(self, result)

        def _on_voice_hotkey_task_timeout(self) -> None:
            return settings_voice_hotkeys.on_voice_hotkey_task_timeout(self)

        def _finish_voice_hotkey_operation(self) -> None:
            return settings_voice_hotkeys.finish_voice_hotkey_operation(self)

        def _get_hotkey_capture_active(self) -> bool:
            return settings_capture.get_hotkey_capture_active(self)

        def _get_input_capture_in_use(self) -> bool:
            return settings_capture.get_input_capture_in_use(self)

        def _reset_qt_hotkey_capture_state(self) -> None:
            return settings_capture.reset_qt_hotkey_capture_state(self)

        def eventFilter(self, watched, event):  # noqa: N802 - Qt override
            return settings_capture.event_filter(self, watched, event)

        def _set_key_detection_active_state(self, value: bool) -> None:
            return settings_capture.set_key_detection_active_state(self, value)

        def _set_input_operation_state(self, kind: str, phase: str) -> None:
            return settings_capture.set_input_operation_state(self, kind, phase)

        def _stop_input_resources(
            self,
            kind: str,
            *,
            hotkey_capture=None,
            bridge_request=None,
            listener=None,
            tap=None,
        ) -> _InputStopResult:
            return settings_capture.stop_input_resources(
                kind,
                hotkey_capture=hotkey_capture,
                bridge_request=bridge_request,
                listener=listener,
                tap=tap,
            )

        def _start_hotkey_capture_worker(
            self,
            cancel_event: threading.Event,
            operation_token: int,
        ) -> _InputStartResult:
            return settings_capture.start_hotkey_capture_worker(self, cancel_event, operation_token)

        def _start_key_detection_worker(
            self,
            cancel_event: threading.Event,
            *,
            bridge_running: bool,
            physical_bindings: dict,
        ) -> _InputStartResult:
            return settings_capture.start_key_detection_worker(
                self,
                cancel_event,
                bridge_running=bridge_running,
                physical_bindings=physical_bindings,
            )

        def _begin_input_operation_start(
            self,
            kind: str,
            worker: Callable[[threading.Event, int], _InputStartResult],
        ) -> bool:
            return settings_capture.begin_input_operation_start(self, kind, worker)

        def _request_input_stop(
            self,
            *,
            kind: str = "",
            key_detection_success_message: str = "",
        ) -> bool:
            return settings_capture.request_input_stop(
                self,
                kind=kind,
                key_detection_success_message=key_detection_success_message,
            )

        def _on_input_operation_ready(self, payload: object) -> None:
            return settings_capture.on_input_operation_ready(self, payload)

        def _after_input_operation_change(self) -> None:
            return settings_capture.after_input_operation_change(self)

        @Slot()
        def cancelPendingWindowHide(self) -> None:
            return settings_capture.cancel_pending_window_hide(self)

        @Slot()
        def prepareForWindowHide(self) -> None:
            return settings_capture.prepare_for_window_hide(self)

        @Slot(result=bool)
        def stopInputCapture(self) -> bool:
            return settings_capture.stop_input_capture(self)

        def _voice_program_status_payload(
            self, settings: dict
        ) -> tuple[str, str, str, dict]:
            # Keep the existing quick status check at startup. Large voice
            # components are only read when the version row is needed.
            root = self._config_root if self._active_page_index == self._VOICE_PAGE_INDEX else None
            return settings_voice.voice_program_status_payload(settings, root)

        @Slot(object)
        def _on_voice_catalog_changed(self, scope: object) -> None:
            settings_voice.on_voice_catalog_changed(self, scope)

        def _refresh_voice_program_status(self) -> None:
            return settings_voice.refresh_voice_program_status(self)

        def _request_voice_program_status_refresh(self) -> None:
            return settings_voice.request_voice_program_status_refresh(self)

        def _on_voice_program_status_refresh_ready(self, result: object) -> None:
            return settings_voice.on_voice_program_status_refresh_ready(self, result)

        def _schedule_voice_program_status_refresh(self) -> None:
            return settings_voice.schedule_voice_program_status_refresh(self)

        def _request_voice_program_options_refresh(self) -> None:
            return settings_voice.request_voice_program_options_refresh(self)

        def _on_voice_program_options_refresh_ready(self, payload: object) -> None:
            return settings_voice.on_voice_program_options_refresh_ready(self, payload)

        def _replace_voice_program_settings(self, raw: object) -> None:
            return settings_voice.replace_voice_program_settings(self, raw)

        def _voice_settings_write_start_blocked(self) -> bool:
            return settings_voice.voice_settings_write_start_blocked(self)

        def _persist_voice_settings(
            self,
            *,
            hotkey_source: object = None,
            allow_empty_hotkey: bool = False,
        ) -> bool:
            return settings_voice.persist_voice_settings(
                self,
                hotkey_source=hotkey_source,
                allow_empty_hotkey=allow_empty_hotkey,
            )

        def _update_and_persist_voice_program(
            self,
            updated: dict,
            *,
            hotkey_source: object = None,
            allow_empty_hotkey: bool = False,
        ) -> bool:
            return settings_voice.update_and_persist_voice_program(
                self,
                updated,
                hotkey_source=hotkey_source,
                allow_empty_hotkey=allow_empty_hotkey,
            )

        def _on_raw_input_event(self, event: raw_input_windows.RawInputEvent) -> None:
            return settings_capture.on_raw_input_event(self, event)

        def _on_raw_key_detected(self, button_id: str, details: str) -> None:
            return settings_capture.on_raw_key_detected(self, button_id, details)

        def _on_key_detection_hid_report(self, report_id: int, payload: bytes) -> None:
            return settings_capture.on_key_detection_hid_report(self, report_id, payload)

        def _on_key_detection_tap_status(self, status: str, detail: str) -> None:
            return settings_capture.on_key_detection_tap_status(self, status, detail)

        def _on_hid_tap_detection_status(self, status: str, detail: str) -> None:
            return settings_capture.on_hid_tap_detection_status(self, status, detail)

        def _on_hotkey_capture_failed(self, payload: object) -> None:
            return settings_capture.on_hotkey_capture_failed(self, payload)

        def _on_hotkey_capture_result(self, payload: object) -> None:
            return settings_capture.on_hotkey_capture_result(self, payload)

        def _save_mapping(
            self,
            completion: Optional[Callable[[bool], None]] = None,
            *, replacement: Optional[dict] = None,
        ) -> bool:
            return settings_mapping.save_mapping(self, completion, replacement=replacement)

        def _save(
            self,
            completion: Optional[Callable[[bool], None]] = None,
        ) -> bool:
            return settings_configuration.save(self, completion)

        # -- properties ---------------------------------------------------

        def _voice_hotkey_trigger(self, provider_id=None):
            return settings_voice_hotkeys.voice_hotkey_trigger(self, provider_id)

        def _display_voice_hotkey(self, provider_id=None):
            return settings_voice_hotkeys.display_voice_hotkey(self, provider_id)

        def _get_hotkey_text(self) -> str:
            return settings_voice_hotkeys.get_hotkey_text(self)

        def _set_hotkey_text(self, value: str) -> None:
            return settings_voice_hotkeys.set_hotkey_text(self, value)

        hotkeyText = Property(str, _get_hotkey_text, _set_hotkey_text, notify=hotkeyTextChanged)

        def _set_voice_hotkey_text(
            self, mode: key_mapping.VoiceTriggerMode, value: str
        ) -> bool:
            return settings_voice_hotkeys.set_voice_hotkey_text(self, mode, value)

        def _get_hold_voice_hotkey_text(self) -> str:
            return settings_voice_hotkeys.get_hold_voice_hotkey_text(self)

        def _set_hold_voice_hotkey_text(self, value: str) -> None:
            return settings_voice_hotkeys.set_hold_voice_hotkey_text(self, value)

        holdVoiceHotkeyText = Property(
            str,
            _get_hold_voice_hotkey_text,
            _set_hold_voice_hotkey_text,
            notify=holdVoiceHotkeyTextChanged,
        )

        voiceHotkeySource = Property(
            str,
            lambda self: config.voice_hotkey_source_for_provider(
                self._config,
                self._voice_program_settings.get("provider"),
                trigger=self._voice_hotkey_trigger(),
            ),
            notify=voiceHotkeySourceChanged,
        )

        def _get_voice_program_options(self) -> List[str]:
            return settings_voice.get_voice_program_options(self)

        voiceProgramOptions = Property(
            list,
            _get_voice_program_options,
            notify=voiceProgramOptionsChanged,
        )

        def _get_selected_voice_program_index(self) -> int:
            return settings_voice.get_selected_voice_program_index(self)

        def _set_selected_voice_program_index(self, value: int) -> None:
            return settings_voice.set_selected_voice_program_index(self, value)

        selectedVoiceProgramIndex = Property(
            int,
            _get_selected_voice_program_index,
            _set_selected_voice_program_index,
            notify=selectedVoiceProgramIndexChanged,
        )

        voiceProgramMenuIndex = Property(
            int,
            lambda self: (
                voice_program_manager.VOICE_PROGRAM_SELECTABLE_PROVIDER_ORDER.index(
                    self._voice_program_settings.get("provider")
                ) - 1
                if self._voice_program_settings.get("provider")
                in voice_program_manager.VOICE_PROGRAM_SELECTABLE_PROVIDER_ORDER
                else -1
            ),
            notify=selectedVoiceProgramIndexChanged,
        )

        @Slot(int)
        def selectVoiceProgramMenuOption(self, index: int) -> None:
            return settings_voice.select_voice_program_menu_option(self, index)

        def _selected_voice_program_is(self, provider_id: str) -> bool:
            return self._voice_program_settings.get("provider") == provider_id

        voiceProgramManaged = Property(
            bool,
            lambda self: not self._selected_voice_program_is(
                voice_program_manager.VOICE_PROGRAM_NONE
            ),
            notify=selectedVoiceProgramIndexChanged,
        )
        voiceProgramSogouSelected = Property(
            bool,
            lambda self: self._selected_voice_program_is(
                voice_program_manager.VOICE_PROGRAM_SOGOU
            ),
            notify=selectedVoiceProgramIndexChanged,
        )
        voiceProgramWeTypeSelected = Property(
            bool,
            lambda self: self._selected_voice_program_is(
                voice_program_manager.VOICE_PROGRAM_WETYPE
            ),
            notify=selectedVoiceProgramIndexChanged,
        )
        voiceProgramDoubaoSelected = Property(
            bool,
            lambda self: self._selected_voice_program_is(
                voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
            ),
            notify=selectedVoiceProgramIndexChanged,
        )
        voiceProgramChatterflySelected = Property(
            bool,
            lambda self: self._selected_voice_program_is(
                voice_program_manager.VOICE_PROGRAM_CHATTERFLY
            ),
            notify=selectedVoiceProgramIndexChanged,
        )
        voiceProgramCustomSelected = Property(
            bool,
            lambda self: self._selected_voice_program_is(
                voice_program_manager.VOICE_PROGRAM_CUSTOM
            ),
            notify=selectedVoiceProgramIndexChanged,
        )

        def _get_voice_program_system_managed(self) -> bool:
            return settings_voice.get_voice_program_system_managed(self)

        voiceProgramSystemManaged = Property(
            bool,
            _get_voice_program_system_managed,
            notify=selectedVoiceProgramIndexChanged,
        )

        voiceProgramLaunchable = Property(
            bool,
            lambda self: voice_program_manager.is_launchable_provider(
                self._voice_program_settings.get("provider")
            ),
            notify=selectedVoiceProgramIndexChanged,
        )

        def _get_voice_hotkey_busy(self) -> bool:
            return self._voice_hotkey_busy

        voiceHotkeyBusy = Property(
            bool,
            _get_voice_hotkey_busy,
            notify=voiceHotkeyBusyChanged,
        )

        voiceHotkeySaveState = Property(
            str,
            lambda self: self._voice_hotkey_save_state,
            notify=voiceHotkeySaveStateChanged,
        )

        def _get_voice_mapping_ready(self) -> bool:
            return settings_voice.get_voice_mapping_ready(self)

        voiceMappingReady = Property(
            bool,
            _get_voice_mapping_ready,
            notify=voiceMappingReadyChanged,
        )

        endpointPreflightBusy = Property(
            bool,
            lambda self: self._endpoint_preflight_busy,
            notify=endpointPreflightBusyChanged,
        )

        def _get_voice_program_custom_path(self) -> str:
            return str(self._voice_program_settings.get("custom_executable", ""))

        def _set_voice_program_custom_path(self, value: str) -> None:
            return settings_voice.set_voice_program_custom_path(self, value)

        voiceProgramCustomPath = Property(
            str,
            _get_voice_program_custom_path,
            _set_voice_program_custom_path,
            notify=voiceProgramCustomPathChanged,
        )

        def _get_voice_program_launch_on_bridge_start(self) -> bool:
            return self._voice_program_settings.get("launch_on_bridge_start") is True

        def _set_voice_program_launch_on_bridge_start(self, value: bool) -> None:
            return settings_voice.set_voice_program_launch_on_bridge_start(self, value)

        voiceProgramLaunchOnBridgeStart = Property(
            bool,
            _get_voice_program_launch_on_bridge_start,
            _set_voice_program_launch_on_bridge_start,
            notify=voiceProgramLaunchOnBridgeStartChanged,
        )

        def _get_voice_program_launch_elevated(self) -> bool:
            return self._voice_program_settings.get("launch_elevated") is True

        def _set_voice_program_launch_elevated(self, value: bool) -> None:
            return settings_voice.set_voice_program_launch_elevated(self, value)

        voiceProgramLaunchElevated = Property(
            bool,
            _get_voice_program_launch_elevated,
            _set_voice_program_launch_elevated,
            notify=voiceProgramLaunchElevatedChanged,
        )

        def _get_voice_program_settings_dirty(self) -> bool:
            return self._voice_program_settings_dirty

        voiceProgramSettingsDirty = Property(
            bool,
            _get_voice_program_settings_dirty,
            notify=voiceProgramSettingsDirtyChanged,
        )

        def _get_voice_program_status_text(self) -> str:
            return self._voice_program_status_text

        voiceProgramStatusText = Property(
            str,
            _get_voice_program_status_text,
            notify=voiceProgramStatusTextChanged,
        )

        def _get_voice_program_status_code(self) -> str:
            return self._voice_program_status_code

        voiceProgramStatusCode = Property(
            str,
            _get_voice_program_status_code,
            notify=voiceProgramStatusCodeChanged,
        )

        @Property("QVariantMap", notify=voiceProgramVersionChanged)
        def voiceProgramVersion(self):
            return self._voice_program_version

        def _get_voice_program_elevation_status(self) -> str:
            return self._voice_program_elevation_status

        voiceProgramElevationStatus = Property(
            str,
            _get_voice_program_elevation_status,
            notify=voiceProgramElevationStatusChanged,
        )

        def _get_endpoint_options(self) -> List[str]:
            return settings_audio.get_endpoint_options(self)

        endpointOptions = Property(
            list, _get_endpoint_options, notify=endpointOptionsChanged
        )

        def _get_recommended_endpoint_index(self) -> int:
            return self._recommended_endpoint_index

        recommendedEndpointIndex = Property(
            int,
            _get_recommended_endpoint_index,
            notify=recommendedEndpointIndexChanged,
        )

        def _get_selected_endpoint_index(self) -> int:
            return self._selected_endpoint_index

        def _set_selected_endpoint_index(self, value: int) -> None:
            return settings_audio.set_selected_endpoint_index(self, value)

        selectedEndpointIndex = Property(
            int,
            _get_selected_endpoint_index,
            _set_selected_endpoint_index,
            notify=selectedEndpointIndexChanged,
        )

        def _get_bridge_running(self) -> bool:
            return self._bridge_running

        bridgeRunning = Property(
            bool,
            _get_bridge_running,
            notify=bridgeRunningChanged,
        )

        def _get_bridge_connected(self) -> bool:
            return self._bridge_connected

        bridgeConnected = Property(
            bool,
            _get_bridge_connected,
            notify=bridgeConnectedChanged,
        )

        bridgeConnectionState = Property(
            str,
            lambda self: self._bridge_connection_state,
            notify=bridgeConnectionStateChanged,
        )

        rawInputState = Property(
            str,
            lambda self: self._raw_input_state,
            notify=bridgeInputStateChanged,
        )
        limitedHoldRemoteKey = Property(
            str,
            lambda self: self._limited_hold_remote_key,
            notify=bridgeInputStateChanged,
        )
        hidTapState = Property(
            str,
            lambda self: self._hid_tap_state,
            notify=bridgeInputStateChanged,
        )
        voiceKeyPhysicalizerState = Property(
            str,
            lambda self: self._voice_key_physicalizer_state,
            notify=bridgeInputStateChanged,
        )
        remoteBatteryLevel = Property(
            int,
            lambda self: (
                -1
                if self._remote_battery_level is None
                else self._remote_battery_level
            ),
            notify=remoteBatteryChanged,
        )
        buttonReceiverUsable = Property(
            bool,
            _button_receiver_usable,
            notify=trayStateChanged,
        )
        bridgeButtonReceived = Property(
            bool,
            lambda self: self._bridge_button_received,
            notify=bridgeInputStateChanged,
        )
        voiceRuntimeState = Property(
            str,
            lambda self: self._voice_runtime_state,
            notify=voiceRuntimeStatusChanged,
        )
        voiceCloseHint = Property(
            str,
            lambda self: (settings_service.CHATTERFLY_CLOSE_HINT if self._voice_runtime_state
                          == bridge_runtime_status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING else ""),
            notify=voiceRuntimeStatusChanged,
        )
        voiceRuntimeBusy = Property(
            bool,
            lambda self: self._voice_runtime_state in bridge_runtime_status.VOICE_RUNTIME_BUSY_STATES,
            notify=voiceRuntimeStatusChanged,
        )
        voiceRuntimeProvider = Property(
            str,
            lambda self: self._voice_runtime_provider,
            notify=voiceRuntimeStatusChanged,
        )

        bridgeRestartRecommended = Property(
            bool,
            lambda self: self._bridge_restart_recommended,
            notify=bridgeRestartRecommendedChanged,
        )
        outputEndpointRestartRequired = Property(
            bool,
            lambda self: self._output_endpoint_restart_required,
            notify=outputEndpointRestartRequiredChanged,
        )
        bridgeReconnectAvailable = Property(
            bool,
            lambda self: self._bridge_reconnect_available,
            notify=bridgeReconnectAvailableChanged,
        )
        bridgeReconnectBusy = Property(
            bool,
            lambda self: self._bridge_reconnect_busy,
            notify=bridgeReconnectBusyChanged,
        )

        hidHelperIssueVisible = Property(
            bool,
            _hid_helper_needs_repair,
            notify=hidHelperStateChanged,
        )
        hidHelperSetupRequired = Property(
            bool,
            _hid_helper_setup_required,
            notify=hidHelperStateChanged,
        )
        hidHelperCleanupPending = Property(
            bool,
            _hid_helper_cleanup_pending,
            notify=hidHelperStateChanged,
        )
        hidHelperAccountUnsupported = Property(
            bool,
            _hid_helper_account_unsupported,
            notify=hidHelperStateChanged,
        )
        hidHelperRepairVisible = Property(
            bool,
            _hid_helper_repair_available,
            notify=hidHelperStateChanged,
        )
        hidHelperRemovalVisible = Property(
            bool,
            lambda self: (
                self._hid_helper_portable_distribution
                and self._hid_helper_can_self_elevate
                and self._hid_helper_state.available
                and not self._hid_helper_cleanup_pending()
                and not hid_elevation_windows.is_newer_helper_state(
                    self._hid_helper_state
                )
            ),
            notify=hidHelperStateChanged,
        )
        hidHelperRepairBusy = Property(
            bool,
            lambda self: self._hid_helper_repair_busy,
            notify=hidHelperRepairBusyChanged,
        )
        hidHelperIssueText = Property(
            str,
            lambda self: (
                "换管理员账号"
                if self._hid_helper_account_unsupported()
                else ""
                if self._hid_helper_cleanup_pending()
                else "请安装新版"
                if hid_elevation_windows.is_newer_helper_state(
                    self._hid_helper_state
                )
                else ""
                if self._hid_helper_setup_required()
                else "改键已停用"
                if self._hid_helper_needs_repair()
                else ""
            ),
            notify=hidHelperStateChanged,
        )

        startHidden = Property(bool, lambda self: self._start_hidden, constant=True)
        launchAtLogin = Property(
            bool,
            lambda self: self._launch_at_login,
            notify=desktopBehaviorChanged,
        )
        launchBridgeOnAppStart = Property(
            bool,
            lambda self: self._launch_bridge_on_app_start,
            notify=desktopBehaviorChanged,
        )
        diagnosticTraceEnabled = Property(
            bool,
            lambda self: self._diagnostic_trace_enabled,
            notify=desktopBehaviorChanged,
        )
        logExportBusy = Property(bool, lambda self: self._log_export_busy,
                                 notify=logExportBusyChanged)
        closeBehavior = Property(
            str,
            lambda self: self._close_behavior,
            notify=desktopBehaviorChanged,
        )
        applicationExitConfirmed = Property(
            bool,
            lambda self: self._application_exit_confirmed,
        )
        closeBehaviorOptions = Property(
            list,
            lambda self: ["隐藏", "完全退出"],
            constant=True,
        )
        trayIconSource = Property(
            str,
            _tray_icon_source,
            notify=trayStateChanged,
        )
        trayTooltip = Property(
            str,
            _tray_tooltip,
            notify=trayStateChanged,
        )

        def _get_bridge_launch_phase(self) -> str:
            return self._bridge_launch_phase

        bridgeLaunchPhase = Property(
            str,
            _get_bridge_launch_phase,
            notify=bridgeLaunchPhaseChanged,
        )

        def _get_bridge_launch_busy(self) -> bool:
            return self._bridge_launch_phase in {"saving", "starting", "restarting"}

        bridgeLaunchBusy = Property(
            bool,
            _get_bridge_launch_busy,
            notify=bridgeLaunchPhaseChanged,
        )

        def _get_bridge_launch_elapsed_seconds(self) -> int:
            return self._bridge_launch_elapsed_seconds

        bridgeLaunchElapsedSeconds = Property(
            int,
            _get_bridge_launch_elapsed_seconds,
            notify=bridgeLaunchElapsedSecondsChanged,
        )

        def _get_launch_status_text(self) -> str:
            return self._launch_status_text

        launchStatusText = Property(str, _get_launch_status_text, notify=launchStatusTextChanged)

        def _get_status_message(self) -> str:
            return self._page_feedback[self._feedback_page_index].status

        statusMessage = Property(str, _get_status_message, notify=statusMessageChanged)

        def _get_error_message(self) -> str:
            return self._page_feedback[self._feedback_page_index].error

        errorMessage = Property(str, _get_error_message, notify=errorMessageChanged)

        configurationReadOnly = Property(
            bool, lambda self: bool(self._configuration_issues), constant=True
        )
        configurationError = Property(
            str, lambda self: self._configuration_error, constant=True
        )

        def _get_settings_dirty(self) -> bool:
            return self._settings_dirty

        settingsDirty = Property(
            bool,
            _get_settings_dirty,
            notify=settingsDirtyChanged,
        )

        mappingDirty = Property(
            bool,
            lambda self: self._mapping_dirty,
            notify=mappingDirtyChanged,
        )

        settingsSaveBusy = Property(
            bool,
            lambda self: self._settings_save_busy,
            notify=settingsSaveBusyChanged,
        )

        mappingAutoSaveRetryAvailable = Property(
            bool,
            lambda self: self._mapping_auto_save_retry_available,
            notify=mappingAutoSaveRetryAvailableChanged,
        )

        def _get_active_page_index(self) -> int:
            return self._active_page_index

        def _set_active_page_index(self, value: int) -> None:
            return settings_desktop.set_active_page_index(self, value)

        tutorialUnread = Property(
            bool, lambda self: self._tutorial_unread, notify=tutorialUnreadChanged,
        )

        @Slot(QObject, QObject)
        def placeTutorial(self, owner, tutorial) -> None:
            settings_desktop.place_tutorial(owner, tutorial)

        @Slot()
        def markTutorialRead(self) -> None:
            settings_desktop.mark_tutorial_read(self)

        activePageIndex = Property(
            int,
            _get_active_page_index,
            _set_active_page_index,
            notify=activePageIndexChanged,
        )

        currentPageStatusMessage = Property(
            str, lambda self: self._page_feedback[self._active_page_index].status,
            notify=currentPageFeedbackChanged,
        )
        currentPageErrorMessage = Property(
            str, lambda self: self._page_feedback[self._active_page_index].error,
            notify=currentPageFeedbackChanged,
        )

        def _get_feedback_page_index(self) -> int:
            return self._feedback_page_index

        feedbackPageIndex = Property(
            int,
            _get_feedback_page_index,
            notify=feedbackPageIndexChanged,
        )

        def _get_selected_button_id(self) -> str:
            return self._selected_button_id

        selectedButtonId = Property(str, _get_selected_button_id, notify=selectedButtonIdChanged)

        def _get_device_options(self) -> List[str]:
            return settings_devices.get_device_options(self)

        deviceOptions = Property(list, _get_device_options, constant=True)
        remoteDisplayName = Property(
            str,
            lambda self: device_catalog.RC003_DISPLAY_NAME,
            constant=True,
        )
        applicationDisplayName = Property(
            str,
            lambda self: product_identity.DISPLAY_NAME + (" · 隔离测试" if dev_session.is_isolated() else ""),
            constant=True,
        )
        applicationPresentationLabel = Property(
            str,
            lambda self: product_identity.windows_presentation_label(__version__)
            + (" · 隔离测试" if dev_session.is_isolated() else ""),
            constant=True,
        )
        applicationVersion = Property(
            str,
            lambda self: __version__,
            constant=True,
        )
        standaloneDistribution = Property(bool, lambda self: self._single is not None, constant=True)
        autoDownloadEnabled = Property(bool, lambda self: bool(self._single and self._single.auto),
                                       notify=applicationUpdateChanged)
        updateScheduled = Property(bool, lambda self: bool(self._single and self._single.scheduled),
                                   notify=applicationUpdateChanged)
        applicationUpdateState = Property(
            str,
            lambda self: self._application_update_state,
            notify=applicationUpdateChanged,
        )
        applicationUpdateMessage = Property(
            str,
            lambda self: self._application_update_message,
            notify=applicationUpdateChanged,
        )
        applicationUpdateLatestVersion = Property(
            str,
            lambda self: (
                self._application_update_release.version.text
                if self._application_update_release is not None
                else ""
            ),
            notify=applicationUpdateChanged,
        )
        applicationUpdateReleaseNotes = Property(
            str,
            lambda self: self._application_update_release_notes,
            notify=applicationUpdateChanged,
        )
        applicationUpdateReleaseUrl = Property(
            str,
            lambda self: self._application_update_release_url,
            notify=applicationUpdateChanged,
        )
        applicationUpdatePackageName = Property(
            str,
            lambda self: self._application_update_package_name,
            notify=applicationUpdateChanged,
        )
        applicationUpdatePackageSize = Property(
            int,
            lambda self: self._application_update_package_size,
            notify=applicationUpdateChanged,
        )
        applicationUpdatePackageSizeText = Property(
            str,
            lambda self: application_update.format_file_size(
                self._application_update_package_size
            ),
            notify=applicationUpdateChanged,
        )
        applicationUpdatePackageKindText = Property(
            str,
            lambda self: (
                "单文件版" if self._single else "安装器"
                if self._hid_helper_installed_distribution
                else "便携版 ZIP"
            ),
            constant=True,
        )
        applicationUpdateCheckBusy = Property(
            bool,
            lambda self: self._application_update_check_busy,
            notify=applicationUpdateChanged,
        )
        applicationUpdateDownloadBusy = Property(
            bool,
            lambda self: self._application_update_download_busy,
            notify=applicationUpdateChanged,
        )
        applicationUpdateBusy = Property(
            bool,
            lambda self: (
                self._application_update_check_busy
                or self._application_update_download_busy
            ),
            notify=applicationUpdateChanged,
        )
        applicationUpdateCanDownload = Property(
            bool,
            lambda self: (
                self._application_update_available
                and self._application_update_release is not None
                and not self._application_update_check_busy
                and not self._application_update_download_busy
            ),
            notify=applicationUpdateChanged,
        )
        applicationUpdateDownloadProgress = Property(
            float,
            lambda self: (
                min(
                    1.0,
                    self._application_update_download_received
                    / self._application_update_package_size,
                )
                if self._application_update_package_size > 0
                else 0.0
            ),
            notify=applicationUpdateChanged,
        )
        applicationUpdateDownloadProgressText = Property(
            str,
            lambda self: (
                f"{application_update.format_file_size(self._application_update_download_received)}"
                f" / {application_update.format_file_size(self._application_update_package_size)}"
                if self._application_update_package_size > 0
                else ""
            ),
            notify=applicationUpdateChanged,
        )
        applicationUpdateDownloadedPath = Property(
            str,
            lambda self: self._application_update_download_path,
            notify=applicationUpdateChanged,
        )

        def _get_device_catalog_available(self) -> bool:
            return settings_devices.get_device_catalog_available()

        deviceCatalogAvailable = Property(
            bool, _get_device_catalog_available, constant=True
        )

        def _get_device_catalog_error_text(self) -> str:
            return settings_devices.get_device_catalog_error_text()

        deviceCatalogErrorText = Property(
            str, _get_device_catalog_error_text, constant=True
        )

        def _get_selected_device_index(self) -> int:
            return settings_devices.get_selected_device_index(self)

        def _set_selected_device_index(self, value: int) -> None:
            return settings_devices.set_selected_device_index(self, value)

        selectedDeviceIndex = Property(
            int,
            _get_selected_device_index,
            _set_selected_device_index,
            notify=selectedDeviceIndexChanged,
        )

        def _get_is_rc003_device(self) -> bool:
            return settings_devices.get_is_rc003_device(self)

        isRc003Device = Property(bool, _get_is_rc003_device, notify=selectedDeviceChanged)

        def _get_selected_device_description(self) -> str:
            return settings_devices.get_selected_device_description(self)

        selectedDeviceDescription = Property(
            str, _get_selected_device_description, notify=selectedDeviceChanged
        )

        mappingPageTitle = Property(str, lambda self: "按键映射", constant=True)

        def _get_key_detection_active(self) -> bool:
            return self._key_detection_active

        keyDetectionActive = Property(
            bool,
            _get_key_detection_active,
            notify=keyDetectionActiveChanged,
        )

        def _get_key_detection_text(self) -> str:
            return self._key_detection_text

        keyDetectionText = Property(
            str,
            _get_key_detection_text,
            notify=keyDetectionTextChanged,
        )

        hotkeyCaptureActive = Property(
            bool,
            _get_hotkey_capture_active,
            notify=hotkeyCaptureActiveChanged,
        )

        hotkeyCaptureReady = Property(
            bool,
            lambda self: (
                self._input_operation_kind == "hotkey"
                and self._input_operation_phase == "active"
                and self._hotkey_capture is not None
            ),
            notify=inputOperationChanged,
        )

        inputCaptureInUse = Property(
            bool,
            _get_input_capture_in_use,
            notify=inputOperationChanged,
        )

        def _get_primary_action_options(self) -> List[str]:
            return settings_mapping.get_primary_action_options()

        primaryActionOptions = Property(
            list, _get_primary_action_options, constant=True
        )

        @Slot(str, result=list)
        def primaryActionOptionsFor(self, button_id: str) -> List[str]:
            return settings_mapping.primary_action_options_for(self, button_id)

        @Slot(str, result=str)
        def actionOptionGroupTitle(self, option: str) -> str:
            return settings_mapping.action_option_group_title(option)

        @Slot(str, result=bool)
        def actionOptionStartsGroup(self, option: str) -> bool:
            return settings_mapping.action_option_starts_group(option)

        @Slot(str, result=str)
        def formatActionText(self, text: str) -> str:
            return settings_mapping.format_action_text(text)

        programActionLabel = Property(
            str, lambda self: settings_ui._REFERENCE_ACTION_LABELS[key_mapping.ActionKind.OPEN_PROGRAM],
            constant=True,
        )

        @Slot(str, result=str)
        def programPathFromFileUrl(self, value: str) -> str:
            return settings_mapping.program_path_from_file_url(value)

        textActionLabel = Property(
            str, lambda self: settings_ui._REFERENCE_ACTION_LABELS[key_mapping.ActionKind.TEXT],
            constant=True,
        )

        @Slot(str, result=str)
        def formatHotkeyText(self, text: str) -> str:
            return settings_mapping.format_hotkey_text(text)

        @Slot(str, result="QVariantMap")
        def normalizeMappingHotkeyText(self, text: str) -> object:
            return settings_mapping.normalize_mapping_hotkey_text(text)

        @Slot(str, str, str, result=str)
        @Slot(str, str, str, str, result=str)
        @Slot(str, str, str, str, str, result=str)
        @Slot(str, str, str, str, str, str, result=str)
        def buttonActionValidationMessage(
            self,
            button_id: str,
            trigger: str,
            text: str,
            text_content: Optional[str] = None,
            program_path: Optional[str] = None,
            text_input_mode: Optional[str] = None,
        ) -> str:
            return settings_mapping.button_action_validation_message(
                self,
                button_id,
                trigger,
                text,
                text_content,
                program_path,
                text_input_mode,
            )

        def _get_secondary_action_options(self) -> List[str]:
            return settings_mapping.get_secondary_action_options()

        secondaryActionOptions = Property(
            list, _get_secondary_action_options, constant=True
        )

        @Slot(str, result=list)
        def secondaryActionOptionsFor(self, button_id: str) -> List[str]:
            return settings_mapping.secondary_action_options_for(self, button_id)

        @Slot(str, result=list)
        def longPressActionOptionsFor(self, button_id: str) -> List[str]:
            return settings_mapping.long_press_action_options_for(self, button_id)

        # Compatibility alias for older QML probes. New code uses the two
        # semantically distinct option properties above.
        presetActionOptions = Property(
            list, _get_primary_action_options, constant=True
        )

        def _get_photo_source(self) -> str:
            return settings_mapping.get_photo_source(self)

        photoSource = Property(str, _get_photo_source, notify=selectedDeviceChanged)

        def _get_photo_available(self) -> bool:
            return settings_mapping.get_photo_available(self)

        photoAvailable = Property(bool, _get_photo_available, notify=selectedDeviceChanged)

        # -- slots ----------------------------------------------------------

        @Slot(result=bool)
        def saveSettings(self) -> bool:
            return settings_configuration.save_settings(self)

        @Slot(result=bool)
        def retryMappingAutoSave(self) -> bool:
            return settings_mapping.retry_mapping_auto_save(self)

        @Slot(bool)
        def setLaunchAtLogin(self, enabled: bool) -> None:
            return settings_desktop.set_launch_at_login(self, enabled)

        @Slot(bool)
        def setLaunchBridgeOnAppStart(self, enabled: bool) -> None:
            return settings_desktop.set_launch_bridge_on_app_start(self, enabled)

        @Slot(bool)
        def setDiagnosticTraceEnabled(self, enabled: bool) -> None:
            return settings_diagnostics.set_diagnostic_trace_enabled(self, enabled)

        @Slot(int)
        def setCloseBehaviorIndex(self, index: int) -> None:
            return settings_desktop.set_close_behavior_index(self, index)

        @Slot()
        def startBridgeOnApplicationStart(self) -> None:
            return settings_service.start_bridge_on_application_start(self)

        @Slot(result=bool)
        def canAutoSaveMappingBeforeExit(self) -> bool:
            return settings_desktop.can_auto_save_mapping_before_exit(self)

        @Slot()
        def saveSettingsAndExit(self) -> None:
            return settings_desktop.save_settings_and_exit(self)

        def _finish_save_then_exit(self, saved: bool) -> None:
            return settings_desktop.finish_save_then_exit(self, saved)

        def _continue_save_then_exit(self) -> None:
            return settings_desktop.continue_save_then_exit(self)

        @Slot()
        def requestApplicationExit(self) -> None:
            return settings_desktop.request_application_exit(self)

        def _begin_application_exit(self) -> None:
            return settings_desktop.begin_application_exit(self)

        def _schedule_application_exit_poll(self) -> None:
            return settings_desktop.schedule_application_exit_poll(self)

        def _continue_application_exit(self) -> None:
            return settings_desktop.continue_application_exit(self)

        def _on_application_exit_stop_ready(self, payload: object) -> None:
            return settings_desktop.on_application_exit_stop_ready(self, payload)

        def _fail_application_exit(self, message: str) -> None:
            return settings_desktop.fail_application_exit(self, message)

        @Slot()
        def cancelPendingMaintenanceExit(self) -> None:
            return settings_desktop.cancel_pending_maintenance_exit(self)

        @Slot(result=bool)
        def claimPortableHidSetupPrompt(self) -> bool:
            return settings_helper.claim_portable_hid_setup_prompt(self)

        def _record_hid_helper_setup_prompted(self) -> bool:
            return settings_helper.record_hid_helper_setup_prompted(self)

        @Slot()
        def repairHidHelper(self) -> None:
            self._begin_hid_helper_repair()

        def _begin_hid_helper_repair(self) -> None:
            return settings_helper.begin_hid_helper_repair(self)

        def _on_hid_helper_repair_ready(self, payload: object) -> None:
            return settings_helper.on_hid_helper_repair_ready(self, payload)

        @Slot()
        def removeHidHelper(self) -> None:
            return settings_helper.remove_hid_helper(self)

        def _on_hid_helper_removal_ready(self, payload: object) -> None:
            return settings_helper.on_hid_helper_removal_ready(self, payload)

        @Slot()
        def refreshVoiceProgramStatus(self) -> None:
            self._request_voice_program_status_refresh()

        @Slot()
        def refreshVoiceProgramOptions(self) -> None:
            self._request_voice_program_options_refresh()

        def _clear_pending_voice_hotkey_load(self) -> None:
            return settings_voice_hotkeys.clear_pending_voice_hotkey_load(self)

        def _retry_pending_voice_hotkey_load(self) -> None:
            return settings_voice_hotkeys.retry_pending_voice_hotkey_load(self)

        @Slot()
        def _refresh_voice_hotkey_from_provider(self, *, explicit: bool) -> None:
            return settings_voice_hotkeys.refresh_voice_hotkey_from_provider(self, explicit=explicit)

        @Slot()
        def loadVoiceHotkeyFromProvider(self) -> None:
            self._refresh_voice_hotkey_from_provider(explicit=False)

        @Slot()
        def refreshVoiceHotkeyFromProvider(self) -> None:
            self._refresh_voice_hotkey_from_provider(explicit=True)

        def _on_voice_hotkey_refresh_ready(
            self,
            explicit: bool,
            ok: bool,
            payload: object,
            *,
            refresh_target: tuple | None = None,
        ) -> None:
            return settings_voice_hotkeys.on_voice_hotkey_refresh_ready(
                self,
                explicit,
                ok,
                payload,
                refresh_target=refresh_target,
            )

        @Slot()
        def launchVoiceProgram(self) -> None:
            self._launch_voice_program(
                feedback_page_index=self._VOICE_PAGE_INDEX
            )

        def _launch_voice_program(
            self,
            *,
            feedback_page_index: int,
            prior_error: str = "",
        ) -> None:
            return settings_voice.launch_voice_program(
                self,
                feedback_page_index=feedback_page_index,
                prior_error=prior_error,
            )

        def _on_voice_program_launch_ready(self, payload: object) -> None:
            return settings_voice.on_voice_program_launch_ready(self, payload)

        @Slot()
        def pollWindowRestoreRequest(self) -> None:
            return settings_desktop.poll_window_restore_request(self)

        @Slot()
        def refreshBridgeState(self) -> None:
            return settings_service.refresh_bridge_state(self)

        @Slot()
        def startKeyDetection(self) -> None:
            return settings_capture.start_key_detection(self)

        @Slot()
        def pollKeyDetectionBridge(self) -> None:
            return settings_capture.poll_key_detection_bridge(self)

        @Slot(result=bool)
        def startHotkeyCapture(self) -> bool:
            return settings_capture.request_start_hotkey_capture(self)

        @Slot(result=bool)
        def startMappingHotkeyCapture(self) -> bool:
            return settings_capture.start_mapping_hotkey_capture(self)

        @Slot(result=bool)
        def stopHotkeyCapture(self) -> bool:
            return settings_capture.stop_hotkey_capture(self)

        @Slot(int, int, str, bool, bool, result=bool)
        def captureHotkeyQtEvent(
            self,
            key: int,
            modifiers: int,
            text: str,
            pressed: bool,
            auto_repeat: bool,
        ) -> bool:
            return settings_capture.request_capture_hotkey_qt_event(
                self,
                key,
                modifiers,
                text,
                pressed,
                auto_repeat,
            )

        def _capture_hotkey_qt_event(
            self,
            key: int,
            modifiers: int,
            text: str,
            pressed: bool,
            auto_repeat: bool,
            *,
            native_virtual_key: int = 0,
            native_scan_code: int = 0,
        ) -> bool:
            return settings_capture.capture_hotkey_qt_event(
                self,
                _qt_hotkey_token,
                _QT_MODIFIER_KEY_TOKENS,
                _QT_MODIFIER_FLAG_TOKENS,
                key,
                modifiers,
                text,
                pressed,
                auto_repeat,
                native_virtual_key=native_virtual_key,
                native_scan_code=native_scan_code,
            )

        @Slot(str)
        def reportHotkeyCaptureUiStop(self, reason: str) -> None:
            return settings_capture.report_hotkey_capture_ui_stop(self, reason)

        @Slot(result=bool)
        def stopKeyDetection(self) -> bool:
            return settings_capture.stop_key_detection(self)

        @Slot()
        def saveAndLaunch(self) -> None:
            return settings_service.save_and_launch(self)

        def _continue_save_and_launch(self) -> None:
            return settings_service.continue_save_and_launch(self)

        def _on_save_for_launch_complete(self, saved: bool) -> None:
            return settings_service.on_save_for_launch_complete(self, saved)

        def _start_automatic_bridge_recovery(self) -> None:
            return settings_service.start_automatic_bridge_recovery(self)

        @Slot()
        def restartBridge(self) -> None:
            self._begin_bridge_restart(automatic=False)

        @Slot()
        def reconnectBridgeNow(self) -> None:
            return settings_service.reconnect_bridge_now(self)

        def _finish_immediate_reconnect_feedback(self) -> None:
            return settings_service.finish_immediate_reconnect_feedback(self)

        def _begin_bridge_restart(
            self,
            *,
            automatic: bool,
            allow_active_voice: bool = False,
        ) -> None:
            return settings_service.begin_bridge_restart(
                self,
                automatic=automatic,
                allow_active_voice=allow_active_voice,
            )

        def _on_bridge_restart_stop_ready(self, payload: object) -> None:
            return settings_service.on_bridge_restart_stop_ready(self, payload)

        def _clear_stale_bridge_status_before_launch(self) -> bool:
            return settings_service.clear_stale_bridge_status_before_launch(self)

        def _start_bridge_process(self) -> None:
            return settings_service.start_bridge_process(self)

        @Slot()
        def startBridge(self) -> None:
            return settings_service.start_bridge(self)

        def _finish_bridge_launch(
            self,
            result: bridge_launcher.LaunchResult,
        ) -> None:
            return settings_service.finish_bridge_launch(self, result)

        @Slot()
        def pollBridgeLaunch(self) -> None:
            return settings_service.poll_bridge_launch(self)

        @Slot()
        def restoreMappingDefaults(self) -> None:
            return settings_mapping.restore_mapping_defaults(self)

        mappingPresets = Property(list, lambda self: self._mapping_preset_rows, notify=mappingPresetsChanged)

        def _refresh_mapping_presets(self) -> None:
            return settings_mapping.refresh_mapping_presets(self)

        @Slot(str, str, str, result="QVariantMap")
        def mappingPresetAction(self, operation: str, identity: str, text: str) -> dict:
            return settings_mapping.mapping_preset_action(self, operation, identity, text)

        @Slot()
        def restoreDefaults(self) -> None:
            return settings_configuration.restore_defaults(self)

        @Slot(result=bool)
        def openUsageGuide(self) -> bool:
            return settings_desktop.open_usage_guide(self)

        @Slot(result=str)
        def logExportDefaultFile(self) -> str:
            return settings_diagnostics.log_export_default_file()

        @Slot(result=bool)
        def openLogLocation(self) -> bool:
            return settings_diagnostics.open_log_location(self)

        @Slot(bool)
        def reportSupportProjectOpened(self, opened: bool) -> None:
            return settings_diagnostics.report_support_project_opened(self, opened)

        @Slot(str, result=bool)
        def exportLogs(self, selected_file: str) -> bool:
            return settings_diagnostics.export_logs(self, selected_file)

        def _on_log_export_ready(self, result: log_export.ExportResult) -> None:
            return settings_diagnostics.on_log_export_ready(self, result)

        def _entry_command(self):
            return settings_updates.entry_command(self)

        def _activate_standalone(self):
            return settings_updates.activate_standalone(self)

        def _standalone_busy(self):
            return settings_updates.standalone_busy(self)

        @Slot(bool)
        def setAutoDownload(self, enabled):
            return settings_updates.set_auto_download(self, enabled)

        def _poll_idle_download(self):
            return settings_updates.poll_idle_download(self)

        def _on_idle_download_ready(self, idle):
            return settings_updates.on_idle_download_ready(self, idle)

        @Slot(bool, result=bool)
        def confirmStandaloneUpdate(self, later):
            return settings_updates.confirm_standalone_update(self, later)

        @Slot()
        def cancelScheduledUpdate(self):
            return settings_updates.cancel_scheduled_update(self)

        @Slot()
        def requestUninstall(self):
            return settings_updates.request_uninstall(self)

        def _cancel_removal(self):
            return settings_updates.cancel_removal(self)

        def _poll_removal(self):
            return settings_updates.poll_removal(self)

        @Slot(bool)
        def allowStandaloneRemoval(self, allowed):
            return settings_updates.allow_standalone_removal(self, allowed)

        def _application_update_operation_blocked(self) -> bool:
            return settings_updates.application_update_operation_blocked(self)

        def _set_application_update_release(self, release) -> None:
            return settings_updates.set_application_update_release(self, release)

        @Slot(result=bool)
        def checkForApplicationUpdate(self) -> bool:
            return settings_updates.check_for_application_update(self)

        @Slot(result=bool)
        def checkForApplicationUpdateOnStartup(self) -> bool:
            return settings_updates.check_for_application_update_on_startup(self)

        @Slot(result=bool)
        def showApplicationUpdate(self) -> bool:
            return settings_updates.show_application_update(self)

        def _on_application_update_check_ready(self, payload: object) -> None:
            return settings_updates.on_application_update_check_ready(self, payload)

        @Slot(result=bool)
        def downloadApplicationUpdate(self) -> bool:
            return settings_updates.download_application_update(self)

        def _on_application_update_progress_ready(self, payload: object) -> None:
            return settings_updates.on_application_update_progress_ready(self, payload)

        def _on_application_update_download_ready(self, payload: object) -> None:
            return settings_updates.on_application_update_download_ready(self, payload)

        @Slot(result=bool)
        def cancelApplicationUpdateDownload(self) -> bool:
            return settings_updates.cancel_application_update_download(self)

        @Slot(result=bool)
        def openApplicationUpdateRelease(self) -> bool:
            return settings_updates.open_application_update_release(self)

        @Slot(result=bool)
        def openDownloadedApplicationUpdate(self) -> bool:
            return settings_updates.open_downloaded_application_update(self)

        @Slot(str)
        def selectButton(self, button_id: str) -> None:
            return settings_mapping.select_button(self, button_id)

        def _report_external_target(self, result, page_index: int) -> None:
            return settings_desktop.report_external_target(self, result, page_index)

        @Slot()
        def openBluetoothSettings(self) -> None:
            return settings_devices.open_bluetooth_settings(self)

        @Slot()
        def openMicrophonePrivacySettings(self) -> None:
            return settings_audio.open_microphone_privacy_settings(self)

        @Slot()
        def openVoiceProgramSettings(self) -> None:
            return settings_voice.open_voice_program_settings(self)

        @Slot()
        def openSpeechSettings(self) -> None:
            return settings_voice.open_speech_settings(self)

        @Slot()
        def openSoundSettings(self) -> None:
            return settings_audio.open_sound_settings(self)

        @Slot()
        def openAppsSettings(self) -> None:
            return settings_desktop.open_apps_settings(self)

        def _select_and_persist_output_endpoint(
            self,
            name: str,
            host_api: str,
            completion: Optional[Callable[[bool, str], None]] = None,
            *,
            allow_driver_action: bool = False,
        ) -> bool:
            return settings_audio.select_and_persist_output_endpoint(
                self,
                name,
                host_api,
                completion,
                allow_driver_action=allow_driver_action,
            )

        @Slot(str, str, result=bool)
        def selectAndPersistOutputEndpoint(self, name: str, host_api: str) -> bool:
            return settings_audio.request_select_and_persist_output_endpoint(self, name, host_api)

        @Slot(int, result=bool)
        def selectAndPersistOutputEndpointIndex(self, index: int) -> bool:
            return settings_audio.select_and_persist_output_endpoint_index(self, index)

    def _diagnostics_check_to_row(check: "windows_diagnostics.CheckResult") -> dict:
        return {
            "checkId": check.check_id,
            "title": check.title,
            "group": check.group.value,
            "status": check.status.value,
            "detail": check.detail,
            "resultCode": check.result_code,
        }

    class DiagnosticsController(QObject):
        """QML-facing adapter for the "检查与修复" page (XRBM-031). Every
        check runs off the Qt GUI thread (see module docstring); every
        driver-launch/endpoint-select action is a thin wrapper with no
        business logic of its own, matching SettingsController's contract.
        """

        checkResultsChanged = Signal()
        isRefreshingChanged = Signal()
        diagnosticsErrorMessageChanged = Signal()
        driverStatusMessageChanged = Signal()
        driverInfoMessageChanged = Signal()
        driverErrorMessageChanged = Signal()
        driverActionRunningChanged = Signal()
        vbCableTestChanged = Signal()
        vbCableBridgeRecoveryChanged = Signal()
        # Internal only - never connected to from QML. Carries a
        # windows_diagnostics.DiagnosticsReport (or None on an unexpected
        # worker-thread exception) back from the background thread to this
        # object's own (GUI) thread - see module docstring for why a plain
        # Signal(object) connection is sufficient here.
        _diagnosticsReady = Signal(object)
        _vbCableTestReady = Signal(object)
        _detectedEndpointReady = Signal(object)
        _AUDIO_CHECK_IDS = frozenset(("vb_cable_endpoints", "output_endpoint"))

        def __init__(
            self,
            settings_controller: "SettingsController",
            config_root,
            parent=None,
            *,
            auto_refresh: bool = True,
        ) -> None:
            super().__init__(parent)
            self._settings_controller = settings_controller
            self._config_root = config_root
            self._is_refreshing = False
            self._check_rows: List[dict] = []
            self._last_device_audio_checks: List[dict] = []
            self._diagnostics_error_message = ""
            self._driver_status_message = ""
            self._driver_info_message = ""
            self._driver_error_message = ""
            self._driver_action_running = False
            self._vb_cable_test_running = False
            self._vb_cable_test_status = "idle"
            self._vb_cable_test_message = ""
            self._vb_cable_test_endpoint: tuple[str, str] | None = None
            self._vb_cable_bridge_recovery_needed = False
            self._bridge_diagnostics_refresh_pending = False
            self._endpoint_diagnostics_refresh_pending = False
            self._last_remote_selection = self._settings_controller.activeRemoteKey
            self._last_bridge_connected = bool(
                self._settings_controller.bridgeConnected
            )
            self._diagnosticsReady.connect(self._on_diagnostics_ready)
            self._vbCableTestReady.connect(self._on_vb_cable_test_ready)
            self._detectedEndpointReady.connect(
                self._on_detected_endpoint_ready
            )
            self._settings_controller.endpointOptionsChanged.connect(
                self._invalidate_vb_cable_test_result
            )
            self._settings_controller.selectedEndpointIndexChanged.connect(
                self._invalidate_vb_cable_test_result
            )
            self._settings_controller.outputEndpointPersisted.connect(
                self._on_output_endpoint_persisted
            )
            self._settings_controller.bridgeConnectedChanged.connect(
                self._on_bridge_connected_changed
            )
            self._settings_controller.bridgeRunningChanged.connect(
                self._on_bridge_running_changed
            )
            self._settings_controller.remoteSelectionChanged.connect(
                self._on_remote_selection_changed
            )
            if auto_refresh:
                self.refreshDiagnostics()

        # -- internal helpers -------------------------------------------------

        def _saved_output_endpoint(self):
            saved_config = config.load_config(config.config_path(self._config_root))
            return (
                saved_config.get("output_endpoint_name", ""),
                saved_config.get("output_endpoint_host_api", ""),
            )

        def _on_remote_selection_changed(self) -> None:
            if self._settings_controller.remoteSelectionBusy:
                return
            current = self._settings_controller.activeRemoteKey
            if current == self._last_remote_selection:
                return
            self._last_remote_selection = current
            self._invalidate_remote_check_results()
            self.refreshDiagnostics()

        def _invalidate_remote_check_results(self) -> None:
            self._check_rows = []
            self.checkResultsChanged.emit()

        def _set_driver_status(self, text: str) -> None:
            """Genuine, completed success only (e.g. an endpoint was
            actually selected and persisted) - the only message shown in
            the success/green color. See ``_set_driver_info`` for outcomes
            that are merely informational (XRBM-031 RETRY 1 item 7).
            """

            self._driver_status_message = text
            self._driver_info_message = ""
            self._driver_error_message = ""
            self.driverStatusMessageChanged.emit()
            self.driverInfoMessageChanged.emit()
            self.driverErrorMessageChanged.emit()

        def _set_driver_info(self, text: str) -> None:
            """Neutral, informational outcome - never the success/green
            color: a UAC cancellation installed nothing, and a launched
            vendor setup UI is not yet a confirmed install either (XRBM-031
            RETRY 1 item 7 - "still never say installed until endpoint
            recheck"). QML renders this in a neutral tone, distinct from
            both a real success and a real error.
            """

            self._driver_info_message = text
            self._driver_status_message = ""
            self._driver_error_message = ""
            self.driverInfoMessageChanged.emit()
            self.driverStatusMessageChanged.emit()
            self.driverErrorMessageChanged.emit()

        def _set_driver_error(self, text: str) -> None:
            self._driver_error_message = text
            self._driver_status_message = ""
            self._driver_info_message = ""
            self.driverErrorMessageChanged.emit()
            self.driverStatusMessageChanged.emit()
            self.driverInfoMessageChanged.emit()

        def _set_driver_action_running(self, value: bool) -> None:
            value = bool(value)
            if value:
                _driver_action_active_event.set()
            else:
                _driver_action_active_event.clear()
            if value == self._driver_action_running:
                if not value:
                    self._settings_controller._schedule_application_exit_poll()
                return
            self._driver_action_running = value
            self.driverActionRunningChanged.emit()
            if not value:
                self._settings_controller._schedule_application_exit_poll()

        def _set_vb_cable_test_state(
            self, status: str, message: str, *, running: bool
        ) -> None:
            self._vb_cable_test_status = status
            self._vb_cable_test_message = message
            self._vb_cable_test_running = running
            self.vbCableTestChanged.emit()
            if not running and self._bridge_diagnostics_refresh_pending:
                QTimer.singleShot(
                    0, self._try_pending_bridge_diagnostics_refresh
                )

        def _set_vb_cable_bridge_recovery_needed(self, value: bool) -> None:
            value = bool(value)
            if value == self._vb_cable_bridge_recovery_needed:
                return
            self._vb_cable_bridge_recovery_needed = value
            self.vbCableBridgeRecoveryChanged.emit()

        def _invalidate_vb_cable_test_result(self) -> None:
            if self._vb_cable_test_running or self._vb_cable_test_endpoint is None:
                return
            settings = self._settings_controller._config
            endpoint = (
                settings.get("output_endpoint_name", ""),
                settings.get("output_endpoint_host_api", ""),
            )
            if endpoint != self._vb_cable_test_endpoint:
                self._vb_cable_test_endpoint = None
                self._set_vb_cable_test_state("idle", "", running=False)

        def _on_bridge_connected_changed(self) -> None:
            connected = bool(self._settings_controller.bridgeConnected)
            transitioned_to_connected = connected and not self._last_bridge_connected
            self._last_bridge_connected = connected
            if not connected:
                self._bridge_diagnostics_refresh_pending = False
                return
            if not transitioned_to_connected:
                return
            self._bridge_diagnostics_refresh_pending = True
            QTimer.singleShot(0, self._try_pending_bridge_diagnostics_refresh)

        def _on_bridge_running_changed(self) -> None:
            if (
                not self._settings_controller.bridgeRunning
                or not self._vb_cable_bridge_recovery_needed
            ):
                return
            self._set_vb_cable_bridge_recovery_needed(False)
            self._set_vb_cable_test_state(
                "idle",
                "遥控器服务已重新启动；请重新测试声音通道",
                running=False,
            )

        def _on_output_endpoint_persisted(self) -> None:
            self._endpoint_diagnostics_refresh_pending = True
            QTimer.singleShot(0, self._try_pending_endpoint_diagnostics_refresh)

        def _try_pending_endpoint_diagnostics_refresh(self) -> None:
            if not self._endpoint_diagnostics_refresh_pending:
                return
            if (
                self._is_refreshing
                or self._vb_cable_test_running
                or self._driver_action_running
                or _diagnostics_shutdown_event.is_set()
            ):
                return
            self._endpoint_diagnostics_refresh_pending = False
            self.refreshDiagnostics()

        def _try_pending_bridge_diagnostics_refresh(self) -> None:
            if not self._bridge_diagnostics_refresh_pending:
                return
            if not self._settings_controller.bridgeConnected:
                self._bridge_diagnostics_refresh_pending = False
                return
            if (
                self._is_refreshing
                or self._vb_cable_test_running
                or _diagnostics_shutdown_event.is_set()
            ):
                return
            self._bridge_diagnostics_refresh_pending = False
            self.refreshDiagnostics()

        def _on_diagnostics_ready(self, report) -> None:
            """Delivered (cross-thread) once ``run_diagnostics()`` returns -
            or, if the background thread's own call raised something
            ``windows_diagnostics.run_diagnostics()``'s own per-check
            isolation did not anticipate (should be exceedingly rare now
            that every individual check is isolated - see
            ``windows_diagnostics._isolated()`` - but still possible, e.g.
            if constructing the report itself somehow failed), ``None``.

            XRBM-031 RETRY 1 item 2: a ``None`` report must never leave the
            PREVIOUS run's rows on screen looking current - stale green/red
            rows next to a page that silently failed to refresh would be
            actively misleading. Clear current results. The device page can
            explicitly label its last audio result alongside the failure.
            """

            if (getattr(self, "_diagnostics_selected_remote", self._settings_controller.activeRemoteKey)
                    != self._settings_controller.activeRemoteKey):
                self._is_refreshing = False
                self._invalidate_remote_check_results()
                self.isRefreshingChanged.emit()
                QTimer.singleShot(0, self.refreshDiagnostics)
                return
            if not self._endpoint_diagnostics_refresh_pending:
                if report is not None:
                    self._check_rows = [
                        _diagnostics_check_to_row(c) for c in report.checks
                    ]
                    self._last_device_audio_checks = [
                        row for row in self._check_rows if row["checkId"] in self._AUDIO_CHECK_IDS
                    ]
                    self._diagnostics_error_message = ""
                else:
                    self._check_rows = []
                    self._diagnostics_error_message = "检查失败，请点「重新检查」。"
            self._is_refreshing = False
            self.checkResultsChanged.emit()
            self.diagnosticsErrorMessageChanged.emit()
            self.isRefreshingChanged.emit()
            if self._bridge_diagnostics_refresh_pending:
                QTimer.singleShot(
                    0, self._try_pending_bridge_diagnostics_refresh
                )
            if self._endpoint_diagnostics_refresh_pending:
                QTimer.singleShot(
                    0, self._try_pending_endpoint_diagnostics_refresh
                )

        @staticmethod
        def _vb_cable_display_status(result) -> str:
            if result.result_code == "bridge_running":
                return "blocked"
            if result.result_code == "loopback_timeout":
                return "timeout"
            return result.status.value

        def _on_vb_cable_test_ready(self, result) -> None:
            if result is None:
                self._set_vb_cable_bridge_recovery_needed(False)
                self._set_vb_cable_test_state(
                    "fail",
                    "通道测试失败；未得到可信结果",
                    running=False,
                )
                return
            if isinstance(result, _VbCableTestWorkflowResult):
                if result.stop_error:
                    self._set_vb_cable_bridge_recovery_needed(False)
                    self._set_vb_cable_test_state(
                        "fail",
                        result.stop_error,
                        running=False,
                    )
                    self._settings_controller._refresh_bridge_status()
                    return
                if result.restart_skipped_for_exit:
                    self._set_vb_cable_bridge_recovery_needed(False)
                    self._set_vb_cable_test_state(
                        "unsupported",
                        "完全退出中，声音通道测试已停止，服务不再恢复",
                        running=False,
                    )
                    self._settings_controller._refresh_bridge_status()
                    return
                loopback_result = result.loopback_result
                restart_result = result.restart_result
                restart_ok = bool(
                    restart_result is not None
                    and restart_result.outcome
                    in {
                        bridge_launcher.LaunchOutcome.STARTED,
                        bridge_launcher.LaunchOutcome.ALREADY_RUNNING,
                    }
                )
                if result.bridge_was_running and not restart_ok:
                    self._set_vb_cable_bridge_recovery_needed(True)
                    recovery_text = (
                        settings_ui.describe_launch_result(restart_result)
                        if restart_result is not None
                        else "未得到启动结果"
                    )
                    loopback_text = (
                        loopback_result.detail
                        if loopback_result is not None
                        else "声音通道测试未得到可信结果"
                    )
                    self._set_vb_cable_test_state(
                        "fail",
                        f"{loopback_text} 遥控器服务未能自动恢复：{recovery_text}",
                        running=False,
                    )
                    self._settings_controller._refresh_bridge_status()
                    return
                self._set_vb_cable_bridge_recovery_needed(False)
                if loopback_result is None:
                    self._set_vb_cable_test_state(
                        "fail",
                        "声音通道测试失败；未得到可信结果"
                        + (
                            "；服务已自动恢复"
                            if result.bridge_was_running else ""
                        ),
                        running=False,
                    )
                else:
                    suffix = (
                        "；服务已自动恢复"
                        if result.bridge_was_running else ""
                    )
                    self._set_vb_cable_test_state(
                        self._vb_cable_display_status(loopback_result),
                        loopback_result.detail + suffix,
                        running=False,
                    )
                self._settings_controller._refresh_bridge_status()
                return
            self._set_vb_cable_bridge_recovery_needed(False)
            self._set_vb_cable_test_state(
                self._vb_cable_display_status(result),
                result.detail,
                running=False,
            )

        def _log_sound_channel_diagnostic(self, message: str, *args) -> None:
            try:
                if self._settings_controller._diagnostic_trace_enabled:
                    logging_setup.get_logger(self._config_root).info(
                        "sound channel diagnostic: " + message, *args
                    )
            except Exception:
                pass  # Logs must not stop the test or its service restoration.

        # -- properties ---------------------------------------------------

        def _get_check_results(self) -> List[dict]:
            return list(self._check_rows)

        checkResults = Property(list, _get_check_results, notify=checkResultsChanged)

        @Property(list, notify=checkResultsChanged)
        def lastDeviceAudioChecks(self) -> List[dict]:
            return list(self._last_device_audio_checks)

        def _get_is_refreshing(self) -> bool:
            return self._is_refreshing

        isRefreshing = Property(bool, _get_is_refreshing, notify=isRefreshingChanged)

        def _get_diagnostics_error_message(self) -> str:
            return self._diagnostics_error_message

        diagnosticsErrorMessage = Property(
            str, _get_diagnostics_error_message, notify=diagnosticsErrorMessageChanged
        )

        def _get_driver_status_message(self) -> str:
            return self._driver_status_message

        driverStatusMessage = Property(
            str, _get_driver_status_message, notify=driverStatusMessageChanged
        )

        def _get_driver_info_message(self) -> str:
            return self._driver_info_message

        driverInfoMessage = Property(
            str, _get_driver_info_message, notify=driverInfoMessageChanged
        )

        def _get_driver_error_message(self) -> str:
            return self._driver_error_message

        driverErrorMessage = Property(
            str, _get_driver_error_message, notify=driverErrorMessageChanged
        )

        driverActionRunning = Property(
            bool,
            lambda self: self._driver_action_running,
            notify=driverActionRunningChanged,
        )

        def _get_vb_cable_test_running(self) -> bool:
            return self._vb_cable_test_running

        vbCableTestRunning = Property(
            bool, _get_vb_cable_test_running, notify=vbCableTestChanged
        )

        def _get_vb_cable_test_status(self) -> str:
            return self._vb_cable_test_status

        vbCableTestStatus = Property(
            str, _get_vb_cable_test_status, notify=vbCableTestChanged
        )

        def _get_vb_cable_test_message(self) -> str:
            return self._vb_cable_test_message

        vbCableTestMessage = Property(
            str, _get_vb_cable_test_message, notify=vbCableTestChanged
        )

        def _get_vb_cable_bridge_recovery_needed(self) -> bool:
            return self._vb_cable_bridge_recovery_needed

        vbCableBridgeRecoveryNeeded = Property(
            bool,
            _get_vb_cable_bridge_recovery_needed,
            notify=vbCableBridgeRecoveryChanged,
        )

        # -- slots ----------------------------------------------------------

        def _emit_diagnostics_ready(self, report) -> None:
            """Thin wrapper around emitting ``_diagnosticsReady``, isolated
            into its own method purely so a test can inject a failure here
            (simulating a receiver/Qt runtime that is already mid-teardown)
            without needing to monkeypatch PySide6's own ``Signal``
            machinery directly. Never called if
            ``_diagnostics_shutdown_event`` is already set when the worker
            checks it - see ``refreshDiagnostics()``'s ``_run_in_background``
            below.
            """

            self._diagnosticsReady.emit(report)

        def _emit_vb_cable_test_ready(self, result) -> None:
            self._vbCableTestReady.emit(result)

        @Slot()
        def startInitialDiagnostics(self) -> None:
            if self._settings_controller.configurationReadOnly:
                return
            if self._check_rows or self._is_refreshing:
                return
            self.refreshDiagnostics()

        @Slot()
        def refreshDiagnostics(self) -> None:
            """Runs every check on a background thread. Repeated clicks
            while a check is already running are ignored outright (the
            guard below), so this can never start two overlapping workers -
            see the module docstring for the full thread-safety/lifecycle
            contract.

            Also refuses to start once process shutdown has begun
            (``_diagnostics_shutdown_event`` set - XRBM-031 RETRY 2): there
            would be nothing left alive to usefully receive this worker's
            result anyway, and starting one so late would only add another
            thread ``_shutdown_qt_settings_app_at_exit()``'s bounded join
            might not have time for.
            """

            if self._settings_controller.configurationReadOnly:
                self._diagnostics_error_message = "配置读取异常，请先导出日志排查；本次未启动设备检查。"
                self.diagnosticsErrorMessageChanged.emit()
                return
            if self._is_refreshing or self._vb_cable_test_running:
                return
            if _diagnostics_shutdown_event.is_set():
                return
            selected_remote = self._settings_controller.activeRemoteKey
            self._diagnostics_selected_remote = selected_remote
            try:
                saved_name, saved_host_api = self._saved_output_endpoint()
            except Exception:  # The settings file can become unreadable after the window opens.
                self._on_diagnostics_ready(None)
                return
            self._is_refreshing = True
            self.isRefreshingChanged.emit()

            def _run_in_background() -> None:
                try:
                    try:
                        report = windows_diagnostics.run_diagnostics(
                            saved_output_name=saved_name,
                            saved_output_host_api=saved_host_api,
                            selected_key=selected_remote,
                            # XRBM-035: the SAME event this module's
                            # shutdown helpers set - a discovery attempt
                            # still in flight when the settings window
                            # starts closing is now actually cancelled at
                            # the WinRT level (see
                            # windows_diagnostics._discover_candidates_
                            # cancellable()), not merely abandoned to run
                            # concurrently with interpreter shutdown.
                            cancel_event=_diagnostics_shutdown_event,
                        )
                    except Exception:  # noqa: BLE001 - never crash the worker thread
                        report = None
                    if _diagnostics_shutdown_event.is_set():
                        # Process shutdown began while this check was
                        # running (XRBM-031 RETRY 2) - the
                        # DiagnosticsController/Qt runtime this would emit
                        # into may already be mid-teardown by now. Skip the
                        # emit entirely rather than race it.
                        return
                    try:
                        self._emit_diagnostics_ready(report)
                    except Exception:  # noqa: BLE001 - a receiver/Qt runtime
                        # that is ALREADY tearing down despite the check
                        # just above (an inherent, disclosed narrowing-not-
                        # elimination of the race - see module docstring)
                        # must never crash this background thread; the
                        # registry cleanup below still runs regardless.
                        pass
                finally:
                    _forget_diagnostics_thread(threading.current_thread())

            thread = threading.Thread(target=_run_in_background, daemon=True)
            _remember_diagnostics_thread(thread)
            try:
                thread.start()
            except Exception:
                _forget_diagnostics_thread(thread)
                self._on_diagnostics_ready(None)

        @Slot()
        def testVbCableChannel(self) -> None:
            """Runs the active CABLE Input -> CABLE Output test on demand."""

            self._start_vb_cable_test(allow_bridge_restart=False)

        @Slot()
        def testVbCableChannelWithBridgeRestart(self) -> None:
            """Temporarily stop a running bridge, test, then restore it."""

            self._start_vb_cable_test(allow_bridge_restart=True)

        def _start_vb_cable_test(self, *, allow_bridge_restart: bool) -> None:

            if self._settings_controller.xiaomiButtonDriverBusy:
                self._set_vb_cable_test_state("fail", "请等待小米按键驱动切换完成。", running=False)
                return
            if self._settings_controller.configurationReadOnly:
                self._set_vb_cable_test_state(
                    "fail", "配置读取异常，本次未启动声音通道测试。", running=False,
                )
                return
            if self._vb_cable_test_running or self._is_refreshing:
                return
            if _diagnostics_shutdown_event.is_set():
                return
            if (
                self._settings_controller._application_exit_requested
                or self._settings_controller._application_exit_confirmed
                or self._settings_controller._application_exit_intent.is_set()
            ):
                return
            if bridge_launcher.in_process_bridge_cleanup_failed():
                self._set_vb_cable_test_state(
                    "fail", bridge_launcher.CLEANUP_FAILED_TEXT, running=False,
                )
                return
            if self._driver_action_running:
                self._set_vb_cable_test_state(
                    "fail",
                    "输出端点正在处理；完成后再测试声音通道",
                    running=False,
                )
                return
            if self._settings_controller._get_voice_hotkey_busy():
                self._set_vb_cable_test_state(
                    "fail",
                    "语音快捷键正在处理；完成后再测试声音通道",
                    running=False,
                )
                return
            if self._settings_controller._get_input_capture_in_use():
                self._set_vb_cable_test_state(
                    "fail",
                    "按键录入或检测正在进行；结束后再测试声音通道",
                    running=False,
                )
                return
            if self._settings_controller._endpoint_preflight_busy:
                self._set_vb_cable_test_state(
                    "fail",
                    "输出端点正在检查；完成后再测试声音通道",
                    running=False,
                )
                return
            if self._settings_controller._get_bridge_launch_busy():
                self._set_vb_cable_test_state(
                    "fail",
                    "服务正在启动；停止后再测试声音通道",
                    running=False,
                )
                return
            bridge_running = self._settings_controller._refresh_bridge_status()
            if bridge_running is None:
                self._set_vb_cable_test_state(
                    "unsupported",
                    "无法确认服务状态；为避免混入真实语音，未启动测试",
                    running=False,
                )
                return
            if bridge_running:
                if not allow_bridge_restart:
                    self._set_vb_cable_test_state(
                        "blocked",
                        "请先断开遥控器，或确认临时停止并自动恢复服务。",
                        running=False,
                    )
                    return

            try:
                saved_name, saved_host_api = self._saved_output_endpoint()
            except Exception:
                self._set_vb_cable_test_state(
                    "fail", "无法读取输出端点设置，请重试。", running=False,
                )
                return
            self._vb_cable_test_endpoint = (saved_name, saved_host_api)
            self._log_sound_channel_diagnostic(
                "phase=start bridge_was_running=%s restore_requested=%s",
                bool(bridge_running), bool(bridge_running and allow_bridge_restart),
            )
            _vb_cable_test_active_event.set()
            self._set_vb_cable_bridge_recovery_needed(False)
            self._set_vb_cable_test_state(
                "running",
                (
                    "正在停止服务；随后测试并自动恢复"
                    if bridge_running
                    else "正在发送测试信号；检查 CABLE Output"
                ),
                running=True,
            )

            def _run_in_background() -> None:
                try:
                    stop_error = ""
                    loopback_result = None
                    restart_result = None
                    bridge_stopped = False
                    restart_skipped_for_exit = False
                    if bridge_running:
                        try:
                            stop_result = bridge_control_windows.request_bridge_exit(reason="audio_test")
                        except Exception:  # noqa: BLE001 - keep the test retryable
                            stop_error = (
                                "无法临时停止遥控器服务；未运行声音通道测试"
                            )
                        else:
                            if not stop_result.stopped:
                                stop_error = stop_result.error or (
                                    "未能临时停止服务；未运行声音通道测试"
                                )
                            else:
                                bridge_stopped = True
                    try:
                        if (
                            not stop_error
                            and not _diagnostics_shutdown_event.is_set()
                            and not self._settings_controller._application_exit_intent.is_set()
                        ):
                            loopback_result = (
                                windows_diagnostics.check_vb_cable_loopback_isolated(
                                    saved_name,
                                    saved_host_api,
                                    cancel_event=_AnyEvent(
                                        _diagnostics_shutdown_event,
                                        self._settings_controller._application_exit_intent,
                                    ),
                                )
                            )
                    except Exception:  # noqa: BLE001 - never crash the worker thread
                        loopback_result = None
                    finally:
                        if bridge_stopped and (
                            not self._settings_controller._application_exit_intent.is_set()
                            and not _diagnostics_shutdown_event.is_set()
                        ):
                            try:
                                restart_result = (
                                    bridge_launcher.launch_in_process_bridge(
                                        launch_voice_program_on_start=False
                                    )
                                )
                            except bridge_launcher.BridgeLaunchConfigurationError as exc:
                                restart_result = bridge_launcher.LaunchResult(
                                    outcome=bridge_launcher.LaunchOutcome.LAUNCH_FAILED,
                                    command=(),
                                    error=type(exc).__name__,
                                )
                            except Exception as exc:  # noqa: BLE001 - report recovery failure
                                restart_result = bridge_launcher.LaunchResult(
                                    outcome=bridge_launcher.LaunchOutcome.LAUNCH_FAILED,
                                    command=(),
                                    error=type(exc).__name__,
                                )
                        elif bridge_stopped:
                            restart_skipped_for_exit = True
                    result = _VbCableTestWorkflowResult(
                        loopback_result=loopback_result,
                        bridge_was_running=bool(bridge_running),
                        stop_error=stop_error,
                        restart_result=restart_result,
                        restart_skipped_for_exit=restart_skipped_for_exit,
                    )
                    self._log_sound_channel_diagnostic(
                        "phase=finished bridge_stopped=%s stop_failed=%s "
                        "loopback_status=%s restore_outcome=%s exit_cancelled_restore=%s",
                        bridge_stopped, bool(stop_error),
                        getattr(getattr(loopback_result, 'status', None), 'value', 'unknown'),
                        getattr(getattr(restart_result, 'outcome', None), 'value', 'not_requested'),
                        restart_skipped_for_exit,
                    )
                    _vb_cable_test_active_event.clear()
                    if _diagnostics_shutdown_event.is_set():
                        return
                    try:
                        self._emit_vb_cable_test_ready(result)
                    except Exception:  # noqa: BLE001 - Qt may already be tearing down
                        pass
                finally:
                    _vb_cable_test_active_event.clear()
                    _forget_diagnostics_thread(threading.current_thread())

            thread = threading.Thread(target=_run_in_background, daemon=True)
            _remember_diagnostics_thread(thread)
            try:
                thread.start()
            except Exception:
                _forget_diagnostics_thread(thread)
                _vb_cable_test_active_event.clear()
                self._set_vb_cable_test_state(
                    "fail",
                    "无法启动 VB-CABLE 通道测试后台任务。",
                    running=False,
                )

        @Slot(result=bool)
        def selectDetectedCableInputAsOutput(self) -> bool:
            """Detect and save CABLE Input without blocking the Qt thread."""

            if (
                self._vb_cable_test_running
                or self._settings_controller.xiaomiButtonDriverBusy
                or self._driver_action_running
                or self._settings_controller._settings_save_busy
                or self._settings_controller._endpoint_preflight_busy
                or self._settings_controller._get_bridge_launch_busy()
                or self._settings_controller._get_voice_hotkey_busy()
                or _diagnostics_shutdown_event.is_set()
                or self._settings_controller._application_exit_requested
                or self._settings_controller._application_exit_intent.is_set()
                or self._settings_controller._application_exit_confirmed
            ):
                return False
            self._invalidate_vb_cable_test_result()
            self._set_driver_action_running(True)
            self._set_driver_info("正在检测并检查 CABLE Input…")

            def run() -> None:
                try:
                    endpoints = audio_output.enumerate_output_endpoints()
                    matches = [
                        endpoint
                        for endpoint in endpoints
                        if audio_output.is_cable_input_endpoint(endpoint.name)
                    ]
                    if not matches:
                        payload = (
                            None,
                            "未找到 CABLE Input；请安装 VB-CABLE 并重启电脑",
                        )
                    else:
                        try:
                            endpoint = audio_output.select_preferred_output_endpoint(
                                matches
                            )
                        except audio_output.AudioOutputUnavailableError:
                            payload = (
                                None,
                                f"找到 {len(matches)} 个 CABLE Input；"
                                "请在语音页的“输出端点”中选择",
                            )
                        else:
                            payload = (endpoint, "")
                except audio_output.AudioOutputUnavailableError:
                    payload = (None, "无法检测播放端点")
                except Exception:  # noqa: BLE001 - keep UI text sanitized
                    payload = (None, "播放端点检测失败")
                emitted = self._settings_controller._emit_background_result(
                    self._detectedEndpointReady,
                    payload,
                )
                if not emitted:
                    _driver_action_active_event.clear()

            try:
                self._settings_controller._start_background_task(
                    run, "detect-cable-output-endpoint"
                )
            except Exception:
                self._set_driver_action_running(False)
                self._set_driver_error("无法启动播放端点检测")
                return False
            return True

        def _on_detected_endpoint_ready(self, payload: object) -> None:
            if (
                _diagnostics_shutdown_event.is_set()
                or self._settings_controller._application_exit_intent.is_set()
                or self._settings_controller._application_exit_confirmed
            ):
                self._set_driver_action_running(False)
                return
            endpoint, message = payload
            if endpoint is None:
                self._set_driver_action_running(False)
                self._set_driver_error(str(message))
                return

            def finished(ok: bool, error: str) -> None:
                self._set_driver_action_running(False)
                if not ok:
                    self._set_driver_error(
                        "输出端点保存失败；"
                        + (error or "请在语音页重新选择")
                    )
                    return
                self._set_vb_cable_test_state("idle", "", running=False)
                self._set_driver_status(f"已保存输出端点：{endpoint.name}")

            try:
                accepted = self._settings_controller._select_and_persist_output_endpoint(
                    endpoint.name,
                    endpoint.host_api,
                    finished,
                    allow_driver_action=True,
                )
            except Exception:  # noqa: BLE001 - keep the async slot retryable
                accepted = False
            if not accepted and self._driver_action_running:
                self._set_driver_action_running(False)
                self._set_driver_error(
                    "输出端点保存失败；请在语音页重新选择"
                )

        @Slot()
        def launchVbCableSetup(self) -> None:
            """Launches the bundled VB-CABLE vendor setup UI with UAC. Only
            ever reached from a slot the QML page calls after its OWN
            explicit confirmation dialog (see DiagnosticsPage.qml) - never
            automatically on page load/refresh. Never reports installation
            as successful merely because the process launched; see
            vb_cable_bundle.py's module docstring for the full contract.
            """

            self._set_vb_cable_test_state("idle", "", running=False)
            try:
                vb_cable_bundle.prepare_and_launch_vendor_setup()
            except vb_cable_bundle.BundleNotFoundError as exc:
                self._set_driver_error(f"未找到随包的 VB-CABLE 安装包：{exc}")
            except vb_cable_bundle.UacCancelledError as exc:
                # Neutral/informational, never the success color (XRBM-031
                # RETRY 1 item 7): nothing was installed.
                self._set_driver_info(str(exc))
            except vb_cable_bundle.VbCableBundleError as exc:
                self._set_driver_error(f"启动 VB-CABLE 安装程序失败：{exc}")
            else:
                # Also neutral/informational, not the success color: only
                # that the vendor UI was launched, never a confirmed
                # install - that is only ever established later, by a
                # diagnostics recheck finding both endpoints present.
                self._set_driver_info(
                    "已启动 VB-CABLE 安装程序；完成安装并重启电脑后，请重新检查"
                )

    _qt_classes_cache = {
        # Keep the established cache key for tests/callers, but construct the
        # QWidget-capable application required by embedded element navigation.
        "QGuiApplication": QApplication,
        "QIcon": QIcon,
        "QQmlApplicationEngine": QQmlApplicationEngine,
        "QQuickStyle": QQuickStyle,
        "QQuickWindow": QQuickWindow,
        "QUrl": QUrl,
        "Qt": Qt,
        "qmlRegisterSingletonInstance": qmlRegisterSingletonInstance,
        "ButtonMappingModel": ButtonMappingModel,
        "SettingsController": SettingsController,
        "DiagnosticsController": DiagnosticsController,
    }
    return _qt_classes_cache


# QML module/type names for the two QML singletons below - never
# "controller"/"model" (see run_settings_window()'s registration call for
# why).
_QML_MODULE_URI = "OvbRc003Settings"
_QML_CONTROLLER_TYPE_NAME = "SettingsController"
_QML_MAPPING_MODEL_TYPE_NAME = "ButtonMappingModel"
_QML_DIAGNOSTICS_TYPE_NAME = "DiagnosticsController"  # XRBM-031


def run_settings_window(
    *, start_hidden: bool = False, start_bridge: bool = False
) -> int:
    """Builds and runs the Qt Quick/QML settings window. Blocks until the
    window is closed (``QGuiApplication.exec()``), then returns its exit
    code. Raises ``QtUnavailableError`` (via ``_load_qt_classes()``) if
    PySide6-Essentials is not installed, or if ``main.qml`` fails to load at
    all (e.g. a corrupted/incomplete frozen build missing its bundled qml/
    directory) - never silently opens a blank/broken window.
    """

    # Do this before starting any desktop workers or launching other programs.
    # Missing audio dependencies must not disable settings or ordinary buttons.
    try:
        audio_playback.load_audio_numpy()
    except Exception:
        pass  # The audio entry points report failures when audio is requested.
    classes = _load_qt_classes()
    QGuiApplication = classes["QGuiApplication"]
    QIcon = classes["QIcon"]
    QQmlApplicationEngine = classes["QQmlApplicationEngine"]
    QQuickStyle = classes["QQuickStyle"]
    QUrl = classes["QUrl"]
    qmlRegisterSingletonInstance = classes["qmlRegisterSingletonInstance"]
    ButtonMappingModel = classes["ButtonMappingModel"]
    SettingsController = classes["SettingsController"]
    DiagnosticsController = classes["DiagnosticsController"]

    # Windows 11 Fluent look (In-scope item 7/DESIGN_VARIANCE): QQuickStyle
    # must be set before the QGuiApplication/engine is constructed. Qt 6.7+
    # ships "FluentWinUI3" specifically to emulate the Windows 11 Fluent
    # design language for Qt Quick Controls; it renders (as a software
    # fallback, not native WinUI3) on non-Windows hosts too, which is what
    # this candidate's offscreen render/screenshot step below relies on.
    QQuickStyle.setStyle("FluentWinUI3")

    app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    _apply_application_identity(app)
    set_quit_on_last_window_closed = getattr(
        app, "setQuitOnLastWindowClosed", None
    )
    if callable(set_quit_on_last_window_closed):
        set_quit_on_last_window_closed(False)

    model = ButtonMappingModel()
    controller = SettingsController(
        model,
        start_hidden=start_hidden,
        start_bridge=start_bridge,
    )
    _connect_application_exit(app, controller)

    root_window = None
    display_recovery = None

    def update_application_icon() -> None:
        path = resources.find_app_icon(controller._tray_icon_state())
        if path is not None:
            _apply_application_icon(app, root_window, QIcon, path)

    update_application_icon()
    controller.trayStateChanged.connect(update_application_icon)
    diagnostics_controller = DiagnosticsController(
        controller,
        config.config_root(),
        auto_refresh=False,
    )

    # SettingsController has already started its endpoint/program status
    # workers here. Diagnostics are intentionally deferred until QML reports
    # its first frame, but may also exist before app.exec() returns. Every exit
    # path from this point therefore shares the same cleanup chain, including
    # engine.load() failures and an empty rootObjects() result.
    try:
        # Exposed to QML as SINGLETONS (resolved through the type/import
        # system at document-compile time), not as engine.rootContext()
        # context properties: a root-context property is resolved
        # dynamically through each QML object's context chain, and -
        # empirically, reproduced with a minimal isolated repro during this
        # task - a context property can observe a transient/incorrectly-null
        # value the first time it is read from a binding evaluated during a
        # child component's own construction (e.g. a ListView's
        # currentIndex binding, or any property evaluated inside a
        # ScrollView's deferred content), before every containing component
        # has finished having its own externally-supplied properties
        # assigned. A qmlRegisterSingletonInstance()-registered type has no
        # such hazard: every file that `import`s this module gets the exact
        # same already-fully-constructed instance immediately, with no
        # per-context propagation/ordering involved at all.
        qmlRegisterSingletonInstance(
            SettingsController,
            _QML_MODULE_URI,
            1,
            0,
            _QML_CONTROLLER_TYPE_NAME,
            controller,
        )
        qmlRegisterSingletonInstance(
            ButtonMappingModel,
            _QML_MODULE_URI,
            1,
            0,
            _QML_MAPPING_MODEL_TYPE_NAME,
            model,
        )
        qmlRegisterSingletonInstance(
            DiagnosticsController,
            _QML_MODULE_URI,
            1,
            0,
            _QML_DIAGNOSTICS_TYPE_NAME,
            diagnostics_controller,
        )

        engine = QQmlApplicationEngine()
        qml_dir = _qml_directory()
        engine.addImportPath(str(qml_dir))

        main_qml = qml_dir / "main.qml"
        root_window = _load_settings_root(engine, main_qml, QUrl.fromLocalFile(str(main_qml)))
        if isinstance(root_window, classes["QQuickWindow"]):
            # Let Qt rebuild graphics on the next show, keeping QML, the tray
            # and the running bridge alive while the window is hidden.
            root_window.setPersistentGraphics(False)
            root_window.setPersistentSceneGraph(False)
        update_application_icon()
        window_chrome_windows.apply_settings_window_chrome(root_window)

        # The real QML window and full-exit signal are ready here. Publish the
        # capability before optional element navigation startup, whose bounded
        # native hook waits must not make another version misclassify this copy.
        settings_window_hwnd = _settings_window_handle(root_window)
        controller._settings_window_hwnd = settings_window_hwnd
        single_instance.register_settings_window_restore_event(settings_window_hwnd)
        _mark_settings_window_for_activation(
            root_window,
            hwnd=settings_window_hwnd,
        )
        display_recovery = window_chrome_windows.watch_settings_display(
            app, root_window, settings_window_hwnd
        )

        if (
            sys.platform == "win32"
            and os.environ.get("RC003_DISABLE_LIVE_INPUT") != "1"
        ):
            try:
                navigation_runtime = (
                    element_navigation_runtime.start_embedded_element_navigation(
                        app
                    )
                )
            except Exception as exc:
                logging_setup.get_logger(config.config_root()).warning(
                    "element navigation unavailable in main process: %s",
                    type(exc).__name__,
                )
            else:
                element_navigation_control_windows.bind_embedded_element_navigation(
                    navigation_runtime
                )

        local_transcription.bind_feedback(controller.localVoiceFeedback.emit)
        if getattr(controller, "_single", None):
            try:
                controller._activate_standalone()
            except OSError:
                # The host handles failed activation and recovery. Do not hold
                # the application mutex here with a second error dialog.
                return 1
        return app.exec()
    finally:
        local_transcription.bind_feedback(None)
        try:
            if display_recovery is not None:
                display_recovery.close()
        except (RuntimeError, OSError):
            pass
        try:
            single_instance.release_settings_window_restore_event(
                controller._settings_window_hwnd
            )
        except Exception:
            # Notification cleanup must not skip input/audio shutdown.
            pass
        try:
            provider_settled = controller.shutdownForProcessExit()
            if not provider_settled:
                logging_setup.get_logger(config.config_root()).error(
                    "voice hotkey provider transaction did not settle before desktop shutdown"
                )
        finally:
            try:
                bridge_stopped = bridge_launcher.stop_in_process_bridge(reason="process_exit")
                if bridge_stopped is False:
                    logging_setup.get_logger(config.config_root()).error(
                        "in-process bridge did not stop before desktop shutdown"
                    )
            finally:
                try:
                    element_navigation_control_windows.shutdown_element_navigation()
                finally:
                    try:
                        # XRBM-035: called HERE, synchronously - whether
                        # app.exec() returned normally, engine.load() raised,
                        # rootObjects() was empty, input cleanup raised, or
                        # anything else in this block raised.
                        _shutdown_diagnostics_workers()
                    finally:
                        audio_playback.cleanup_retained_portaudio_test_resources(
                            blocking=False
                        )
