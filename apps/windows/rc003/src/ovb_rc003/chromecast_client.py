"""Own the optional receiver process; expose only validated button edges.

No GUI or hardware work on import. start() is a blocking background-operation
entry, while stop() never forgets an unconfirmed child or kills another owner.
"""
from __future__ import annotations
import ctypes as C
from ctypes import wintypes as W
import os
import json
import logging
import queue
import threading
import time

from .chromecast_buttons import ButtonEdge
from . import chromecast_diagnostics_windows as diagnostics
from .diagnostic_trace import CleanupProgress
from .chromecast_channel import Channel, SessionIdentity, VOICE_LOG_EVENTS
from .chromecast_pipe_windows import Pipe, PipeError, api, inspect_peer, verify_peer, bind_worker_peer, launch_worker
from .receiver_startup_errors import WORK_DIRECTORY_FAILED

_MESSAGES = {
    "recovering": "谷歌遥控器接收中断，正在恢复；恢复后请松开按键再按一次。",
    "source_unconfirmed": "还没有核实这只遥控器的信号，请唤醒遥控器后重新启动服务。",
    "source_timeout": "遥控器接收未就绪。",
    "unsupported_layout": "这只 Chromecast 的报告格式尚未验证，本次没有接收按键。",
    "input_interface_unavailable": "Windows 尚未准备好这只谷歌遥控器的按键设备。",
    "input_identity_unconfirmed": "未找到属于所选谷歌遥控器的按键接口，请导出日志核查设备身份。",
    "classic_link_unconfirmed": "无法确认谷歌遥控器的连接和设备信息。请重新启动服务，仍失败可导出日志。",
    "classic_device_info_unavailable": "蓝牙已连接，无法读取谷歌遥控器信息。请重新启动服务，仍失败可导出日志。",
    "classic_link_query_timeout": "蓝牙查询超时。请重新启动服务，仍失败可导出日志。",
    "radio_ambiguous": "目前只支持一个蓝牙适配器；适配器变化后请重新启动服务。",
    "sensitive_logging_disabled": "蓝牙详细事件未开启，请先在“设备”页启动遥控器服务。",
    "sensitive_logging_enable_failed": "蓝牙详细事件开启失败，谷歌遥控器暂不可用；请检查管理员权限或系统限制后重试。",
    "configured": "谷歌遥控器接收已准备。",
    "permission_cancelled": "管理员授权未完成，本次没有接收按键。",
    "capture_lost": "谷歌遥控器接收数据有丢失，已取消当前按键；请重新启动服务并导出日志。",
    "invalid_acl_length": "谷歌遥控器的蓝牙接收数据格式异常，已停止接收。请导出日志反馈。",
    "input_payload_unavailable": "Windows 只提供了谷歌遥控器的按键包头，普通按键暂不可用。请导出日志反馈。",
    "hid_source_unconfirmed": "未能确认所选谷歌遥控器的按键来源，已停止接收；请导出日志核查。",
    "hid_symbol_unavailable": "未能定位当前蓝牙驱动的按键入口，已停止接收；请检查网络后重试或导出日志。",
    "hid_capture_failed": "谷歌按键接收没有取得可靠报告，已停止接收；请导出日志核查。",
    WORK_DIRECTORY_FAILED: "谷歌接收组件无法创建工作目录。请导出日志反馈。",
    "stopped": "Chromecast 按键接收已停止。",
    "peer_identity_failed": "接收进程身份核对失败，本次未开始接收；请提供日志核查。",
    "pipe_connect_failed": "接收进程未能建立通信，本次未开始接收；请提供日志核查。",
}
_CLASSIC_LINK_HEARTBEATS = {"waiting_classic_wake", "checking_classic_link"}


def message(reason):
    return _MESSAGES.get(reason, "Chromecast 按键接收未就绪或已中断，请重新启动服务。")


