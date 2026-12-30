"""The optional original keyboard driver for the selected Xiaomi 2 Pro."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import hid_elevation_windows, remote_selection, xiaomi_input_recovery_windows as devices

FOLDER = "quarbor-keyboard"
INSTALLER = "QuarborUniversalKeyboardDriverInstaller.exe"
DRIVER_INF = "QuarborUniversalKeyboardDriver.inf"
DRIVER_INF_SIZE = 5516
# Original files from the Windows Axonkey v1.9.21 release (driver 0.9.2.0).
FILES = {
    INSTALLER: "74a486470800bb2cac5451552fe24325296020244b074251c2b06ebca66f89cc",
    DRIVER_INF: "38557cee1943d38947cc519886631abaa18f77b7a9d54f9d545fd42f3c82675e",
    "QuarborUniversalKeyboardDriver.cat": "e6c01f065716ffb08385256ba938503449e67b532d978642aa7dd2ee94e6c499",
    "QuarborUniversalKeyboardDriver.dll": "92f8a5e957d68b8dcdf686c0b4645b73acc5495fdd1123daa67281cb6aa3f7be",
    "License": "f41ebf741579dca35390bccf8080009a562d5434d39667862cd7a57ff6d8fe9f",
}


@dataclass(frozen=True)
class DriverChange:
    code: str
    message: str = ""
    installer_exit_code: int | None = None
    binding_changed: bool = False


class DriverChangeError(ValueError):
    def __init__(self, stage, message, *, installer_exit_code=None, binding_changed=False):
        super().__init__(message)
        self.stage = stage
        self.installer_exit_code = installer_exit_code
        self.binding_changed = binding_changed


def bundle_directory() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / FOLDER
    return Path(__file__).resolve().parents[2] / "build" / "third_party" / FOLDER


def current_binding(key: str, *, chromecast: bool = False) -> devices.KeyboardBinding | None:
    if not key:
        return None
    try:
        if chromecast:
            return devices.chromecast_keyboard_binding(key)
        target = devices.selected_target(key, include_offline=True)
        return devices.keyboard_binding(target, key) if target else None
    except FileNotFoundError:
        return None


def copy_originals(destination: Path) -> None:
    source = bundle_directory()
    for name, expected in FILES.items():
        try:
            payload = (source / name).read_bytes()
        except FileNotFoundError as exc:
            raise DriverChangeError("bundle_missing", "缺少原版小米按键驱动文件，请使用完整程序包。") from exc
        if hashlib.sha256(payload).hexdigest() != expected:
            raise DriverChangeError("bundle_mismatch", "小米按键驱动文件校验失败，请重新解压完整程序包。")
        (destination / name).write_bytes(payload)


def _windows_directory() -> Path:
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemWindowsDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise OSError("Windows directory unavailable")
    return Path(buffer.value)


def installed_backup_packages() -> tuple[str, ...]:
    """Find published copies of precisely the package supplied by Wireless Mic."""
    if sys.platform != "win32":
        return ()
    packages = []
    with os.scandir(_windows_directory() / "INF") as entries:
        for entry in entries:
            if not re.fullmatch(r"oem\d+\.inf", entry.name, re.I):
                continue
            try:
                if entry.stat().st_size != DRIVER_INF_SIZE:
                    continue
                payload = Path(entry.path).read_bytes()
            except FileNotFoundError:
                continue
            if hashlib.sha256(payload).hexdigest() == FILES[DRIVER_INF]:
                packages.append(entry.name.lower())
    return tuple(sorted(packages))


def uninstall_chromecast_backup(key: str) -> DriverChange:
    if not key or remote_selection.saved_active_key() != key:
        raise DriverChangeError("selection_changed", "所选遥控器已改变，请重新确认。")
    binding = current_binding(key, chromecast=True)
    packages = installed_backup_packages()
    if not packages and not (binding and binding.enhanced):
        return DriverChange("unchanged", "本机未安装无线麦附带的备用驱动。")
    if len(packages) != 1:
        raise DriverChangeError("package_identity", "无法确认要卸载的驱动包，请使用原安装器核对。")
    published, = packages
    users = devices.keyboard_driver_instances(published)
    target = binding.instance if binding and binding.enhanced else ""
    if users - {target}:
        raise DriverChangeError("package_in_use", "小米或其他设备仍在使用此驱动。请先恢复那些设备的系统驱动。")
    binding_changed = False
    if binding and binding.enhanced:
        if not users:
            raise DriverChangeError("package_identity", "当前谷歌使用的驱动与无线麦附带的驱动不一致。")
        if not binding.present:
            raise DriverChangeError("binding_offline", "请先唤醒并连接所选谷歌遥控器，再卸载驱动。")
        result = change(key, False, chromecast=True)
        if result.code == "cancelled":
            return DriverChange("cancelled", "已取消卸载，驱动包仍保留。", result.installer_exit_code)
        if result.code != "changed":
            return result
        binding_changed = True
    binding_message = "谷歌已切回 Windows 原驱动。" if binding_changed else ""
    if remote_selection.saved_active_key() != key:
        raise DriverChangeError("selection_changed", binding_message + "所选遥控器已改变，请重新确认。",
                                binding_changed=binding_changed)
    if installed_backup_packages() != packages:
        raise DriverChangeError("package_changed", binding_message + "驱动包状态已改变，请重新检查。",
                                binding_changed=binding_changed)
    # Without /uninstall or /force, Windows refuses to remove an in-use
    # package, including one that another device acquired after our checks.
    utility = _windows_directory() / "System32" / "pnputil.exe"
    try:
        code = hid_elevation_windows._run_elevated_and_wait(utility, f"/delete-driver {published}", 45)
    except hid_elevation_windows.HidElevationError as exc:
        if str(exc) == "uac_cancelled":
            return DriverChange("cancelled", binding_message + "已取消删除驱动包，驱动包仍保留。",
                                binding_changed=binding_changed)
        raise DriverChangeError("package_delete", binding_message + "无法完成驱动包卸载，请重新检查驱动状态。",
                                binding_changed=binding_changed) from exc
    if code == 3010:
        return DriverChange("restart_required", binding_message + "请重启 Windows，再检查备用驱动是否已卸载。",
                            code, binding_changed)
    if code or installed_backup_packages():
        raise DriverChangeError("package_delete", binding_message + "Windows 未能移除驱动包，请检查驱动状态。",
                                installer_exit_code=code, binding_changed=binding_changed)
    return DriverChange("changed", binding_message + "已卸载备用按键驱动。", code, binding_changed)


def change(key: str, enabled: bool, *, chromecast: bool = False) -> DriverChange:
    label = "备用按键驱动" if chromecast else "增强按键"
    action = "install" if enabled else "uninstall"
    binding_options = {"chromecast": True} if chromecast else {}
    with tempfile.TemporaryDirectory(prefix="remote-mic-keyboard-") as temp:
        directory = Path(temp)
        try:
            copy_originals(directory)
        except OSError as exc:
            raise DriverChangeError("bundle_prepare", "无法准备小米按键驱动文件。") from exc
        try:
            binding = current_binding(key, **binding_options)
            selected = remote_selection.saved_active_key() == key
        except OSError as exc:
            raise DriverChangeError("binding_query", "无法确认当前按键驱动。") from exc
        if not selected:
            raise DriverChangeError("selection_changed", "所选遥控器已改变，请重新确认。")
        if not binding or not binding.present:
            raise DriverChangeError("binding_offline", "请先唤醒并连接所选小米遥控器，再试一次。")
        if not (binding.enhanced or binding.system_driver):
            raise DriverChangeError("binding_unknown", "当前按键驱动无法识别，已保留原驱动。")
        if binding.enhanced == enabled:
            return DriverChange("unchanged")
        result_path = directory / "result.json"
        # The original installer requests UAC itself and targets exactly one instance.
        try:
            result = subprocess.run(
                [str(directory / INSTALLER), "--" + action, binding.instance,
                 "--output", str(result_path)], cwd=directory, check=False,
            )
        except OSError as exc:
            raise DriverChangeError("installer_launch", "无法运行小米按键驱动安装器。") from exc
        exit_code = result.returncode
        if exit_code == 1223:
            return DriverChange("cancelled", installer_exit_code=exit_code)
        try:
            record = json.loads(result_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise DriverChangeError("installer_result_read", "安装器没有返回有效结果。",
                                    installer_exit_code=exit_code) from exc
        if (not isinstance(record, dict) or record.get("action") != action
                or record.get("exitCode") != exit_code):
            raise DriverChangeError("installer_result_mismatch", "安装器结果与本次操作不一致。",
                                    installer_exit_code=exit_code)
        if exit_code == 3010 and record.get("rebootRequired") is True:
            if record.get("installationState") == "restart_before_install":
                return DriverChange("restart_before_install", f"请重启 Windows 后再次开启{label}。", exit_code)
            return DriverChange("restart_required", "请重启 Windows 完成驱动切换。", exit_code)
        if exit_code or record.get("outcome") != "success":
            raise DriverChangeError("installer_failed", "驱动操作未完成。", installer_exit_code=exit_code)
        for _ in range(16):
            try:
                actual = current_binding(key, **binding_options)
            except OSError as exc:
                raise DriverChangeError("binding_verification", "无法核对操作后的按键驱动。",
                                        installer_exit_code=exit_code) from exc
            if actual and actual.present and (actual.enhanced if enabled else actual.system_driver):
                return DriverChange("changed", f"已开启{label}。" if enabled else "已恢复系统按键。", exit_code)
            time.sleep(0.25)
        return DriverChange("unconfirmed", installer_exit_code=exit_code)
