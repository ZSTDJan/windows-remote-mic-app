"""BLE 扫描：找出附近的 ATVV 语音遥控器。"""

from __future__ import annotations

import asyncio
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


def bleak_available() -> bool:
    return BleakClient is not None


async def scan(timeout: float = 10.0) -> List[Dict[str, object]]:
    """扫描 BLE 设备，返回能识别的遥控器 + 其他设备摘要。"""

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
    }


async def find_remote(
    device_id: Optional[str] = None,
    address: Optional[str] = None,
    timeout: float = 12.0,
) -> Optional[Dict[str, object]]:
    """找一台可用的遥控器：优先显式地址，其次按名称/ATVV 服务匹配。"""

    if address:
        return {"address": address, "name": "(指定地址)", "supported": True, "profile": device_id}

    results = await scan(timeout=timeout)
    supported = [item for item in results if item["supported"]]
    if device_id:
        preferred = [item for item in supported if item["profile"] == device_id]
        if preferred:
            preferred.sort(key=lambda item: -(item.get("rssi") or -999))
            return preferred[0]
        # 广播里没带名字、但确实广播了 ATVV 服务的设备：作为未知型号候选
        unknown = [item for item in supported if not item["profile"]]
        if unknown:
            unknown.sort(key=lambda item: -(item.get("rssi") or -999))
            return unknown[0]
        # 附近只有其它已知型号（例如配置的是 Chromecast 却只看到小米遥控器）：不要连错
        return None
    if supported:
        supported.sort(key=lambda item: -(item.get("rssi") or -999))
        return supported[0]
    return None


def make_client(address: str, disconnected_callback=None) -> "BleakClient":
    if BleakClient is None:
        raise RuntimeError("缺少 bleak（pip install bleak）")
    return BleakClient(address, disconnected_callback=disconnected_callback)
