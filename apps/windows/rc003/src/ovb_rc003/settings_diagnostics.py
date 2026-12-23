"""Manage diagnostic logging, report export and support feedback."""

from __future__ import annotations

from pathlib import Path

from . import bridge_launcher, log_export, logging_setup


def initialize(ui) -> None:
    ui._log_export_busy = False
    ui._logExportReady.connect(ui._on_log_export_ready)


def set_diagnostic_trace_enabled(ui, enabled: bool) -> None:
    enabled = bool(enabled)
    if enabled == ui._diagnostic_trace_enabled:
        return
    if not ui._persist_desktop_behavior(
        "diagnostic_trace_enabled", enabled, page_index=ui._SUPPORT_PAGE_INDEX
    ):
        ui.desktopBehaviorChanged.emit()
        return
    ui._diagnostic_trace_enabled = enabled
    ui.desktopBehaviorChanged.emit()
    bridge_launcher.reload_in_process_bridge_settings()
    ui._set_error_message("", ui._SUPPORT_PAGE_INDEX)
    ui._set_status_message(
        "已开启诊断日志。" if enabled else "已关闭诊断日志。",
        ui._SUPPORT_PAGE_INDEX,
    )


def log_export_default_file() -> str:
    from PySide6.QtCore import QStandardPaths, QUrl

    folder = QStandardPaths.writableLocation(QStandardPaths.DesktopLocation)
    return QUrl.fromLocalFile(str(Path(folder or str(Path.home())) / log_export.default_filename())).toString()


def open_log_location(ui) -> bool:
    if ui._application_update_operation_blocked():
        return False
    result = logging_setup.open_log_location(ui._config_root)
    ui._set_error_message('', ui._SUPPORT_PAGE_INDEX)
    if result.outcome is logging_setup.LogOpenOutcome.OPENED:
        ui._set_status_message('已打开日志文件夹。', ui._SUPPORT_PAGE_INDEX)
        return True
    if result.outcome is logging_setup.LogOpenOutcome.DIRECTORY_MISSING:
        ui._set_status_message('日志文件夹尚未生成。请先运行服务。', ui._SUPPORT_PAGE_INDEX)
    else:
        ui._set_status_message('', ui._SUPPORT_PAGE_INDEX)
        ui._set_error_message('无法打开日志文件夹，请稍后重试。', ui._SUPPORT_PAGE_INDEX)
    return False


def report_support_project_opened(ui, opened: bool) -> None:
    ui._set_page_feedback(
        ui._SUPPORT_PAGE_INDEX,
        status="已打开项目主页。" if opened else "",
        error="" if opened else "无法打开项目主页，请检查系统默认浏览器后重试。",
    )


def export_logs(ui, selected_file: str) -> bool:
    from PySide6.QtCore import QUrl

    if ui._log_export_busy or ui._application_update_operation_blocked():
        return False
    if not selected_file:
        return False
    url = QUrl(selected_file)
    if not url.isLocalFile():
        ui._set_error_message('请选择一个 ZIP 文件保存位置。', ui._SUPPORT_PAGE_INDEX)
        return False
    destination = Path(url.toLocalFile())
    ui._log_export_busy = True
    ui.logExportBusyChanged.emit()
    ui._set_error_message('', ui._SUPPORT_PAGE_INDEX)
    ui._set_status_message('正在生成诊断报告…', ui._SUPPORT_PAGE_INDEX)

    def run() -> None:
        try:
            from . import receiver_startup_report

            result = receiver_startup_report.collect(
                destination, root=ui._config_root, cancel=ui._background_shutdown_event,
                overwrite=True, discard_on_cancel=True,
            )
        except Exception:
            result = log_export.ExportResult('write_failed')
        ui._emit_background_result(ui._logExportReady, result)
    try:
        ui._start_background_task(run, 'remote-mic-log-export')
    except Exception:
        ui._on_log_export_ready(log_export.ExportResult('write_failed'))
        return False
    return True


def on_log_export_ready(ui, result: log_export.ExportResult) -> None:
    if ui._background_shutdown_event.is_set():
        return
    ui._log_export_busy = False
    ui.logExportBusyChanged.emit()
    if result.outcome == 'exported':
        note = '；部分诊断未能完整收集，详情见包内说明' if result.incomplete else ''
        if not result.file_count:
            note += '；暂无运行日志'
        message = f'已导出诊断报告：{result.path}{note}'
    else:
        message = log_export.describe_result(result)
    if result.outcome in {'exported', 'cancelled'}:
        ui._set_page_feedback(ui._SUPPORT_PAGE_INDEX, status=message, error='')
    else:
        ui._set_page_feedback(ui._SUPPORT_PAGE_INDEX, status='', error=message)
