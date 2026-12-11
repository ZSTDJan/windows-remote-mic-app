"""Recover the selected RC003 when its live BLE node loses all service children."""
from __future__ import annotations

import asyncio
import ctypes
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from . import remote_selection

FLAG = "--recover-xiaomi-input-device"
_HID = re.compile(
    r"\{00001812-0000-1000-8000-00805f9b34fb\}_dev_vid&012717_pid&32b8_rev&00a4_([0-9a-f]{12})",
    re.I,
)
_NO_SUCH_NODE = 13


@dataclass(frozen=True)
class Target:
    instance: str
    address: int


def _keys(parent):
    import winreg
    for index in range(winreg.QueryInfoKey(parent)[0]):
        yield winreg.EnumKey(parent, index)


def selected_target(key: str, *, include_offline: bool = False) -> Target | None:
    if os.name != "nt" or not remote_selection.valid_key(key):
        return None
    import winreg

    base = r"SYSTEM\CurrentControlSet\Enum"
    addresses = set()
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base + r"\BTHLEDEVICE") as devices:
        for name in _keys(devices):
            match = _HID.fullmatch(name)
            if not match:
                continue
            with winreg.OpenKey(devices, name) as model:
                for instance in _keys(model):
                    with winreg.OpenKey(model, instance) as props:
                        try:
                            container = winreg.QueryValueEx(props, "ContainerID")[0]
                            matches = remote_selection.container_key(container) == key
                        except (FileNotFoundError, ValueError):
                            continue
                        if matches:
                            addresses.add(match[1])
    if len(addresses) != 1:
        return None
    address, = addresses
    peripheral = rf"BTHLE\Dev_{address}"
    targets = []
    online = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base + "\\" + peripheral) as parent:
        for instance in _keys(parent):
            with winreg.OpenKey(parent, instance) as props:
                try:
                    container = winreg.QueryValueEx(props, "ContainerID")[0]
                    service = winreg.QueryValueEx(props, "Service")[0]
                except FileNotFoundError:
                    continue
                if service.lower() == "bthleenum" and remote_selection.container_key(container) == key:
                    target = Target(peripheral + "\\" + instance, int(address, 16))
                    targets.append(target)
                    if _locate(target) is not None:
                        online.append(target)
    choices = online or (targets if include_offline else [])
    return choices[0] if len(choices) == 1 else None


def _locate(target: Target):
    node = ctypes.c_uint32()
    rc = ctypes.windll.cfgmgr32.CM_Locate_DevNodeW(
        ctypes.byref(node), ctypes.create_unicode_buffer(target.instance), 0)
    return node if rc == 0 else None


@dataclass(frozen=True)
class KeyboardBinding:
    instance: str
    enhanced: bool
    present: bool
    system_driver: bool


def keyboard_binding(target: Target, key: str) -> KeyboardBinding | None:
    """Prefer a unique live HID instance, falling back to its saved vendor binding."""
    model = ("{00001812-0000-1000-8000-00805f9b34fb}_dev_vid&012717_pid&32b8_"
             f"rev&00a4_{target.address:012x}")
    return _keyboard_binding_for_models(key, (model,))


def _keyboard_binding_for_models(key, models):
    import winreg

    base = r"SYSTEM\CurrentControlSet"
    saved = []
    live = []
    for model in models:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{base}\Enum\BTHLEDEVICE\{model}") as device:
            children = list(_keys(device))
        for child in children:
            device = rf"{base}\Enum\BTHLEDEVICE\{model}"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, device + "\\" + child) as entry:
                try:
                    identity = remote_selection.container_key(winreg.QueryValueEx(entry, "ContainerID")[0])
                    driver = winreg.QueryValueEx(entry, "Driver")[0]
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{base}\Control\Class\{driver}") as props:
                        description = winreg.QueryValueEx(props, "DriverDesc")[0]
                        provider = winreg.QueryValueEx(props, "ProviderName")[0]
                        try:
                            inf = winreg.QueryValueEx(props, "InfPath")[0]
                        except FileNotFoundError:
                            inf = ""
                except (FileNotFoundError, ValueError):
                    continue
            if identity != key:
                continue
            instance = rf"BTHLEDEVICE\{model}\{child}".upper()
            node = ctypes.c_uint32()
            present = ctypes.windll.cfgmgr32.CM_Locate_DevNodeW(
                ctypes.byref(node), ctypes.create_unicode_buffer(instance), 0) == 0
            vendor = (description == "Quarbor Universal Keyboard Device"
                      and provider == "Quarbor Logic Technologies Inc.")
            binding = KeyboardBinding(instance, vendor, present, inf.lower() == "hidbthle.inf")
            if present:
                live.append(binding)
            elif vendor:
                saved.append(binding)
    choices = live or saved
    return choices[0] if len(choices) == 1 else None


def chromecast_keyboard_binding(key: str) -> KeyboardBinding | None:
    """Resolve the selected Chromecast A/B BLE HID service without guessing a node."""
    if os.name != "nt" or not remote_selection.valid_key(key):
        return None
    import winreg

    prefix = r"\{00001812-0000-1000-8000-00805f9b34fb\}_dev_vid&0[12]18d1_pid&9450_rev&011[0b]_"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\BTHLEDEVICE") as devices:
        models = tuple(name for name in _keys(devices)
                       if re.fullmatch(prefix + r"[0-9a-f]{12}", name, re.I))
    return _keyboard_binding_for_models(key, models)


