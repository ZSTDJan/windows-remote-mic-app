"""BLE 扫描：找出附近的 ATVV 语音遥控器。"""

from __future__ import annotations

import asyncio
import sys
from contextvars import ContextVar
from typing import Dict, List, Optional

from . import devices

try:
    from bleak import BleakClient, BleakScanner  # type: ignore
    from bleak.exc import BleakError  # type: ignore
except Exception:  # pragma: no cover
    BleakClient = None  # type: ignore
    BleakError = Exception  # type: ignore

    class BleakScanner:  # type: ignore
        @staticmethod
        async def discover(*args, **kwargs):
            raise RuntimeError("缺少 bleak（pip install bleak）")


from .atvv import VOICE_SERVICE_UUID  # noqa: E402

ATVV_SERVICE_UUID = VOICE_SERVICE_UUID.lower()
_HID_SERVICE_UUIDS = ("1812", "180F")
_target_device_id: ContextVar[Optional[str]] = ContextVar("_target_device_id", default=None)


def bleak_available() -> bool:
    return BleakClient is not None


async def retrieve_connected(timeout: float = 3.0) -> List[Dict[str, object]]:
    """通过 CoreBluetooth 查询系统已连接的 BLE 外设（已配对遥控器停止广播后仍可找到）。"""

    if sys.platform != "darwin" or BleakClient is None:
        return []
    try:
        from CoreBluetooth import CBUUID  # type: ignore
        from bleak.backends.corebluetooth.CentralManagerDelegate import (  # type: ignore
            CentralManagerDelegate,
        )
        from bleak.backends.device import BLEDevice  # type: ignore
    except Exception:
        return []

    manager = CentralManagerDelegate()
    # 等待 CoreBluetooth 就绪；TimeoutError 原样上抛，便于上层提示授予蓝牙权限
    await asyncio.wait_for(manager.wait_until_ready(), timeout=timeout)

    by_address: Dict[str, Dict[str, object]] = {}
    queries = (
        ([VOICE_SERVICE_UUID], True),
        (_HID_SERVICE_UUIDS, False),
    )
    for uuid_strs, is_atvv in queries:
        try:
            cb_uuids = [CBUUID.UUIDWithString_(u) for u in uuid_strs]
            peripherals = manager.central_manager.retrieveConnectedPeripheralsWithServices_(cb_uuids) or []
        except Exception:
            continue
        for peripheral in peripherals:
            try:
                address = str(peripheral.identifier().UUIDString())
                name = str(peripheral.name() or "")
            except Exception:
                continue
            profile = devices.find_profile_by_name(name)
            services = [u.lower() for u in uuid_strs] if is_atvv else []
            supported = bool(is_atvv or profile)
            existing = by_address.get(address)
            if existing is not None:
                if is_atvv and not existing.get("atvv"):
                    existing["atvv"] = True
                    existing["supported"] = True
                    existing_services = list(existing.get("services") or [])
                    if ATVV_SERVICE_UUID not in existing_services:
                        existing_services.append(ATVV_SERVICE_UUID)
                    existing["services"] = existing_services
                if not existing.get("name") and name:
                    existing["name"] = name
                    if profile is not None:
                        existing["profile"] = profile.id
                        existing["profile_name"] = profile.display_name
                        existing["supported"] = True
                continue
            ble_device = BLEDevice(address, name, (peripheral, manager))
            by_address[address] = {
                "address": address,
                "name": name,
                "rssi": None,
                "services": services,
                "atvv": is_atvv,
                "profile": profile.id if profile else None,
                "profile_name": profile.display_name if profile else None,
                "supported": supported,
                "connected": True,
                "ble_device": ble_device,
            }
    return list(by_address.values())


def _matches_target(item: Dict[str, object], device_id: Optional[str]) -> bool:
    if not item.get("supported"):
        return False
    if device_id:
        return bool(
            item.get("profile") == device_id
            or (not item.get("profile") and item.get("atvv"))
        )
    return True


async def _discover_raw(timeout: float = 10.0) -> List[Dict[str, object]]:
    try:
        discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)
    except TypeError:
        discovered = await BleakScanner.discover(timeout=timeout)

    results: List[Dict[str, object]] = []
    if isinstance(discovered, dict):
        for address, payload in discovered.items():
            device, adv = payload
            results.append(_describe(address, device, adv))
    else:
        for device in discovered:
            results.append(_describe(device.address, device, None))
    return results


