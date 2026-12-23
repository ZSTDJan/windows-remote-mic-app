"""Coordinate update checks, downloads and actions on the standalone session."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from . import (
    __version__,
    application_update,
    settings_update_tasks,
    shell_targets,
    standalone_windows,
    startup_windows,
)
from .settings_operations import _driver_action_active_event, _vb_cable_test_active_event


def connect_signals(ui) -> None:
    ui._applicationUpdateCheckReady.connect(
        ui._on_application_update_check_ready
    )
    ui._applicationUpdateDownloadReady.connect(
        ui._on_application_update_download_ready
    )
    ui._applicationUpdateProgressReady.connect(
        ui._on_application_update_progress_ready
    )


def initialize(ui) -> None:
    from PySide6.QtCore import QTimer

    ui._application_update_state = "idle"
    ui._application_update_message = ""
    ui._application_update_release_notes = ""
    ui._application_update_release_url = application_update.RELEASES_PAGE_URL
    ui._application_update_release = None
    ui._application_update_available = False
    ui._application_update_check_busy = False
    ui._application_update_check_silent = False
    ui._application_update_startup_attempted = False
    ui._application_update_download_busy = False
    ui._application_update_download_cancel_event = None
    ui._application_update_package_name = ""
    ui._application_update_package_size = 0
    ui._application_update_download_received = 0
    ui._application_update_download_path = ""
    ui._automatic_download = False
    ui._auto_resume_after = 0.0
    ui._idle_probe_pending = False
    ui._restart_after_stop = False
    ui._uninstall_after_stop = False
    if ui._single:
        ui._idleDownloadReady.connect(ui._on_idle_download_ready)
        ui._idle_timer = QTimer(ui)
        ui._idle_timer.setInterval(5000)
        ui._idle_timer.timeout.connect(ui._poll_idle_download)
        ui._removal_timer = QTimer(ui)
        ui._removal_timer.setInterval(250)
        ui._removal_timer.timeout.connect(ui._poll_removal)


def entry_command(ui):
    return startup_windows.command_line([ui._single.entry, startup_windows.BACKGROUND_START_FLAG])


def activate_standalone(ui):
    ui._single.activate()
    if not ui.configurationReadOnly:
        startup_windows.rebind_owned_frozen_startup(
            executable=ui._single.entry, previous_entry=ui._single.previous)
        ui._launch_at_login = startup_windows.read_startup_state(
            expected_command=ui._entry_command()).enabled
        ui.desktopBehaviorChanged.emit()
    ui._idle_timer.start()
    ui.startBridgeOnApplicationStart()


def standalone_busy(ui):
    return (ui._application_update_operation_blocked() or ui.voiceRuntimeBusy
            or ui.inputCaptureInUse or ui._settings_save_busy or ui._log_export_busy
            or ui._local_components.busy
            or ui._remote_selection_busy or ui._remote_scan_busy or ui._voice_hotkey_busy
            or ui._endpoint_preflight_busy or ui._hid_helper_repair_busy
            or ui._get_bridge_launch_busy() or ui._bridge_recovery_running
            or _vb_cable_test_active_event.is_set() or _driver_action_active_event.is_set())


def set_auto_download(ui, enabled):
    if not ui._single:
        return
    try:
        ui._single.set_auto(enabled)
        ui._auto_resume_after = 0.0
        if not enabled and ui._automatic_download:
            ui._application_update_download_cancel_event.set()
    except OSError:
        ui._set_error_message("无法保存自动下载设置。", ui._DEVICE_PAGE_INDEX)
    ui.applicationUpdateChanged.emit()


def poll_idle_download(ui):
    if ui._single.removal:
        return
    if ui._standalone_busy():
        # A busy tick is not a completion signal from the network probe.
        _pause_automatic_download(ui)
        return
    if (not ui.autoDownloadEnabled or ui._idle_probe_pending
            or time.monotonic() < ui._auto_resume_after
            or not (ui.applicationUpdateCanDownload or ui._automatic_download)):
        return
    ui._idle_probe_pending = True

    def probe():
        ui._emit_background_result(ui._idleDownloadReady, standalone_windows.can_download_idle())

    try:
        ui._start_background_task(probe, "remote-mic-idle-network")
    except RuntimeError:
        ui._idle_probe_pending = False


def _pause_automatic_download(ui):
    if ui._automatic_download and ui._application_update_download_cancel_event:
        ui._application_update_download_cancel_event.set()


def on_idle_download_ready(ui, idle):
    ui._idle_probe_pending = False
    if not idle or ui._standalone_busy() or ui._single.removal or not ui.autoDownloadEnabled:
        _pause_automatic_download(ui)
    elif ui.applicationUpdateCanDownload and time.monotonic() >= ui._auto_resume_after:
        _download_update(ui, automatic=True)


def confirm_standalone_update(ui, later):
    if not ui._single or ui.applicationUpdateState != "downloaded":
        return False
    if not later and (ui._standalone_busy() or ui.settingsDirty or ui._single.removal):
        ui._application_update_message = "请先保存设置，结束语音、按键检测或设备操作。"
        ui.applicationUpdateChanged.emit()
        return False
    try:
        ui._single.approve(ui._application_update_release, later)
    except OSError:
        ui._application_update_message = "找不到原 EXE 或更新包，请从下载的 EXE 重新打开。"
        ui.applicationUpdateChanged.emit()
        return False
    ui._restart_after_stop = not later
    if later:
        ui._application_update_message = "下次完全退出后重新启动时更新。"
    ui.applicationUpdateChanged.emit()
    return True


def cancel_scheduled_update(ui):
    if ui.updateScheduled:
        try:
            ui._single.cancel_approval()
            ui._application_update_message = "已取消下次启动更新，当前版本会继续使用。"
        except OSError:
            ui._application_update_message = "无法取消已确认的更新。"
        ui.applicationUpdateChanged.emit()


def request_uninstall(ui):
    if not ui._single or ui._single.removal:
        return
    if ui._standalone_busy() or ui.settingsDirty or ui.applicationUpdateBusy:
        ui._set_error_message("请先保存设置，结束语音、下载或设备操作。", ui._SUPPORT_PAGE_INDEX)
        return
    try:
        ui._single.ask_uninstall()
        ui._removal_timer.start()
    except OSError:
        ui._set_error_message("无法打开卸载程序。", ui._SUPPORT_PAGE_INDEX)


def cancel_removal(ui):
    ui._single.cancel_removal()
    ui._removal_timer.start()


def poll_removal(ui):
    try:
        confirmed = ui._single.uninstall_confirmed()
    except OSError:
        ui._cancel_removal()
        return
    if confirmed or ui._single.removal is None:
        ui._removal_timer.stop()
    if confirmed:
        if ui._standalone_busy() or ui.settingsDirty:
            ui._set_error_message("当前有操作未结束，已取消卸载。", ui._SUPPORT_PAGE_INDEX)
            ui._cancel_removal()
            return
        ui.standaloneRemovalRequested.emit()


def allow_standalone_removal(ui, allowed):
    if not ui._single:
        return
    ui._uninstall_after_stop = bool(allowed)
    if not allowed:
        ui._cancel_removal()


def application_update_operation_blocked(ui) -> bool:
    return bool(
        ui._background_shutdown_event.is_set()
        or ui._application_exit_requested
        or ui._application_exit_intent.is_set()
        or ui._application_exit_confirmed
    )


def _application_update_result_discarded(ui) -> bool:
    return bool(
        ui._background_shutdown_event.is_set()
        or ui._application_exit_confirmed
    )


def _application_update_package_kind(ui):
    return (
        application_update.PackageKind.INSTALLER
        if ui._hid_helper_installed_distribution
        else application_update.PackageKind.PORTABLE
    )


def set_application_update_release(ui, release) -> None:
    ui._application_update_release = release
    ui._application_update_release_url = release.release_url
    ui._application_update_release_notes = (
        release.notes or "暂无更新说明。"
    )
    package = release.package_for(_application_update_package_kind(ui))
    ui._application_update_package_name = package.name
    ui._application_update_package_size = package.size
    ui._application_update_download_received = 0
    ui._application_update_download_path = ""


def check_for_application_update(ui) -> bool:
    return _start_application_update_check(ui, silent=False)


def check_for_application_update_on_startup(ui) -> bool:
    if ui._application_update_startup_attempted:
        return False
    ui._application_update_startup_attempted = True
    # Never clear a result or download initiated by the user before the
    # delayed startup check. The next application start can try again.
    if ui._application_update_state != "idle":
        return False
    return _start_application_update_check(ui, silent=True)


def show_application_update(ui) -> bool:
    if ui._application_update_operation_blocked():
        return False
    ui.applicationUpdateDialogRequested.emit()
    return True


def _start_application_update_check(ui, *, silent: bool) -> bool:
    if (
        ui._application_update_check_busy
        or ui._application_update_download_busy
        or ui._application_update_operation_blocked()
    ):
        return False

    ui._application_update_check_busy = True
    ui._application_update_check_silent = silent
    ui._application_update_available = False
    ui._application_update_state = "checking"
    ui._application_update_message = "正在检查 GitHub 更新…"
    ui._application_update_release_notes = ""
    ui._application_update_release_url = application_update.RELEASES_PAGE_URL
    ui._application_update_release = None
    ui._application_update_package_name = ""
    ui._application_update_package_size = 0
    ui._application_update_download_received = 0
    ui._application_update_download_path = ""
    if not silent:
        ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_status_message(
            "正在检查 GitHub 更新…", ui._DEVICE_PAGE_INDEX
        )
    ui.applicationUpdateChanged.emit()

    def run() -> None:
        payload, check_catalog = settings_update_tasks.check(
            session=ui._single, cache=ui._config_root / "updates", silent=silent, version=__version__,
        )
        ui._emit_background_result(
            ui._applicationUpdateCheckReady, payload
        )
        if check_catalog:
            for catalog in ui._voice_catalogs:
                revision = catalog.current.revision
                result = catalog.refresh(ui._background_shutdown_event)
                if catalog.current.revision != revision:
                    ui._emit_background_result(ui._voiceCatalogChanged, catalog.scope)
                if result == "rate_limited":
                    break

    try:
        ui._start_background_task(run, "remote-mic-update-check")
    except Exception:
        ui._application_update_check_busy = False
        ui._application_update_check_silent = False
        if silent:
            ui._application_update_state = "idle"
            ui._application_update_message = ""
            ui.applicationUpdateChanged.emit()
            return False
        ui._application_update_state = "check_error"
        ui._application_update_message = "无法启动更新检查后台任务。"
        ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_error_message(
            ui._application_update_message, ui._DEVICE_PAGE_INDEX
        )
        ui.applicationUpdateChanged.emit()
        ui.applicationUpdateDialogRequested.emit()
        return False
    return True


def on_application_update_check_ready(ui, payload: object) -> None:
    if _application_update_result_discarded(ui):
        return
    succeeded, value = payload
    silent = ui._application_update_check_silent
    ui._application_update_check_silent = False
    ui._application_update_check_busy = False
    if silent and (
        not succeeded or value is None
        or value.outcome is not application_update.UpdateCheckOutcome.UPDATE_AVAILABLE
    ):
        ui._application_update_state = "idle"
        ui._application_update_message = ""
        ui.applicationUpdateChanged.emit()
        return
    if not succeeded:
        ui._application_update_available = False
        ui._application_update_state = "check_error"
        ui._application_update_message = str(value)
        ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_error_message(
            f"检查更新失败：{value}", ui._DEVICE_PAGE_INDEX
        )
        ui.applicationUpdateChanged.emit()
        if not ui._application_update_operation_blocked():
            ui.applicationUpdateDialogRequested.emit()
        return

    result = value
    ui._set_application_update_release(result.release)
    if not silent:
        ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    if (
        result.outcome
        is application_update.UpdateCheckOutcome.UPDATE_AVAILABLE
    ):
        ui._application_update_available = True
        ui._application_update_state = "available"
        ui._application_update_message = (
            f"发现新版本 {result.release.version.text}。"
        )
        if ui._single and ui._single.ready:
            ui._application_update_available = False
            ui._application_update_state = "downloaded"
            ui._application_update_download_received = ui._application_update_package_size
            ui._application_update_message = ("下次完全退出后重新启动时更新。" if ui.updateScheduled
                                                else "更新包已校验，确认后才会替换当前 EXE。")
    elif result.outcome is application_update.UpdateCheckOutcome.CURRENT:
        ui._application_update_available = False
        ui._application_update_state = "current"
        ui._application_update_message = "当前已是最新版本。"
    else:
        ui._application_update_available = False
        ui._application_update_state = "local_newer"
        ui._application_update_message = (
            "当前版本比 GitHub 上可下载的版本更新。"
        )
    if not silent:
        ui._set_status_message(
            ui._application_update_message, ui._DEVICE_PAGE_INDEX
        )
    ui.applicationUpdateChanged.emit()
    if not ui._application_update_operation_blocked():
        if silent:
            ui.applicationUpdateNotificationRequested.emit(
                ui._application_update_message if ui._single else
                f"发现新版本 {result.release.version.text}，点击查看并下载。"
            )
        else:
            ui.applicationUpdateDialogRequested.emit()


def download_application_update(ui) -> bool:
    return _download_update(ui, automatic=False)


def _download_update(ui, *, automatic):
    from PySide6.QtCore import QStandardPaths

    if (
        not ui._application_update_available
        or ui._application_update_release is None
        or ui._application_update_check_busy
        or ui._application_update_download_busy
        or ui._application_update_operation_blocked()
    ):
        return False

    release = ui._application_update_release
    package_kind = _application_update_package_kind(ui)
    desktop = None if ui._single else QStandardPaths.writableLocation(QStandardPaths.DesktopLocation)
    cancel_event = threading.Event()
    ui._application_update_download_cancel_event = cancel_event
    ui._automatic_download = automatic
    ui._application_update_download_busy = True
    ui._application_update_state = "downloading"
    ui._application_update_message = (
        f"正在下载{ui.applicationUpdatePackageKindText}…"
    )
    ui._application_update_download_received = 0
    ui._application_update_download_path = ""
    ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    ui._set_status_message(
        ui._application_update_message, ui._DEVICE_PAGE_INDEX
    )
    ui.applicationUpdateChanged.emit()

    def report_progress(received: int, total: int) -> None:
        if not ui._emit_background_result(
            ui._applicationUpdateProgressReady,
            (int(received), int(total)),
        ):
            cancel_event.set()

    def run() -> None:
        payload = settings_update_tasks.download(
            session=ui._single, cache=ui._config_root / "updates", release=release,
            package_kind=package_kind, desktop=desktop, cancel_event=cancel_event, progress=report_progress,
        )
        ui._emit_background_result(
            ui._applicationUpdateDownloadReady, payload
        )

    try:
        ui._start_background_task(run, "remote-mic-update-download")
    except Exception:
        cancel_event.set()
        ui._automatic_download = False
        ui._application_update_download_cancel_event = None
        ui._application_update_download_busy = False
        ui._application_update_state = "download_error"
        ui._application_update_message = "无法启动更新下载后台任务。"
        ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_error_message(
            ui._application_update_message, ui._DEVICE_PAGE_INDEX
        )
        ui.applicationUpdateChanged.emit()
        return False
    return True


def on_application_update_progress_ready(ui, payload: object) -> None:
    if (
        not ui._application_update_download_busy
        or _application_update_result_discarded(ui)
    ):
        return
    received, total = payload
    if int(total) != ui._application_update_package_size:
        return
    ui._application_update_download_received = max(
        0, min(int(received), ui._application_update_package_size)
    )
    ui.applicationUpdateChanged.emit()


def on_application_update_download_ready(ui, payload: object) -> None:
    if _application_update_result_discarded(ui):
        return
    succeeded, value = payload
    automatic = ui._automatic_download
    ui._automatic_download = False
    ui._application_update_download_busy = False
    ui._application_update_download_cancel_event = None
    if not succeeded:
        if isinstance(
            value, application_update.ApplicationUpdateCancelled
        ):
            ui._application_update_state = "available"
            ui._application_update_message = ("自动下载已暂停，进度已保留。" if automatic
                                                else "下载已取消，可以稍后重试。")
            ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
            ui._set_status_message(
                ui._application_update_message, ui._DEVICE_PAGE_INDEX
            )
        else:
            ui._application_update_state = "download_error"
            ui._auto_resume_after = float("inf")
            ui._application_update_message = str(value)
            ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
            ui._set_error_message(
                f"下载更新失败：{value}", ui._DEVICE_PAGE_INDEX
            )
        ui.applicationUpdateChanged.emit()
        return

    result = value
    ui._application_update_available = False
    ui._application_update_state = "downloaded"
    ui._application_update_download_received = (
        ui._application_update_package_size
    )
    ui._application_update_download_path = str(result.path)
    if ui._single:
        ui._application_update_message = "更新包已校验，确认后才会替换当前 EXE。"
        ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_status_message(ui._application_update_message, ui._DEVICE_PAGE_INDEX)
        ui.applicationUpdateChanged.emit()
        if not ui._application_update_operation_blocked():
            ui.applicationUpdateNotificationRequested.emit("新版已下载，点击选择更新时间。")
        return
    if result.package_kind is application_update.PackageKind.INSTALLER:
        ui._application_update_message = (
            "更新包已保存到桌面并通过校验。请先完全退出无线麦，再在文件夹中"
            "手动运行安装器；程序不会自动安装。"
        )
    else:
        ui._application_update_message = (
            "便携版已保存到桌面并通过校验。请先完全退出当前版本，再解压到"
            "新的文件夹使用；程序不会覆盖现有目录。"
        )
    ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    ui._set_status_message(
        "更新包已保存到桌面并通过校验。", ui._DEVICE_PAGE_INDEX
    )
    ui.applicationUpdateChanged.emit()


def cancel_application_update_download(ui) -> bool:
    cancel_event = ui._application_update_download_cancel_event
    if not ui._application_update_download_busy or cancel_event is None:
        return False
    if ui._single:
        ui._auto_resume_after = float("inf")
    cancel_event.set()
    ui._application_update_message = "正在取消下载…"
    ui.applicationUpdateChanged.emit()
    return True


def open_application_update_release(ui) -> bool:
    target = ui._application_update_release_url
    result = shell_targets.open_external_target(target)
    ui._report_external_target(result, ui._DEVICE_PAGE_INDEX)
    return result.outcome is shell_targets.ExternalTargetOutcome.OPENED


def open_downloaded_application_update(ui) -> bool:
    package_path = (
        Path(ui._application_update_download_path)
        if ui._application_update_download_path
        else None
    )
    if package_path is None or not package_path.is_file():
        ui._application_update_available = (
            ui._application_update_release is not None
        )
        ui._application_update_state = "download_error"
        ui._application_update_message = (
            "已下载的更新包不存在，请重新下载。"
        )
        ui._application_update_download_received = 0
        ui._application_update_download_path = ""
        ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_error_message(
            ui._application_update_message, ui._DEVICE_PAGE_INDEX
        )
        ui.applicationUpdateChanged.emit()
        return False
    result = shell_targets.open_external_target(str(package_path.parent))
    ui._report_external_target(result, ui._DEVICE_PAGE_INDEX)
    return result.outcome is shell_targets.ExternalTargetOutcome.OPENED
