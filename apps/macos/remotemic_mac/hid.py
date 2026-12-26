"""HID 层：用 hidapi 读取遥控器的原始输入报告。

macOS 把配对的 BLE 遥控器注册成 IOHID 设备，hidapi 可以打开它并读到原始
输入报告（包含报告 ID），这一步等价于 Windows 版的 Raw Input / Frida HID
tap 采集，但完全在用户态、无需注入。

线程模型：每个设备一个读取线程，回调只做“把当前按键集合交出去”，
不在这里做任何动作执行。
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, FrozenSet, Iterable, List, Optional

from . import devices

try:  # hidapi 缺失时仍可导入本模块做纯逻辑测试
    import hid  # type: ignore
except Exception:  # pragma: no cover
    hid = None  # type: ignore


REPORT_READ_SIZE = 64
READ_TIMEOUT_MS = 120
_open_lock = threading.Lock()


def _set_darwin_open_exclusive(exclusive: bool) -> bool:
    """设置 macOS hidapi 是否独占打开设备（用于抑制系统默认按键处理）。"""

    if sys.platform != "darwin" or hid is None or not getattr(hid, "__file__", None):
        return False
    try:
        lib = ctypes.CDLL(hid.__file__)
        fn = getattr(lib, "hid_darwin_set_open_exclusive", None)
        if fn is None:
            return False
        fn.argtypes = [ctypes.c_int]
        fn(1 if exclusive else 0)
        return True
    except Exception:
        return False


def input_monitoring_status() -> Optional[bool]:
    """查询 macOS 输入监控权限：True=已授权，False=已拒绝，None=未决定或不可用。"""

    if sys.platform != "darwin":
        return None
    try:
        iokit = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/IOKit.framework/IOKit")
        iokit.IOHIDCheckAccess.argtypes = [ctypes.c_uint32]
        iokit.IOHIDCheckAccess.restype = ctypes.c_uint32
        # kIOHIDRequestTypeListenEvent = 1; Granted=0, Denied=1, Unknown=2
        status = int(iokit.IOHIDCheckAccess(1))
        if status == 0:
            return True
        if status == 1:
            return False
        return None
    except Exception:
        return None


@dataclass
class HidDeviceInfo:
    path: bytes
    vendor_id: int
    product_id: int
    product_name: str
    manufacturer: str = ""
    serial: str = ""
    usage_page: int = 0
    usage: int = 0
    profile_id: Optional[str] = None
    interface_number: int = -1


def available() -> bool:
    return hid is not None


def enumerate_remotes() -> List[HidDeviceInfo]:
    """列出当前能看到的遥控器 HID 设备（按 VID/PID 精确匹配）。"""

    if hid is None:
        return []

    found: List[HidDeviceInfo] = []
    seen = set()
    for info in hid.enumerate():
        vendor_id = int(info.get("vendor_id", 0))
        product_id = int(info.get("product_id", 0))
        profile = devices.find_profile_by_hid(vendor_id, product_id)
        if profile is None:
            continue
        path = info.get("path", b"")
        key = (bytes(path), vendor_id, product_id, int(info.get("interface_number", -1)))
        if key in seen:
            continue
        seen.add(key)
        found.append(
            HidDeviceInfo(
                path=bytes(path),
                vendor_id=vendor_id,
                product_id=product_id,
                product_name=str(info.get("product_string") or ""),
                manufacturer=str(info.get("manufacturer_string") or ""),
                serial=str(info.get("serial_number") or ""),
                usage_page=int(info.get("usage_page", 0) or 0),
                usage=int(info.get("usage", 0) or 0),
                profile_id=profile.id,
                interface_number=int(info.get("interface_number", -1) or -1),
            )
        )
    return found


def pick_devices(device_id: Optional[str] = None) -> List[HidDeviceInfo]:
    """返回所有匹配的 HID 接口，按按钮输入集合优先级排序。"""

    candidates = enumerate_remotes()
    if device_id:
        candidates = [item for item in candidates if item.profile_id == device_id]
    if not candidates:
        return []

    def score(info: HidDeviceInfo) -> tuple:
        preferred = 0 if info.usage_page in (0x0001, 0x000C, 0x0007) else 1
        named = 0 if info.product_name else 1
        return (preferred, named)

    candidates.sort(key=score)
    return candidates


def pick_device(device_id: Optional[str] = None) -> Optional[HidDeviceInfo]:
    """挑一个设备。优先带按钮输入的报告集合（usage_page 0x0001/0x000C）。"""

    candidates = pick_devices(device_id)
    return candidates[0] if candidates else None


class HidReader:
    """读取一个遥控器的原始报告，回调给出“当前按住的按键集合”。"""

    def __init__(
        self,
        info: HidDeviceInfo,
        on_buttons: Callable[[FrozenSet[str]], None],
        on_error: Callable[[str], None] = lambda message: None,
        on_report: Optional[Callable[[bytes], None]] = None,
        suppress_system_keys: bool = True,
        on_unknown_report: Optional[Callable[[bytes], None]] = None,
    ) -> None:
        self.info = info
        self.on_buttons = on_buttons
        self.on_error = on_error
        self.on_report = on_report
        self.suppress_system_keys = suppress_system_keys
        self.on_unknown_report = on_unknown_report
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._handle = None
        self._last: FrozenSet[str] = frozenset()
        self.report_count = 0

    # -------------------------------------------------------------- 生命周期

    def start(self) -> None:
        if hid is None:
            raise RuntimeError("缺少 hidapi（pip install hidapi）")
        self._thread = threading.Thread(target=self._run, name="hid-reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.0)
        self._close()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------ 内部

    def _open(self) -> None:
        with _open_lock:
            _set_darwin_open_exclusive(self.suppress_system_keys)
            handle = hid.device()
            try:
                handle.open_path(self.info.path)
            except Exception as exc:
                if not self.suppress_system_keys:
                    raise
                self.on_error(f"独占打开 HID 设备失败（{exc}），改为非独占模式重试")
                _set_darwin_open_exclusive(False)
                handle = hid.device()
                handle.open_path(self.info.path)
        handle.set_nonblocking(False)
        self._handle = handle

    def _close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    def _run(self) -> None:
        try:
            self._open()
        except Exception as exc:
            self.on_error(f"打开 HID 设备失败: {exc}")
            return

        profile = devices.PROFILES.get(self.info.profile_id or "")
        kind = profile.report_kind if profile else "rc003"

        try:
            while not self._stop.is_set():
                try:
                    report = self._handle.read(REPORT_READ_SIZE, READ_TIMEOUT_MS)
                except Exception as exc:
                    self.on_error(f"读取 HID 报告失败: {exc}")
                    break
                if not report:
                    continue
                data = bytes(report)
                self.report_count += 1
                if self.on_report is not None:
                    self.on_report(data)
                buttons = decode_buttons(kind, data)
                if buttons is None:
                    if self.on_unknown_report is not None:
                        self.on_unknown_report(data)
                    continue
                if buttons != self._last:
                    self._last = buttons
                    self.on_buttons(buttons)
        finally:
            if self._last:
                self._last = frozenset()
                try:
                    self.on_buttons(frozenset())
                except Exception:
                    pass
            self._close()


def decode_buttons(kind: str, report: bytes) -> Optional[FrozenSet[str]]:
    """把一帧原始报告解成按键集合；形状不认识时返回 None。"""

    try:
        if kind == "rc003":
            return devices.decode_rc003_buttons(report)
        return devices.decode_chromecast_buttons(report)
    except devices.ReportDecodeError:
        return None


def dump(seconds: float = 20.0) -> None:
    """诊断：打印所有遥控器 HID 设备的原始报告。"""

    infos = enumerate_remotes()
    if not infos:
        print("没有发现遥控器 HID 设备。请在“系统设置 → 蓝牙”里先配对遥控器。")
        return

    print(f"发现 {len(infos)} 个候选设备：")
    for info in infos:
        print(
            f"  - {info.product_name or '(无名)'} "
            f"VID=0x{info.vendor_id:04X} PID=0x{info.product_id:04X} "
            f"usage_page=0x{info.usage_page:04X} usage=0x{info.usage:04X} "
            f"profile={info.profile_id}"
        )

    deadline = time.time() + seconds
    readers: List[HidReader] = []
    for info in infos:
        reader = HidReader(
            info,
            on_buttons=lambda buttons, name=info.product_name: print(f"[{name}] 按下: {sorted(buttons)}"),
            on_error=lambda message, name=info.product_name: print(f"[{name}] 错误: {message}"),
            on_report=lambda data, name=info.product_name: print(f"[{name}] 原始: {data.hex(' ')}"),
        )
        try:
            reader.start()
            readers.append(reader)
        except Exception as exc:
            print(f"  ! {info.product_name}: {exc}")
    print(f"\n监听 {seconds:.0f} 秒，按遥控器按键观察输出（Ctrl-C 结束）…")
    try:
        while time.time() < deadline:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        for reader in readers:
            reader.stop()