def keyboard_driver_instances(published_inf: str) -> set[str]:
    """Include saved BLE input instances, even when the device is offline."""
    import winreg

    instances = set()
    base = r"SYSTEM\CurrentControlSet"
    driver_paths = {}
    try:
        devices = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base + r"\Enum\BTHLEDEVICE")
    except FileNotFoundError:
        return instances
    with devices:
        for model in _keys(devices):
            if not model.lower().startswith("{00001812-0000-1000-8000-00805f9b34fb}"):
                continue
            with winreg.OpenKey(devices, model) as nodes:
                for child in _keys(nodes):
                    try:
                        with winreg.OpenKey(nodes, child) as props:
                            driver = winreg.QueryValueEx(props, "Driver")[0]
                        if driver not in driver_paths:
                            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{base}\Control\Class\{driver}") as props:
                                driver_paths[driver] = winreg.QueryValueEx(props, "InfPath")[0].lower()
                    except FileNotFoundError:
                        continue
                    if driver_paths[driver] == published_inf:
                        instances.add(rf"BTHLEDEVICE\{model}\{child}".upper())
    return instances


def bound_keyboard(target: Target, key: str, *, present_only: bool) -> str | None:
    binding = keyboard_binding(target, key)
    if binding and binding.enhanced and (binding.present or not present_only):
        return binding.instance
    return None


def enhanced_keys_bound(key: str) -> bool:
    """Use the selected Xiaomi's current or saved driver binding."""
    try:
        target = selected_target(key, include_offline=True)
        return bool(target and bound_keyboard(target, key, present_only=False))
    except (OSError, ValueError):
        return False


def service_state(target: Target) -> str:
    cm = ctypes.windll.cfgmgr32
    node = _locate(target)
    if node is None:
        return "unknown"
    status, problem = ctypes.c_uint32(), ctypes.c_uint32()
    if cm.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem), node, 0):
        return "unknown"
    if problem.value or not status.value & 0x8:  # DN_STARTED
        return "unknown"
    child = ctypes.c_uint32()
    rc = cm.CM_Get_Child(ctypes.byref(child), node, 0)
    if rc == _NO_SUCH_NODE:
        return "empty"
    while rc == 0:
        name = ctypes.create_unicode_buffer(512)
        if cm.CM_Get_Device_IDW(child, name, len(name), 0):
            return "unknown"
        parts = name.value.split("\\")
        if len(parts) == 3 and parts[0].lower() == "bthledevice":
            match = _HID.fullmatch(parts[1])
            if match and int(match[1], 16) == target.address:
                if cm.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem), child, 0):
                    return "unknown"
                if not problem.value and status.value & 0x8:
                    return "ready"
        sibling = ctypes.c_uint32()
        rc = cm.CM_Get_Sibling(ctypes.byref(sibling), child, 0)
        child = sibling
    return "unknown"


class MissingServices:
    def __init__(self):
        self.missing_since = None
        self.attempted = False

    def due(self, state: str, now: float) -> bool:
        if state != "empty":
            self.missing_since = None
            if state == "ready":
                self.attempted = False
            return False
        if self.missing_since is None:
            self.missing_since = now
        return not self.attempted and now - self.missing_since >= 5


async def _reachable(target: Target) -> bool:
    from winrt.windows.devices.bluetooth import BluetoothCacheMode, BluetoothLEDevice
    from winrt.windows.foundation.collections import IVectorView  # register vector projections
    from . import atvv_protocol as proto

    device = await BluetoothLEDevice.from_bluetooth_address_async(target.address)
    if device is None:
        return False
    try:
        if device.bluetooth_address != target.address or not device.device_information.pairing.is_paired:
            return False
        result = await device.get_gatt_services_for_uuid_with_cache_mode_async(
            UUID(proto.VOICE_SERVICE_UUID), BluetoothCacheMode.UNCACHED)
        try:
            return (result.status.name == "SUCCESS" and len(result.services) == 1
                    and device.connection_status.name == "CONNECTED")
        finally:
            for service in result.services:
                service.close()
    finally:
        device.close()


async def reachable(target: Target) -> bool:
    try:
        return await asyncio.wait_for(_reachable(target), timeout=15)
    except (OSError, TimeoutError, RuntimeError):
        return False


def run_worker(key: str) -> int:
    """Run outside the UI/receiver lifetime so closing it cannot skip re-enable."""
    try:
        target = selected_target(key)
        if (target is None or remote_selection.saved_active_key() != key
                or service_state(target) != "empty"):
            return 2
        if not asyncio.run(reachable(target)):
            return 2
        if (remote_selection.saved_active_key() != key or selected_target(key) != target
                or service_state(target) != "empty"):
            return 2
        cm = ctypes.windll.cfgmgr32
        node = _locate(target)
        if node is None or cm.CM_Disable_DevNode(node, 4):  # UI_NOT_OK, never PERSIST
            return 3
        try:
            time.sleep(5)
        finally:
            # A devnode handle may change across removal. Resolve only this same instance.
            for _ in range(3):
                current = _locate(target)
                if current is not None and cm.CM_Enable_DevNode(current, 0) == 0:
                    break
                time.sleep(0.5)
            else:
                directory = ctypes.create_unicode_buffer(32768)
                length = ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory))
                if not 0 < length < len(directory):
                    return 4
                enable = subprocess.run([str(Path(directory.value) / "pnputil.exe"),
                                         "/enable-device", target.instance], check=False,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
                if enable.returncode:
                    return 4
        for _ in range(30):
            if service_state(target) == "ready":
                return 0
            time.sleep(0.2)
        return 5
    except (OSError, RuntimeError, ValueError):
        return 6


def launch_worker(key: str) -> int:
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        command = [sys.executable, FLAG, key]
    else:
        command = [sys.executable, "-m", "ovb_rc003", FLAG, key]
        source = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (source, env.get("PYTHONPATH"))))
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
                          check=False).returncode
