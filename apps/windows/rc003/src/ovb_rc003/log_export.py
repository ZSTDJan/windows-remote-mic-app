"""User-requested ZIP of existing diagnostic logs, never config or recordings."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import zipfile

from . import __version__, audio_output, diagnostic_trace, logging_setup
from .receiver_startup_errors import private_identity_pattern, redact_private_text

# Bound older logs from previous versions without changing the source files.
MAX_FILE_BYTES = 512 * 1024
_QUOTED_TEXT = re.compile(r'"[^"\\\r\n]*(?:\\.[^"\\\r\n]*)*"')


@dataclass(frozen=True)
class ExportResult:
    outcome: str
    path: Path | None = None
    file_count: int = 0
    incomplete: bool = False


def default_filename() -> str:
    return datetime.now().strftime('无线麦日志-%Y%m%d-%H%M%S.zip')


def _log_names() -> tuple[str, ...]:
    names = []
    for name, backups in ((logging_setup.LOG_FILENAME, logging_setup.LOG_BACKUP_COUNT),
                          (diagnostic_trace.TRACE_FILENAME, diagnostic_trace.TRACE_BACKUP_COUNT)):
        # Old-version history is read-only here; its writer retires it on rotation.
        retained = max(backups, logging_setup.LEGACY_LOG_BACKUP_COUNT)
        names.extend([name] + [f'{name}.{i}' for i in range(1, retained + 1)])
    helper = logging_setup.HID_HELPER_LOG_FILENAME
    return (*names, helper,
            *(f'{helper}.{i}' for i in range(1, logging_setup.HID_HELPER_LOG_BACKUP_COUNT + 1)),
            diagnostic_trace.REPORT_FILENAME)


def _snapshot(path: Path) -> tuple[bytes, dict]:
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode)
            or getattr(before, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError('unsupported_log_file')
    with path.open('rb') as source:
        opened = os.fstat(source.fileno())
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise OSError('log_replaced_during_open')
        limit = (diagnostic_trace.REPORT_MAX_BYTES
                 if path.name == diagnostic_trace.REPORT_FILENAME else MAX_FILE_BYTES)
        offset = max(0, opened.st_size - limit)
        source.seek(offset)
        content = source.read(min(opened.st_size, limit))
        after = os.fstat(source.fileno())
    # A truncated text log starts at its first complete line, not in a UTF-8 character.
    if offset and path.name != diagnostic_trace.REPORT_FILENAME:
        newline = content.find(b'\n')
        content = content[newline + 1:] if newline >= 0 else b''
    return content, dict(source_bytes=opened.st_size, exported_bytes=len(content),
                         truncated=bool(offset), modified_ns=opened.st_mtime_ns,
                         _identity=(opened.st_dev, opened.st_ino),
                         changed_during_read=(after.st_size, after.st_mtime_ns)
                         != (opened.st_size, opened.st_mtime_ns))


def _file_state(path: Path):
    """Compare names after the whole collection, including missing/new files."""
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return 'unreadable'
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    except FileNotFoundError:
        return 'missing'
    except OSError:
        return 'unreadable'


def _redact_snapshot(content: bytes) -> bytes:
    text = content.decode('utf-8', errors='replace')
    parts = []
    end = 0
    identities = private_identity_pattern()
    for match in _QUOTED_TEXT.finditer(text):
        parts.append(redact_private_text(text[end:match.start()], identities=identities))
        token = match.group()
        try:
            value = json.loads(token) if '\\' in token else token[1:-1]
        except ValueError:
            value = token[1:-1]  # Plain text log with an unescaped quoted path.
        masked = redact_private_text(value, identities=identities)
        parts.append(token if value == masked else json.dumps(masked, ensure_ascii=True))
        end = match.end()
    parts.append(redact_private_text(text[end:], identities=identities))
    return ''.join(parts).encode('utf-8')


def export_logs(destination: Path, *, root: Path | None = None,
                cancel: threading.Event | None = None, receiver_report: dict | None = None,
                overwrite: bool = True) -> ExportResult:
    """Write one ZIP for logs and optional on-demand diagnostics, without altering the logs."""
    destination = Path(destination)
    if (not destination.is_absolute() or destination.suffix.casefold() != '.zip'
            or (not overwrite and destination.exists())):
        return ExportResult('invalid_destination')
    cancelled = cancel.is_set if cancel is not None else lambda: False
    temporary = None
    try:
        if cancelled():
            return ExportResult('cancelled')
        directory = logging_setup.log_dir(root)
        from .raw_input_windows import snapshot_button_observations

        input_snapshot = snapshot_button_observations(directory)
        # Flush what already arrived; do not wait for the post-failure window.
        application_flushed = logging_setup.flush_application_logs(directory)
        diagnostic_flushed = diagnostic_trace.flush_diagnostic_logs(directory)
        report_flushed = diagnostic_trace.flush_fault_report(directory)
        # A rotation can move an already-read file into a later backup slot.
        # Retry the entire bounded collection once; never lock the live writers
        # or silently call an unstable second collection complete.
        for attempt in range(1, 3):
            records, captured, states = [], [], {}
            for name in _log_names():
                if cancelled():
                    return ExportResult('cancelled')
                try:
                    content, metadata = _snapshot(directory / name)
                except FileNotFoundError:
                    states[name] = 'missing'
                    records.append(dict(name=name, status='missing'))
                    continue
                except OSError:
                    states[name] = 'unreadable'
                    records.append(dict(name=name, status='unreadable'))
                    continue
                states[name] = (*metadata.pop('_identity'), metadata['source_bytes'], metadata['modified_ns'])
                records.append(dict(name=name, status='included', **metadata))
                captured.append((name, content))
            stable = all(_file_state(directory / name) == state for name, state in states.items())
            stable = stable and not any(r.get('changed_during_read') for r in records)
            if stable:
                break
        incomplete = input_snapshot['state'] == 'incomplete' or not all((application_flushed, diagnostic_flushed, report_flushed, stable)) or any(
            r['status'] == 'unreadable' or r.get('truncated') or r.get('changed_during_read')
            for r in records)
        has_logs = any(content for _, content in captured)
        if not has_logs and receiver_report is None:
            return ExportResult('read_failed' if incomplete else 'no_logs')
        if cancelled():
            return ExportResult('cancelled')
        manifest = dict(schema_version=1, app_version=__version__,
                        vb_cable_endpoints=audio_output.vb_cable_endpoint_presence(),
                        incomplete=incomplete, snapshot_stable=stable, snapshot_attempts=attempt,
                        fault_report_flushed=report_flushed,
                        application_log_flushed=application_flushed,
                        diagnostic_trace_flushed=diagnostic_flushed,
                        raw_input_snapshot=input_snapshot,
                        exported_at=datetime.now().astimezone().isoformat(),
                        snapshot='bounded_live_files_not_atomic', files=records,
                        includes_configuration=False, includes_recordings=False)
        manifest['diagnostic_coverage'] = diagnostic_trace.diagnostic_coverage(directory)
        manifest['diagnostic_coverage']['basic'] = logging_setup.application_log_health(directory)
        # Export can run in a different process, or after the service exited.
        # Do not treat absent live handlers as evidence of loss-free collection.
        persisted_health = None
        for name, content in captured:
            if name == diagnostic_trace.REPORT_FILENAME:
                try:
                    report = json.loads(content)
                    value = report.get('coverage_losses') if isinstance(report, dict) else None
                    if isinstance(value, dict):
                        persisted_health = {k: v for k, v in value.items()
                                            if k in {'basic_dropped', 'report_dropped', 'trace_dropped',
                                                     'basic_write_failed', 'trace_write_failed'}
                                            and type(v) in (int, bool) and 0 <= v <= 0x7fffffff}
                except (ValueError, UnicodeError):
                    pass
        manifest['diagnostic_coverage']['retained_report_losses'] = persisted_health
        if persisted_health and any(persisted_health.values()):
            incomplete = manifest['incomplete'] = True
        with tempfile.NamedTemporaryFile(prefix='.remote-mic-logs-', suffix='.tmp',
                                         dir=destination.parent, delete=False) as output:
            temporary = Path(output.name)
        with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            included = (row for row in records if row['status'] == 'included')
            for (name, content), row in zip(captured, included, strict=True):
                if cancelled():
                    return ExportResult('cancelled')
                content = _redact_snapshot(content)
                row['exported_bytes'] = len(content)
                archive.writestr(name, content)
            logs_incomplete = incomplete
            if receiver_report is not None and receiver_report['outcome'] != 'complete':
                incomplete = manifest['incomplete'] = True
            archive.writestr('export-info.json', json.dumps(manifest, ensure_ascii=False, indent=2))
            if receiver_report is not None:
                report = dict(receiver_report, logs_incomplete=logs_incomplete,
                              log_export='exported' if has_logs else 'read_failed' if logs_incomplete else 'no_logs')
                archive.writestr('receiver-startup-report.json', json.dumps(report, ensure_ascii=False, indent=2))
        if receiver_report is not None:
            with zipfile.ZipFile(temporary) as archive:
                if archive.testzip() is not None:
                    return ExportResult('write_failed')
        if cancelled():
            return ExportResult('cancelled')
        if overwrite:
            os.replace(temporary, destination)
        else:
            # Windows rename does not replace a destination created in the meantime.
            temporary.rename(destination)
        return ExportResult('exported', destination, len(captured) if has_logs else 0, incomplete)
    except (OSError, ValueError, zipfile.BadZipFile):
        return ExportResult('write_failed')
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def describe_result(result: ExportResult) -> str:
    if result.outcome == 'exported':
        note = '；部分日志未能完整保存或读取，详情见包内说明' if result.incomplete else ''
        return f'已导出 {result.file_count} 个日志文件：{result.path}{note}'
    return {
        'no_logs': '暂无可导出的日志。请先运行服务，复现问题后再导出。',
        'read_failed': '日志暂时无法读取，请稍后重试。',
        'invalid_destination': '请选择一个 ZIP 文件保存位置。',
        'cancelled': '已取消日志导出。',
        'write_failed': '日志导出失败，请检查保存位置是否可写、磁盘空间是否充足后重试。',
    }.get(result.outcome, '日志导出失败，请重试。')