def _merge_results(
    connected: List[Dict[str, object]],
    discovered: List[Dict[str, object]],
) -> List[Dict[str, object]]:
    merged: Dict[str, Dict[str, object]] = {}
    for item in connected:
        addr = str(item.get("address"))
        merged[addr] = dict(item)
    for item in discovered:
        addr = str(item.get("address"))
        existing = merged.get(addr)
        if existing is None:
            merged[addr] = dict(item)
            continue
        # 保留已连接外设对象（直连更快且免扫描），仅补充 RSSI / 服务 UUID / 名称
        if existing.get("rssi") is None and item.get("rssi") is not None:
            existing["rssi"] = item["rssi"]
        if item.get("atvv") and not existing.get("atvv"):
            existing["atvv"] = True
            existing["supported"] = True
        if not existing.get("name") and item.get("name"):
            existing["name"] = item["name"]
        if not existing.get("profile") and item.get("profile"):
            existing["profile"] = item["profile"]
            existing["profile_name"] = item["profile_name"]
            existing["supported"] = True
        if item.get("services"):
            seen = list(existing.get("services") or [])
            for uuid in item["services"]:
                if uuid not in seen:
                    seen.append(uuid)
            existing["services"] = seen
    return list(merged.values())


async def scan(timeout: float = 10.0) -> List[Dict[str, object]]:
    """扫描 BLE 设备（优先查系统已连接外设，命中目标型号时直接返回）。"""

    try:
        connected = await retrieve_connected(timeout=min(timeout, 3.0))
    except asyncio.TimeoutError:
        raise
    except Exception:
        connected = []

    target_id = _target_device_id.get()
    if any(_matches_target(item, target_id) for item in connected):
        return connected

    discovered = await _discover_raw(timeout=timeout)
    return _merge_results(connected, discovered)


async def scan_all(timeout: float = 10.0) -> List[Dict[str, object]]:
    """完整扫描：始终合并系统已连接外设与广播扫描结果（供 sniff 诊断用）。"""

    try:
        connected = await retrieve_connected(timeout=min(timeout, 3.0))
    except asyncio.TimeoutError:
        raise
    except Exception:
        connected = []

    discovered = await _discover_raw(timeout=timeout)
    return _merge_results(connected, discovered)


def _describe(address: str, device, adv) -> Dict[str, object]:
    name = getattr(device, "name", None) or ""
    rssi = getattr(adv, "rssi", None) if adv is not None else getattr(device, "rssi", None)
    uuids = [str(item).lower() for item in getattr(adv, "service_uuids", []) or []] if adv is not None else []
    profile = devices.find_profile_by_name(name)
    atvv = ATVV_SERVICE_UUID in uuids
    return {
        "address": address,
        "name": name,
        "rssi": rssi,
        "services": uuids,
        "atvv": atvv,
        "profile": profile.id if profile else None,
        "profile_name": profile.display_name if profile else None,
        # 小米遥控器广播 ATVV 服务；Chromecast 遥控器通常只在广播名里出现，
        # 两者都算候选，具体型号由 profile 决定
        "supported": bool(atvv or profile),
        "connected": False,
        "ble_device": device,
    }


async def find_remote(
    device_id: Optional[str] = None,
    address: Optional[str] = None,
    timeout: float = 12.0,
    *,
    connected_only: bool = False,
) -> Optional[Dict[str, object]]:
    """找一台可用的遥控器：优先显式地址，其次按已连接/名称/ATVV 服务匹配。

    ``connected_only=True`` 时仅查询系统已连接外设（不发起广播扫描，避免抢连未配对遥控器
    而导致 macOS BTLEServer 拒绝为未加密链路创建 HID 按键设备）。
    """

    if address:
        return {"address": address, "name": "(指定地址)", "supported": True, "profile": device_id}

    if connected_only:
        try:
            results = await retrieve_connected(timeout=min(timeout, 3.0))
        except asyncio.TimeoutError:
            raise
        except Exception:
            results = []
    else:
        token = _target_device_id.set(device_id)
        try:
            results = await scan(timeout=timeout)
        finally:
            _target_device_id.reset(token)

    def sort_key(item: Dict[str, object]) -> tuple:
        return (0 if item.get("connected") else 1, -(item.get("rssi") or -999))

    supported = [item for item in results if item["supported"]]
    if device_id:
        preferred = [item for item in supported if item["profile"] == device_id]
        if preferred:
            preferred.sort(key=sort_key)
            return preferred[0]
        # 广播里没带名字、但确实广播了 ATVV 服务的设备：作为未知型号候选
        unknown = [item for item in supported if not item["profile"]]
        if unknown:
            unknown.sort(key=sort_key)
            return unknown[0]
        # 附近只有其它已知型号（例如配置的是 Chromecast 却只看到小米遥控器）：不要连错
        return None
    if supported:
        supported.sort(key=sort_key)
        return supported[0]
    return None


def make_client(
    address: str,
    disconnected_callback=None,
    *,
    ble_device=None,
    services: Optional[List[str]] = None,
) -> "BleakClient":
    if BleakClient is None:
        raise RuntimeError("缺少 bleak（pip install bleak）")
    target = ble_device if ble_device is not None else address
    if services:
        try:
            return BleakClient(
                target,
                disconnected_callback=disconnected_callback,
                services=set(services),
            )
        except TypeError:
            pass
    return BleakClient(target, disconnected_callback=disconnected_callback)