class Client:
    def __init__(self, entity, *, mode, on_edge, on_lost=None, on_voice=None,
                 private_work_directory=False):
        if mode not in ("detect", "run", "setup") or (mode == "setup" and on_voice is not None):
            raise ValueError("invalid_mode")
        self.identity = SessionIdentity.create(entity)
        self.mode, self.on_edge = mode, on_edge
        if private_work_directory and mode != "run":
            raise ValueError("invalid_work_directory_mode")
        self._private_work_directory = private_work_directory
        self.on_lost = on_lost
        self.on_voice = on_voice
        self._voice_commands = queue.Queue(maxsize=32)
        self.cancel, self.finished, self.ready = threading.Event(), threading.Event(), threading.Event()
        self.failed, self.retry_ready = threading.Event(), threading.Event()
        self.retry_after_input = False
        self._restart_requested = threading.Event()
        self._restart_host = None
        self._lost_notified = False
        self.on_ready = None
        self.on_wake_wait_changed = None
        self.on_ordinary_input = None
        self.on_voice_round = None
        self._gadget_fallback_seen = threading.Event()
        self._wake_wait_until = 0.0
        self._waiting_for_wake = False
        self._last_classic_notice = None
        self.thread = None
        self.reason = "capture_failed"
        self.cleanup_confirmed = False
        self.exit_succeeded = False
        self._callback_lock = threading.RLock()
        self._process_lock = threading.Lock()
        self._process = self._kernel = None
        self._worker_process = None
        self._started = False
        self._external_cancel = None
        self.failure_stage = "initializing"
        self.failure_code = ""
        self._first_worker_failure = ""
        self._input_counts = dict.fromkeys(("received", "delivered", "down_delivered",
                                            "suppressed", "callback_failed", "stale"), 0)
        self._last_input_log = 0.0
        self._logged_input_counts = None
        logger = logging.getLogger("ovb_rc003")
        self._shutdown = CleanupProgress(logger, "receiver", self.identity.generation[:12])
        self._worker_shutdown = CleanupProgress(logger, "worker_observed", self.identity.generation[:12])
        self._terminal_type = "none"
        self._terminal_at = None
        self._process_identities = {}

    def _count_input(self, name):
        self._input_counts[name] = min(2**31 - 1, self._input_counts[name] + 1)

    def _log_input_flow(self, *, final=False):
        now = time.monotonic()
        if not final and (now - self._last_input_log < 2 or self._input_counts == self._logged_input_counts):
            return
        self._last_input_log = now
        try:
            logging.getLogger("ovb_rc003").info(
                "Chromecast input delivery run=%s mode=%s final=%s counts=%s",
                self.identity.generation[:12], self.mode, final,
                json.dumps(self._input_counts, separators=(",", ":")))
            self._logged_input_counts = self._input_counts.copy()
        except Exception:
            pass  # Logging failures cannot block a release or cleanup.

    def _observe_diagnostic(self, event):
        self._worker_shutdown.update(event["stage"], event["phase"], elapsed_ms=event.get("elapsed_ms", -1))
        if event["phase"] == "failed":
            logging.getLogger("ovb_rc003").warning(
                "Chromecast failure evidence: stage=%s reason=%s", event["stage"], event["reason"],
                extra={"failure_key": f"chromecast:{event['stage']}:{event['reason']}"})
        if event["stage"] == "ordinary_input":
            if self.on_ordinary_input is not None and self.ready.is_set() and not self.failed.is_set():
                self.on_ordinary_input(event["phase"] == "done")
            return
        # A recoverable 'done' observation is not a terminal failure. Cleanup
        # errors must not overwrite the first authenticated receive failure.
        if (event["phase"] == "failed" and event["stage"] in
                {"logging", "device_open", "source_probe", "capture", "receive", "voice_open", "voice_tick"}
                and not self._first_worker_failure):
            self._first_worker_failure = event["reason"]
            diagnostics.request(self.identity.entity, event["reason"])
        if (event["phase"] == "failed" and event["stage"] in
                {"selection", "device_open", "source_probe", "capture", "receive"}):
            self._lose_input(event["reason"])

    def _lose_input(self, reason):
        # Receipt of a fatal input failure is enough to withdraw readiness.
        # Native teardown may take time; it must not keep the UI/actions live.
        with self._callback_lock:
            self.reason = reason
            self.ready.clear()
            self.failed.set()
            if not self._lost_notified:
                self._lost_notified = True
                if self.on_lost:
                    self.on_lost()

    def restart(self, on_voice, on_restart=None):
        """Resume only an acknowledged, fully cleaned session on this pipe."""
        with self._callback_lock:
            if (self.mode != "run" or self.cancel.is_set() or self.finished.is_set()
                    or not self.retry_ready.is_set() or self._restart_requested.is_set()):
                return False
            self.on_voice = on_voice
            self._restart_host = on_restart
            self._restart_requested.set()
            return True

    def _observe_voice_log(self, event):
        logger = logging.getLogger("ovb_rc003")
        kind, attempt, data = event["event"], event["attempt"], event["data"]
        try:
            if kind == "lifecycle":
                from .chromecast_voice import lifecycle_log_text
                logger.info("Chromecast recording attempt=%s %s", attempt, lifecycle_log_text(data))
            elif kind == "probe":
                logger.info("Chromecast voice receive %s", data)
            elif kind == "voice_keyboard_shortcut":
                logger.info("豆包快捷键已选定 attempt=%s source_and_shortcut=%s", attempt, data)
            elif kind == "voice_keyboard_sent":
                logger.info("内置键盘已发送豆包快捷键 attempt=%s", attempt)
        except Exception:
            pass  # A log-only event cannot withdraw readiness.

    def _observe_evidence(self, event):
        record = event["record"]
        if record["kind"] == "stage":
            stage = record["stage"]
            if (stage in _CLASSIC_LINK_HEARTBEATS | {"classic_link_ready"} and self.on_wake_wait_changed is not None
                    and not (self.cancel.is_set() or self.ready.is_set() or self.failed.is_set())):
                waiting = stage == "waiting_classic_wake"
                if waiting != self._waiting_for_wake:
                    self._waiting_for_wake = waiting
                    self.on_wake_wait_changed(waiting)
            if stage in _CLASSIC_LINK_HEARTBEATS:
                if stage == self._last_classic_notice:
                    return
                self._last_classic_notice = stage
            elif stage in {"classic_link_ready", "hid_primary_start", "stop"}:
                self._last_classic_notice = None
        if record["kind"] == "voice_round":
            if self.on_voice_round is not None:
                try:
                    self.on_voice_round(self.identity, record)
                except Exception:
                    pass  # Optional evidence cannot interfere with voice or key delivery.
            return
        logger = logging.getLogger("ovb_rc003")
        logger.info("Chromecast evidence run=%s seq=%s record=%s",
            self.identity.generation[:12], event["seq"], json.dumps(record, separators=(",", ":")),
            extra={'diagnostic_event': dict(event='receiver_evidence',
                   operation_id=self.identity.generation[:12], record=record)})
        if (record.get("kind") == "voice_cleanup" and record["state"] == "done"
                and record["outcome"] != "success"):
            # The report keeps the first failure and latest summary independently
            # of its rotating tail. The summary carries the original native code.
            logger.warning("Chromecast cleanup evidence run=%s record=%s",
                self.identity.generation[:12], json.dumps(record, separators=(",", ":")),
                extra={"failure_key": f"chromecast:cleanup:{self.identity.generation[:12]}"})

    @property
    def is_running(self):
        return bool(self.thread and self.thread.is_alive() and not self.finished.is_set())

    def can_retry_work_directory(self) -> bool:
        return (
            self.mode == "run" and not self._private_work_directory
            and self._terminal_type == "error" and self.reason == WORK_DIRECTORY_FAILED
            and self.finished.is_set() and self.cleanup_confirmed and self.exit_succeeded
        )

    def start(self, *, cancel_event=None):
        if self.thread is not None:
            raise RuntimeError("接收器不能重复启动。")
        self._external_cancel = cancel_event
        if cancel_event is not None and cancel_event.is_set():
            self.cancel.set()
            raise RuntimeError("谷歌遥控器操作已取消。")
        self.thread = threading.Thread(target=self._run, name="chromecast-receiver", daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 40
        fallback_extended = False
        if self.mode == "setup":
            while not self.finished.wait(.02):
                if time.monotonic() >= deadline or (cancel_event and cancel_event.is_set()):
                    self.stop()
                    raise RuntimeError(message(self.reason))
            if (self.reason != "configured" or not self.cleanup_confirmed or not self.exit_succeeded
                    or self.cancel.is_set() or (cancel_event and cancel_event.is_set())):
                if self.reason == "configured" and not self.exit_succeeded:
                    self.reason = "capture_failed"
                self.stop()
                raise RuntimeError(message(self.reason))
            return
        while not self.ready.wait(.02):
            if self.mode == "run" and self.retry_ready.is_set():
                break  # A short-lived first ready must not strand owner recovery.
            if not fallback_extended and self._gadget_fallback_seen.is_set():
                deadline = max(deadline, time.monotonic() + 40)
                fallback_extended = True
            if self.finished.is_set() or time.monotonic() >= max(deadline, self._wake_wait_until) or (cancel_event and cancel_event.is_set()):
                self.stop()
                raise RuntimeError(message(self.reason))
        if self.finished.is_set() or self.cancel.is_set() or (cancel_event and cancel_event.is_set()):
            self.stop()
            raise RuntimeError(message(self.reason))

    def stop(self):
        # Serialize with delivery: after stop returns no ordinary edge can run.
        with self._callback_lock:
            if not self.cancel.is_set():
                try:
                    logging.getLogger("ovb_rc003").info(
                        "Chromecast receiver stop requested: run=%s terminal=%s failure_stage=%s failure_code=%s",
                        self.identity.generation[:12], self._terminal_type, self.failure_stage, self.failure_code)
                except Exception:
                    pass
            self.cancel.set()
        if self.thread is None:
            self.cleanup_confirmed = True
            return
        if threading.current_thread() is self.thread:
            raise RuntimeError("停止接收必须由资源所有者完成。")
        self.thread.join(5)
        if not self.thread.is_alive():
            self._confirm_exit()
        if self.thread.is_alive() or not self.cleanup_confirmed:
            snapshot = (self.thread.is_alive(), self.cleanup_confirmed, self._process is not None,
                        self._worker_process is not None)
            if snapshot != getattr(self, "_last_stop_snapshot", None):
                self._last_stop_snapshot = snapshot
                logging.getLogger("ovb_rc003").warning(
                    "Chromecast stop pending: thread_alive=%s cleanup_confirmed=%s launcher_retained=%s worker_retained=%s",
                    *snapshot)
            raise RuntimeError("Chromecast 接收进程尚未确认退出；暂时不能切换设备，请稍后重试停止。")

    def _confirm_exit(self):
        with self._process_lock:
            if self._process is None:
                return
            handles = [handle for handle in (self._process, self._worker_process) if handle is not None]
            waits = tuple(self._kernel.WaitForSingleObject(handle, 0) for handle in handles)
            if waits != getattr(self, "_last_exit_waits", None):
                self._last_exit_waits = waits
                logging.getLogger("ovb_rc003").info("Chromecast process exit wait: results=%s", waits)
            if any(result != 0 for result in waits):
                return
            self.cleanup_confirmed = True
            self.exit_succeeded = True
            for handle in handles:
                role = "launcher" if handle == self._process else "worker"
                code = W.DWORD()
                read_ok = bool(self._kernel.GetExitCodeProcess(handle, C.byref(code)))
                logging.getLogger("ovb_rc003").info(
                    "Chromecast process exited: role=%s exit_code_read=%s exit_code=%s started=%s",
                    role, read_ok,
                    code.value if read_ok else None, self._started)
                peer = self._process_identities.get(role)
                logger = logging.getLogger("ovb_rc003")
                try:
                    logger.info(
                        "Chromecast exit evidence: run=%s role=%s pid=%s exit_hex=%s "
                        "owner_stop_requested=%s terminal=%s since_terminal_ms=%s "
                        "last_worker_stage=%s last_worker_state=%s last_completed=%s native_stack=unavailable",
                        self.identity.generation[:12], role, peer.pid if peer else 0,
                        f"0x{code.value:08X}" if read_ok else "unavailable", self.cancel.is_set(),
                        self._terminal_type, int((time.monotonic() - self._terminal_at) * 1000)
                        if self._terminal_at is not None else -1,
                        self._worker_shutdown.state[0], self._worker_shutdown.state[1], self._worker_shutdown.state[3])
                    if not read_ok or code.value != 0:
                        logger.warning("Chromecast abnormal exit: run=%s role=%s exit_code_read=%s cause=unconfirmed",
                                       self.identity.generation[:12], role, read_ok,
                                       extra={"failure_key": "chromecast:abnormal_exit"})
                        if peer is not None and read_ok and code.value >= 0xc0000000:
                            diagnostics.request_process_exit(self.identity.generation, peer.pid, peer.born, code.value)
                        else:
                            diagnostics._crash_unavailable(self.identity.generation,
                                "non_exception_exit_code" if read_ok and code.value < 0xc0000000
                                else "process_identity_or_exit_code_missing")
                except Exception as error:
                    diagnostics._crash_unavailable(self.identity.generation, "request_failed", error)
                # The OS wait proves process termination. A nonzero exit is a
                # recorded runtime/cleanup failure, not a still-running owner.
                # Conflating them discards the handles but blocks every retry.
                self.exit_succeeded &= bool(read_ok and code.value == 0)
                self._kernel.CloseHandle(handle)
            self._process = self._worker_process = None

    def _deliver(self, edge):
        with self._callback_lock:
            if (not self.cancel.is_set() and not self.failed.is_set()) or edge.action == "cancel":
                try:
                    self.on_edge(edge)
                except Exception:
                    self._count_input("callback_failed")
                    raise
                self._count_input("delivered")
                if edge.action == "down":
                    self._count_input("down_delivered")
            else:
                self._count_input("suppressed")

    def voice_host(self, attempt, result):
        return self._queue_voice_command("voice_host", attempt=attempt, result=result)

    def cancel_voice(self, input_epoch):
        return self._queue_voice_command("voice_cancel", input_epoch=input_epoch)

    def _queue_voice_command(self, kind, **fields):
        if self.cancel.is_set() or self.finished.is_set():
            return False
        try:
            self._voice_commands.put_nowait((kind, fields))
            return True
        except queue.Full:
            self.cancel.set()
            return False

    def _run(self):
        pipe, child, kernel = None, None, None
        started, terminal = False, False
        incoming, outgoing = Channel(self.identity, commands=False), Channel(self.identity, commands=True)
        try:
            parent = inspect_peer(os.getpid())
            pipe = Pipe(self.identity, server=True)
            if self.cancel.is_set() or (self._external_cancel and self._external_cancel.is_set()):
                return
            self.failure_stage = "launch"
            child = launch_worker(self.identity, parent)
            kernel, _ = api()
            launched = inspect_peer(kernel.GetProcessId(child))
            self._process_identities["launcher"] = launched
            self.failure_stage = "pipe_connect"
            pipe.connect(time.monotonic() + 10, self.cancel)
            self.failure_stage = "peer_identity"
            expected, self._worker_process = bind_worker_peer(pipe, launched, parent)
            self._process_identities["worker"] = expected
            pid = expected.pid
            if self.cancel.is_set() or (self._external_cancel and self._external_cancel.is_set()):
                return
            self.failure_stage = "receive"
            voice_fields = {"voice": True} if self.on_voice is not None else {}
            if self.mode == "run":
                voice_fields["recover"] = True
            if self._private_work_directory:
                voice_fields["private_work_directory"] = True
            pipe.write(outgoing.encode("start", mode=self.mode, **voice_fields))
            started = True
            last_heartbeat, last_peer = 0.0, 0.0
            ready_deadline = time.monotonic() + 30
            stop_deadline = None
            while True:
                now = time.monotonic()
                if self.cancel.is_set() and not outgoing.closed:
                    pipe.write(outgoing.encode("stop"))
                    # A fallback symbol lookup is bounded to 18 seconds; let
                    # its worker finish and detach before declaring peer loss.
                    stop_deadline = now + (35 if self._gadget_fallback_seen.is_set() else 25)
                if stop_deadline is not None and now >= stop_deadline:
                    raise PipeError("peer_lost")
                if self._restart_requested.is_set() and not outgoing.closed:
                    # The old host has stopped before this request is allowed.
                    # Drop its pending replies; new channels reject all old runs.
                    with self._callback_lock:
                        while not self._voice_commands.empty():
                            self._voice_commands.get_nowait()
                        generation = SessionIdentity.create(self.identity.entity).generation
                        pipe.write(outgoing.encode("restart", next_generation=generation))
                        self._log_input_flow(final=True)
                        self.identity = SessionIdentity(self.identity.entity, generation, self.identity.token)
                        incoming, outgoing = Channel(self.identity, commands=False), Channel(self.identity, commands=True)
                        self._input_counts = dict.fromkeys(self._input_counts, 0)
                        self._last_input_log = 0.0
                        self._logged_input_counts = None
                        self._worker_shutdown = CleanupProgress(logging.getLogger("ovb_rc003"), "worker_observed", generation[:12])
                        self._shutdown = CleanupProgress(logging.getLogger("ovb_rc003"), "receiver", generation[:12])
                        self._first_worker_failure = ""
                        self._terminal_type, self._terminal_at = "none", None
                        self._lost_notified = False
                        self.failed.clear()
                        self.retry_ready.clear()
                        self._restart_requested.clear()
                        self._gadget_fallback_seen.clear()
                        self._wake_wait_until = 0.0
                        self._waiting_for_wake = False
                        self._last_classic_notice = None
                        pipe.write(outgoing.encode("start", mode=self.mode, **voice_fields))
                        if self._restart_host is not None:
                            self._restart_host(self)
                            self._restart_host = None
                        ready_deadline = time.monotonic() + 30
                        logging.getLogger("ovb_rc003").info("Chromecast receiver session restarted: run=%s", generation[:12])
                if now - last_peer >= 1:
                    verify_peer(inspect_peer(pid), expected)
                    last_peer = now
                if not outgoing.closed and now - last_heartbeat >= 1:
                    pipe.write(outgoing.encode("heartbeat"))
                    last_heartbeat = now
                while not outgoing.closed:
                    try:
                        kind, fields = self._voice_commands.get_nowait()
                    except queue.Empty:
                        break
                    pipe.write(outgoing.encode(kind, **fields))
                for _ in range(64):
                    raw = pipe.read()
                    if raw is None:
                        break
                    event = incoming.decode(raw)
                    if event["type"] == "evidence":
                        record = event["record"]
                        if record.get("kind") == "stage" and record.get("stage") in _CLASSIC_LINK_HEARTBEATS:
                            ready_deadline = time.monotonic() + 30
                            self._wake_wait_until = ready_deadline
                        if (record.get("kind") == "hid_startup"
                                and record.get("step") == "gadget_fallback"
                                and record.get("state") == "begin"):
                            self._gadget_fallback_seen.set()
                            ready_deadline = max(ready_deadline, time.monotonic() + 40)
                        self._observe_evidence(event)
                    elif event["type"] == "ready":
                        if self.failed.is_set():
                            continue
                        if self.on_ready is not None:
                            self.on_ready()
                        self.ready.set()
                        diagnostics.request(self.identity.entity, "ready")
                    elif event["type"] == "edge":
                        self._count_input("received")
                        age = time.monotonic() - event["time"]
                        if not -.1 <= age <= 1:
                            self._count_input("stale")
                            if self.mode != "run":
                                raise PipeError("capture_lost")
                            if not self.failed.is_set() and not outgoing.closed:
                                self._lose_input("capture_lost")
                                pipe.write(outgoing.encode("recover"))
                            continue
                        self._deliver(ButtonEdge(self.identity.entity, self.identity.generation,
                                                event["time"], event["button"], event["action"]))
                    elif event["type"] == "diagnostic":
                        self._observe_diagnostic(event)
                        logging.getLogger("ovb_rc003").info(
                            "Chromecast worker: stage=%s phase=%s reason=%s event_kind=%s attribute=%s length=%s report_code=%s tail_nonzero=%s acl_header_parsed=%s acl_issue=%s acl_flags=%s acl_handle=%s acl_boundary=%s acl_declared_length=%s acl_actual_length=%s acl_length_relation=%s acl_handle_valid=%s acl_reserved_flags_clear=%s acl_payload_nonempty=%s acl_length_match=%s l2cap_header_parsed=%s l2cap_declared_length=%s l2cap_cid=%s att_header_parsed=%s att_opcode=%s att_attribute=%s att_missing_length=%s capture_metadata_available=%s capture_layout=%s capture_event_id=%s capture_event_version=%s capture_user_data_length=%s capture_property_length=%s capture_extracted_length=%s capture_length_match=%s",
                            *(event[key] for key in (
                                "stage", "phase", "reason", "event_kind", "attribute", "length", "report_code",
                                "tail_nonzero", "acl_header_parsed", "acl_issue", "acl_flags", "acl_handle",
                                "acl_boundary", "acl_declared_length", "acl_actual_length", "acl_length_relation",
                                "acl_handle_valid", "acl_reserved_flags_clear", "acl_payload_nonempty", "acl_length_match",
                                "l2cap_header_parsed", "l2cap_declared_length", "l2cap_cid", "att_header_parsed",
                                "att_opcode", "att_attribute", "att_missing_length",
                                "capture_metadata_available", "capture_layout", "capture_event_id", "capture_event_version",
                                "capture_user_data_length", "capture_property_length", "capture_extracted_length",
                                "capture_length_match",
                            )))
                    elif event["type"] == "voice":
                        if event["event"] in VOICE_LOG_EVENTS:
                            self._observe_voice_log(event)
                            continue
                        if self.failed.is_set():
                            continue
                        if not -.1 <= time.monotonic() - event["time"] <= 1:
                            if self.mode != "run":
                                raise PipeError("capture_lost")
                            self._lose_input("capture_lost")
                            pipe.write(outgoing.encode("recover"))
                            continue
                        if self.on_voice:
                            self.on_voice(event)
                    elif event["type"] == "retry":
                        if self.mode != "run":
                            raise PipeError("invalid_message")
                        self._lose_input(event["reason"])
                        self.retry_after_input = incoming.input_completed
                        self.retry_ready.set()
                        logging.getLogger("ovb_rc003").info("Chromecast retry offered: run=%s reason=%s",
                            self.identity.generation[:12], event["reason"])
                        # The event direction is now closed; the worker waits
                        # for the owner's ordered restart or stop command.
                        break
                    else:
                        terminal, self.reason = True, event["reason"]
                        self._terminal_type, self._terminal_at = event["type"], time.monotonic()
                        logging.getLogger("ovb_rc003").info(
                            "Chromecast terminal: type=%s reason=%s", event["type"], self.reason,
                            extra={"failure_key": f"chromecast:terminal:{self.reason}"
                                   if event["type"] == "error" else ""})
                        return
                # Read already queued startup evidence before deciding whether
                # the normal readiness budget has expired.
                if not self.ready.is_set() and not self.failed.is_set() and time.monotonic() > ready_deadline:
                    raise PipeError("source_unconfirmed")
                self._log_input_flow()
                time.sleep(.01)
        except Exception as error:
            # Log only fixed error codes; never paths, tokens or arbitrary text.
            code = str(error)
            safe_codes = {"peer_not_same_user_session_image", "peer_launch_mismatch", "peer_changed",
                          "peer_unavailable", "peer_identity_unavailable", "peer_parent_unavailable",
                          "pipe_connect_cancelled", "pipe_connect_failed", "pipe_read_failed", "pipe_write_failed"}
            self.failure_code = code if code in safe_codes or code in _MESSAGES else type(error).__name__
            self.reason = (code if code in _MESSAGES else "peer_identity_failed" if self.failure_stage == "peer_identity"
                           else "pipe_connect_failed" if self.failure_stage == "pipe_connect" else "capture_failed")
            if self._first_worker_failure:
                self.reason = self._first_worker_failure
            if not self.cancel.is_set():
                logging.getLogger("ovb_rc003").warning(
                    "Chromecast receiver failed: stage=%s reason=%s code=%s",
                    self.failure_stage, self.reason, self.failure_code,
                    extra={"failure_key": f"chromecast:receiver:{self.reason}"})
        finally:
            try:
                logging.getLogger("ovb_rc003").info(
                    "Chromecast receiver ending: run=%s owner_stop_requested=%s terminal=%s reason=%s failure_code=%s",
                    self.identity.generation[:12], self.cancel.is_set(), self._terminal_type, self.reason, self.failure_code)
            except Exception:
                pass
            try:
                self._lose_input(self.reason)
            except Exception:
                pass
            edge = incoming.cancel_pending(time.monotonic())
            if edge:
                try:
                    self._deliver(edge)
                except Exception:
                    pass
            self._log_input_flow(final=True)
            # Ask only this authenticated worker to stop. Closing the pipe also
            # expires its lease. Keep the owner until OS exit is confirmed.
            if pipe:
                self._shutdown.update("pipe_close", "begin")
                try:
                    if started and not outgoing.closed:
                        pipe.write(outgoing.encode("stop"))
                except Exception:
                    pass
                finally:
                    try:
                        pipe.close()
                    except Exception:
                        if not self._first_worker_failure:
                            self.reason = "capture_failed"
                        self._shutdown.update("pipe_close", "failed")
                    else:
                        self._shutdown.update("pipe_close", "done")
            if child:
                kernel = kernel or api()[0]
                self._process, self._kernel, self._started = child, kernel, started
                self._shutdown.update("process_exit_wait", "begin")
                kernel.WaitForSingleObject(child, 12000)
                self._confirm_exit()
                self._shutdown.update("process_exit_wait", "done" if self.cleanup_confirmed else "pending")
            else:
                self.cleanup_confirmed = True
            self.ready.clear()
            self.finished.set()
