"""macOS BTLEServer 统一日志按键恢复（针对 Chromecast 遥控器固件 26.7 短包问题）。

部分 Chromecast Voice Remote（G9N9N 固件 26.7）的 HID Report Map 声明 2 字节输入报告，
但单键按下/松开仅发 1 字节。macOS ``BTLEServer`` 在把报告送达 ``IOHIDManager`` 之前
会按长度校验丢弃短包，但仍会在 Debug 级别打印：

    bluetoothd: Dispatching GATT indication for device "<UUID>" to session "com.apple.BTLEServer-..."
    BTLEServer: Updated input report for ID #1: {length = 1, bytes = 0x07}

本模块提供一个最小权限的 ``.mobileconfig`` 描述文件生成器（仅作用于
``com.apple.bluetooth`` 子系统、``Persist = Off`` 不落盘），并在用户手动安装且
开启 ``options.bt_log_recovery`` 后，通过 ``/usr/bin/log stream`` 在内存中解析并
严格按目标外设 UUID 归属恢复按键事件。不修改系统安全设置、不写原始载荷到磁盘。
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, FrozenSet, List, Optional, Tuple

from . import devices

PROFILE_IDENTIFIER = "com.remotemic.bluetooth-logging"
PROFILE_FILENAME = "RemoteMic-BluetoothLogging.mobileconfig"
DEFAULT_PROFILE_PATH = (
    Path.home() / "Library" / "Application Support" / "RemoteMic" / PROFILE_FILENAME
)
LOG_PREDICATE = (
    '(process == "BTLEServer" AND eventMessage CONTAINS "Updated input report") '
    'OR (process == "bluetoothd" AND eventMessage CONTAINS "Dispatching GATT")'
)

_DISPATCH_RE = re.compile(
    r'Dispatching GATT (?:indication|notification) for device "([0-9A-Fa-f-]+)" to session "([^"]+)"'
)
_REPORT_RE = re.compile(r"Updated input report for ID #(\d+)\s*:\s*(.+)")
_NS_DATA_BRACE_RE = re.compile(r"\{length\s*=\s*\d+,\s*bytes\s*=\s*0x([0-9a-fA-F]+)\}")
_NS_DATA_ANGLE_RE = re.compile(r"<([0-9a-fA-F\s]+)>")


def render_logging_profile() -> str:
    """生成仅针对 ``com.apple.bluetooth`` 的最小权限调试日志描述文件（XML plist）。"""

    payload = {
        "PayloadContent": [
            {
                "PayloadDisplayName": "com.apple.bluetooth 调试日志",
                "PayloadEnabled": True,
                "PayloadIdentifier": f"{PROFILE_IDENTIFIER}.system-logging",
                "PayloadType": "com.apple.system.logging",
                "PayloadUUID": "B9D3F701-5F8E-4D3C-8B72-4F8E3C201AB2",
                "PayloadVersion": 1,
                "Subsystems": {
                    "com.apple.bluetooth": {
                        "DEFAULT-OPTIONS": {
                            "Enable-Private-Data": True,
                            "Level": {
                                "Enable": "Debug",
                                "Persist": "Off",
                            },
                        }
                    }
                },
            }
        ],
        "PayloadDescription": (
            "仅对 com.apple.bluetooth 开启调试和私有数据可见（不落盘），"
            "用于恢复 Chromecast 遥控器（固件 26.7）被 macOS 拦截的单键 HID 报告。"
            "可随时在系统设置 → 通用 → 设备管理中删除。"
        ),
        "PayloadDisplayName": "RemoteMic 蓝牙按键兼容日志",
        "PayloadIdentifier": PROFILE_IDENTIFIER,
        "PayloadRemovalDisallowed": False,
        "PayloadScope": "System",
        "PayloadType": "Configuration",
        "PayloadUUID": "A8C2E6F0-4E7D-4C2B-9A61-3E7D2B1F09A1",
        "PayloadVersion": 1,
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def write_logging_profile(path: Optional[Path] = None) -> Path:
    """把 ``.mobileconfig`` 描述文件写入磁盘并返回路径。"""

    target = Path(path) if path else DEFAULT_PROFILE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_logging_profile(), encoding="utf-8")
    return target


def parse_dispatch_line(message: str) -> Optional[Tuple[str, str]]:
    """解析 ``bluetoothd`` 的 GATT 分发行；仅保留发往 ``BTLEServer`` 的会话。"""

    match = _DISPATCH_RE.search(message)
    if match is None:
        return None
    device_uuid, session = match.group(1), match.group(2)
    if "btleserver" not in session.lower():
        return None
    return device_uuid.upper(), session


def parse_input_report_line(message: str) -> Optional[Tuple[int, Optional[bytes], bool]]:
    """解析 ``BTLEServer`` 的 HID 输入报告行。

    返回 ``(report_id, payload, is_private)``；无法识别返回 ``None``。
    """

    match = _REPORT_RE.search(message)
    if match is None:
        return None
    report_id = int(match.group(1))
    value = match.group(2).strip()
    if "<private>" in value:
        return report_id, None, True

    brace_match = _NS_DATA_BRACE_RE.search(value)
    if brace_match is not None:
        hex_str = brace_match.group(1)
        if len(hex_str) % 2 == 1:
            hex_str = "0" + hex_str
        return report_id, bytes.fromhex(hex_str), False

    angle_match = _NS_DATA_ANGLE_RE.search(value)
    if angle_match is not None:
        clean = "".join(angle_match.group(1).split())
        if clean:
            if len(clean) % 2 == 1:
                clean = "0" + clean
            return report_id, bytes.fromhex(clean), False

    return None


def _parse_event_timestamp(record: dict) -> float:
    """从 ``log stream --style ndjson`` 记录里提取秒级时间戳。"""

    raw_ts = record.get("timestamp")
    if isinstance(raw_ts, str) and raw_ts:
        # macOS ndjson 常见格式: "2026-12-26 15:46:18.873000+0800"
        candidate = raw_ts.strip()
        try:
            return datetime.strptime(candidate, "%Y-%m-%d %H:%M:%S.%f%z").timestamp()
        except ValueError:
            try:
                return datetime.fromisoformat(candidate.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
    return time.time()


class ReportAttributor:
    """把 ``BTLEServer`` 输入报告按时间窗严格归属到目标 BLE 设备 UUID。"""

    def __init__(
        self,
        window_before: float = 0.200,
        window_after: float = 0.030,
        dispatch_retention: float = 1.0,
        pending_retention: float = 0.1,
        max_pending: int = 8,
    ) -> None:
        self.window_before = window_before
        self.window_after = window_after
        self.dispatch_retention = dispatch_retention
        self.pending_retention = pending_retention
        self.max_pending = max_pending
        self._dispatches: List[Tuple[float, str]] = []
        self._pending: List[Tuple[float, int, bytes]] = []

    def clear(self) -> None:
        self._dispatches.clear()
        self._pending.clear()

    def _prune(self, now: float) -> None:
        self._dispatches = [
            item for item in self._dispatches if now - item[0] <= self.dispatch_retention
        ]
        self._pending = [
            item for item in self._pending if now - item[0] <= self.pending_retention
        ]

    def _decode_for_target(self, report_id: int, payload: bytes) -> Optional[FrozenSet[str]]:
        if report_id != 1 or not (1 <= len(payload) <= 2):
            return None
        try:
            return devices.decode_chromecast_buttons(payload)
        except devices.ReportDecodeError:
            return None

    def _match_dispatch(self, ts: float, target_upper: str) -> Optional[bool]:
        """在时间窗内寻找最近一次分发。

        返回 ``True`` 表示命中目标 UUID，``False`` 表示命中其他 UUID（丢弃），
        ``None`` 表示窗内尚无分发记录（可短暂挂起等待乱序到达）。
        """

        candidates = [
            (abs(ts - d_ts), d_ts, d_uuid)
            for d_ts, d_uuid in self._dispatches
            if (ts - self.window_before) <= d_ts <= (ts + self.window_after)
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], -item[1]))
        closest_delta, _closest_ts, closest_uuid = candidates[0]
        if closest_uuid == target_upper:
            # 同一时刻若存在其他设备的相同距离分发，安全起见放弃归属
            for delta, _d_ts, d_uuid in candidates[1:]:
                if delta == closest_delta and d_uuid != target_upper:
                    return False
            return True
        return False

    def record_dispatch(
        self,
        ts: float,
        device_uuid: str,
        target_uuid: Optional[str],
    ) -> List[FrozenSet[str]]:
        self._prune(ts)
        norm_uuid = device_uuid.upper()
        self._dispatches.append((ts, norm_uuid))
        if not target_uuid or not self._pending:
            return []

        target_upper = target_uuid.upper()
        resolved: List[FrozenSet[str]] = []
        remaining: List[Tuple[float, int, bytes]] = []
        for p_ts, p_id, p_payload in self._pending:
            if (p_ts - self.window_before) <= ts <= (p_ts + self.window_after):
                verdict = self._match_dispatch(p_ts, target_upper)
                if verdict is True:
                    decoded = self._decode_for_target(p_id, p_payload)
                    if decoded is not None:
                        resolved.append(decoded)
                elif verdict is None:
                    remaining.append((p_ts, p_id, p_payload))
                # verdict is False -> 属于其他设备，直接丢弃
            else:
                remaining.append((p_ts, p_id, p_payload))
        self._pending = remaining
        return resolved

    def record_report(
        self,
        ts: float,
        report_id: int,
        payload: bytes,
        target_uuid: Optional[str],
    ) -> Optional[FrozenSet[str]]:
        self._prune(ts)
        if report_id != 1 or not (1 <= len(payload) <= 2):
            return None
        if not target_uuid:
            return None
        target_upper = target_uuid.upper()
        verdict = self._match_dispatch(ts, target_upper)
        if verdict is None:
            self._pending.append((ts, report_id, payload))
            if len(self._pending) > self.max_pending:
                self._pending = self._pending[-self.max_pending:]
            return None
        if not verdict:
            return None
        return self._decode_for_target(report_id, payload)


class BtLogReader:
    """后台运行 ``/usr/bin/log stream``，从 ``BTLEServer`` 恢复短包按键状态。"""

    def __init__(
        self,
        get_target_uuid: Callable[[], Optional[str]],
        on_buttons: Callable[[FrozenSet[str]], None],
        on_report: Optional[Callable[[int, bytes], None]] = None,
        on_private_masked: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        log_binary: str = "/usr/bin/log",
    ) -> None:
        self._get_target_uuid = get_target_uuid
        self._on_buttons = on_buttons
        self._on_report = on_report
        self._on_private_masked = on_private_masked
        self._on_error = on_error
        self._log_binary = log_binary
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._proc_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._attributor = ReportAttributor()
        self.report_count = 0
        self.private_masked = False
        self.last_buttons: FrozenSet[str] = frozenset()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="btlog-reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._terminate_proc()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.5)
        self._thread = None
        self.clear_buttons()

    def clear_buttons(self) -> None:
        with self._state_lock:
            had_buttons = bool(self.last_buttons)
            self.last_buttons = frozenset()
            self._attributor.clear()
        if had_buttons:
            try:
                self._on_buttons(frozenset())
            except Exception:
                pass

    def _terminate_proc(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
        except Exception:
            pass

    def _emit_buttons(self, buttons: FrozenSet[str]) -> None:
        with self._state_lock:
            if buttons == self.last_buttons:
                return
            self.last_buttons = buttons
        self._on_buttons(buttons)

    def _handle_record(self, record: dict) -> None:
        message = record.get("eventMessage")
        if not isinstance(message, str) or not message:
            return
        proc_path = record.get("processImagePath") or record.get("process") or ""
        proc_name = os.path.basename(str(proc_path))
        ts = _parse_event_timestamp(record)
        target_uuid = self._get_target_uuid()

        if proc_name == "bluetoothd" or (not proc_name and "Dispatching GATT" in message):
            parsed = parse_dispatch_line(message)
            if parsed is None:
                return
            device_uuid, _session = parsed
            with self._state_lock:
                resolved = self._attributor.record_dispatch(ts, device_uuid, target_uuid)
            for buttons in resolved:
                self.report_count += 1
                if self._on_report is not None:
                    self._on_report(1, b"")
                self._emit_buttons(buttons)
            return

        if proc_name == "BTLEServer" or (not proc_name and "Updated input report" in message):
            parsed_report = parse_input_report_line(message)
            if parsed_report is None:
                return
            report_id, payload, is_private = parsed_report
            if is_private:
                if not self.private_masked:
                    self.private_masked = True
                    if self._on_private_masked is not None:
                        self._on_private_masked()
                return
            if payload is None:
                return
            if self.private_masked:
                self.private_masked = False
            if report_id == 1 and 1 <= len(payload) <= 2:
                with self._state_lock:
                    buttons = self._attributor.record_report(ts, report_id, payload, target_uuid)
                if buttons is not None:
                    self.report_count += 1
                    if self._on_report is not None:
                        self._on_report(report_id, payload)
                    self._emit_buttons(buttons)

    def _run(self) -> None:
        cmd = [
            self._log_binary,
            "stream",
            "--style",
            "ndjson",
            "--level",
            "debug",
            "--predicate",
            LOG_PREDICATE,
        ]
        while not self._stop.is_set():
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
            except Exception as exc:
                if self._on_error is not None:
                    self._on_error(f"启动 log stream 失败: {exc}")
                return
            with self._proc_lock:
                self._proc = proc
            try:
                stdout = proc.stdout
                if stdout is not None:
                    for raw_line in stdout:
                        if self._stop.is_set():
                            break
                        line = raw_line.strip()
                        if not line or not line.startswith("{"):
                            continue
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(record, dict):
                            try:
                                self._handle_record(record)
                            except Exception as exc:
                                if self._on_error is not None:
                                    self._on_error(f"解析蓝牙日志异常: {exc}")
            finally:
                with self._proc_lock:
                    self._proc = None
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=0.5)
                except Exception:
                    pass
                self.clear_buttons()
            if not self._stop.is_set():
                stderr_msg = ""
                try:
                    if proc.stderr is not None:
                        stderr_msg = proc.stderr.read().strip()
                except Exception:
                    pass
                if self._on_error is not None:
                    detail = f": {stderr_msg}" if stderr_msg else ""
                    self._on_error(f"log stream 已退出（code={proc.returncode}）{detail}，稍后自动重启")
                if self._stop.wait(2.0):
                    break
