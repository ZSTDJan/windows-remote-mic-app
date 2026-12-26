"""体检：一次性告诉你这台 Mac 上哪一环还没通，以及怎么补。

``remotemic doctor`` 会按顺序检查：Python 依赖 → 系统权限 → 遥控器（HID）→
BLE 语音 → 虚拟声卡 → 本地转写 → 配置。每项给出 ok/fail/warn 和修复建议。
"""

from __future__ import annotations

import asyncio
import platform
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from . import actions, audio, ble, devices, hid, mapping, transcribe

OK = "ok"
WARN = "warn"
FAIL = "fail"

MARK = {OK: "✓", WARN: "!", FAIL: "✗"}


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    fix: str = ""


@dataclass
class Report:
    checks: List[Check] = field(default_factory=list)

    def add(self, name: str, status: str, detail: str = "", fix: str = "") -> None:
        self.checks.append(Check(name, status, detail, fix))

    @property
    def failures(self) -> List[Check]:
        return [item for item in self.checks if item.status == FAIL]

    @property
    def warnings(self) -> List[Check]:
        return [item for item in self.checks if item.status == WARN]

    def render(self) -> str:
        width = max((len(item.name) for item in self.checks), default=8)
        lines = []
        for item in self.checks:
            detail = f"  {item.detail}" if item.detail else ""
            lines.append(f"{MARK[item.status]} {item.name.ljust(width)}{detail}")
            if item.fix and item.status != OK:
                for line in item.fix.strip().splitlines():
                    lines.append(f"    → {line}")
        lines.append("")
        if self.failures:
            lines.append(f"{len(self.failures)} 项需要处理；其余可用。")
        elif self.warnings:
            lines.append("基本可用，有提示项。")
        else:
            lines.append("全部通过，可以直接跑 `remotemic run`。")
        return "\n".join(lines)


def _check_deps(report: Report) -> None:
    report.add("Python", OK, f"{sys.version.split()[0]} / {platform.machine()}")
    for module_name, purpose in (
        ("bleak", "BLE 语音"),
        ("hid", "遥控器按键"),
        ("sounddevice", "音频输出"),
        ("numpy", "音频解码"),
        ("Quartz", "键盘/媒体键注入"),
    ):
        try:
            __import__(module_name)
            report.add(f"依赖 {module_name}", OK, purpose)
        except Exception:
            report.add(
                f"依赖 {module_name}",
                FAIL,
                f"缺少，{purpose} 不可用",
                f"pip install {module_name}",
            )


def _check_platform(report: Report) -> None:
    if platform.system() != "Darwin":
        report.add("系统", WARN, f"{platform.system()}（本移植只验证 macOS）")
    else:
        report.add("系统", OK, f"macOS {platform.mac_ver()[0]}")


def _check_permissions(report: Report) -> None:
    if not actions.HAS_QUARTZ:
        report.add("辅助功能权限", FAIL, "pyobjc(Quartz) 未安装", "pip install pyobjc-framework-Quartz")
    else:
        trusted = actions.accessibility_trusted()
        report.add(
            "辅助功能权限",
            OK if trusted else FAIL,
            "已授权，可注入按键" if trusted else "未授权：按键会被系统静默丢弃",
            "" if trusted else
            "系统设置 → 隐私与安全性 → 辅助功能：勾选本程序（或运行它的终端/iTerm），然后重启本程序",
        )
    im = hid.input_monitoring_status()
    if im is True:
        report.add("输入监控权限", OK, "已授权，可读取遥控器按键")
    elif im is False:
        report.add(
            "输入监控权限",
            FAIL,
            "已拒绝：无法读取遥控器 HID 按键",
            "系统设置 → 隐私与安全性 → 输入监控：勾选 RemoteMic（或运行它的终端），然后重启本程序",
        )
    else:
        report.add(
            "输入监控权限",
            WARN,
            "尚未授权或未确定（若读不到按键请开启）",
            "系统设置 → 隐私与安全性 → 输入监控：勾选 RemoteMic（或运行它的终端）",
        )


def _check_hid(report: Report, device_id: str) -> Optional[hid.HidDeviceInfo]:
    if not hid.available():
        report.add("遥控器(HID)", FAIL, "hidapi 未安装", "pip install hidapi")
        return None
    infos = hid.enumerate_remotes()
    if not infos:
        report.add(
            "遥控器(HID)",
            FAIL,
            "没有发现已配对的遥控器",
            "系统设置 → 蓝牙：配对遥控器（Chromecast Remote 或小米蓝牙语音遥控器 2 Pro）",
        )
        return None
    info = hid.pick_device(device_id)
    if info is None:
        names = ", ".join(sorted({item.profile_id or "?" for item in infos}))
        report.add("遥控器(HID)", WARN, f"发现 {names}，但不是配置里的 {device_id}", "改配置里的 device 字段")
        return infos[0]
    report.add(
        "遥控器(HID)",
        OK,
        f"{info.product_name or '(无名)'} VID=0x{info.vendor_id:04X} PID=0x{info.product_id:04X}",
    )
    return info


def _check_ble(report: Report, device_id: str, do_scan: bool = True, timeout: float = 8.0) -> None:
    if not ble.bleak_available():
        report.add("蓝牙(BLE)", FAIL, "bleak 未安装", "pip install bleak")
        return
    if not do_scan:
        report.add("蓝牙(BLE)", WARN, "跳过扫描（--no-ble）")
        return
    # 两款遥控器的语音都走 BLE ATVV（Chromecast 是设备发起的按住说话流），都需要扫描确认。
    async def _scan():
        return await ble.find_remote(device_id=device_id, timeout=timeout)

    try:
        target = asyncio.run(asyncio.wait_for(_scan(), timeout=timeout + 4.0))
    except Exception as exc:
        report.add(
            "蓝牙(BLE)",
            FAIL,
            f"扫描失败: {type(exc).__name__}: {exc}",
            "系统设置 → 隐私与安全性 → 蓝牙：允许本程序；或先 `remotemic sniff` 交互一次以触发授权",
        )
        return
    if target is None:
        report.add(
            "蓝牙(BLE)",
            WARN,
            "扫不到遥控器（HID 可能仍然正常，语音需要它）",
            "按一下遥控器按键唤醒；确认没有被手机占用",
        )
        return
    conn_tag = "已连接" if target.get("connected") else "广播中"
    rssi = target.get("rssi")
    rssi_text = f" rssi={rssi}" if rssi is not None else ""
    report.add("蓝牙(BLE)", OK, f"{target.get('name') or '?'} [{conn_tag}] @ {target.get('address')}{rssi_text}")


def _check_audio(report: Report, blackhole_name: str) -> None:
    if not audio.audio_available():
        report.add("虚拟声卡", FAIL, "sounddevice 未安装", "pip install sounddevice")
        return
    devices_list = audio.list_devices()
    inputs = [item for item in devices_list if item["inputs"] > 0]
    report.add("音频设备", OK if inputs else WARN, f"{len(devices_list)} 个设备，其中 {len(inputs)} 个可录音")
    if not inputs:
        report.add(
            "麦克风输入",
            WARN,
            "系统里没有任何可录音设备（这台 Mac mini 没有内置麦克风）",
            "装 BlackHole 后系统就有一个可录音的虚拟输入：brew install --cask blackhole-2ch",
        )

    found = audio.find_output_device(blackhole_name)
    if found is None:
        report.add(
            f"BlackHole({blackhole_name})",
            FAIL,
            "未安装：语音没法送进别的应用",
            "brew install --cask blackhole-2ch\n"
            "装好后重启（或 sudo killall coreaudiod）让系统识别；"
            "然后在 系统设置 → 声音 → 输入 里选 BlackHole 2ch",
        )
        return
    report.add(
        f"BlackHole({blackhole_name})",
        OK,
        f"device#{found['index']} '{found['name']}' {int(found['rate'])}Hz",
    )
    mic = audio.find_input_device(blackhole_name)
    if mic is None:
        report.add("BlackHole 回环", WARN, "只看到输出侧，录音侧缺失（可能被重命名）")
        return
    report.add("BlackHole 回环", OK, f"可录音 device#{mic['index']}")
    default_in = audio.default_input_device()
    if default_in is None or blackhole_name.casefold() not in default_in["name"].casefold():
        current = default_in["name"] if default_in else "无"
        report.add(
            "默认输入设备",
            WARN,
            f"当前为 {current}，不是 {blackhole_name}",
            "到 系统设置 → 声音 → 输入 选择 BlackHole 2ch，或在目标应用里单独选它作为麦克风",
        )
    else:
        report.add("默认输入设备", OK, f"已设为 {default_in['name']}")


def _check_asr(report: Report, cfg: mapping.VoiceConfig) -> None:
    if not cfg.transcribe:
        report.add("本地转写", WARN, "未启用（voice.transcribe=false）", "想“说话直接上屏”就打开它")
        return
    ok, reason = transcribe.binary_available(cfg.transcribe_command)
    if not ok:
        report.add("本地转写", FAIL, reason, transcribe.install_hint())
        return
    if not transcribe.model_exists(cfg.transcribe_model):
        report.add(
            "本地转写",
            FAIL,
            f"模型不存在: {cfg.transcribe_model}",
            "curl -L -o ~/models/ggml-base.bin "
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin",
        )
        return
    report.add("本地转写", OK, f"命令与模型就绪: {cfg.transcribe_model}")


def _check_config(report: Report, path: Optional[Path]) -> mapping.MappingConfig:
    target = Path(path) if path else mapping.DEFAULT_CONFIG_PATH
    if not target.exists():
        config = mapping.MappingConfig.load(target)
        saved = config.save(target)
        report.add("配置文件", OK, f"已生成默认配置 {saved}")
        return config
    try:
        config = mapping.MappingConfig.load(target)
    except Exception as exc:
        report.add("配置文件", FAIL, f"解析失败: {exc}", f"删掉重建：rm {target}")
        return mapping.MappingConfig.create_default(path=target)
    profile = devices.PROFILES.get(config.device)
    report.add(
        "配置文件",
        OK if profile else WARN,
        f"{target}（device={config.device}{'' if profile else ' 未知'}）",
    )
    return config


def run(config_path: Optional[Path] = None, do_scan: bool = True, scan_timeout: float = 6.0) -> Report:
    report = Report()
    _check_platform(report)
    _check_deps(report)
    _check_permissions(report)

    config = _check_config(report, config_path)
    _check_hid(report, config.device)
    if config.device == devices.CHROMECAST_REMOTE:
        if config.bt_log_recovery:
            report.add(
                "固件26.7按键恢复",
                OK,
                "已开启（options.bt_log_recovery=true）",
                "若仍无单键响应，请确保：1) 忘记设备→重置遥控器→重新加密配对；2) 安装描述文件 RemoteMic-BluetoothLogging.mobileconfig",
            )
        else:
            report.add(
                "固件26.7按键恢复",
                WARN,
                "未开启（options.bt_log_recovery=false）",
                "固件 26.7 单键短包会被 macOS BTLEServer 丢弃：可开启 options.bt_log_recovery 并安装仅限 com.apple.bluetooth 的描述文件",
            )
    _check_ble(report, config.device, do_scan=do_scan, timeout=scan_timeout)
    _check_audio(report, config.voice.blackhole_name)
    _check_asr(report, config.voice)
    report.add("录音目录", OK, str(Path.home() / "Library/Logs/remotemic-mac/voice"))
    return report


def main(config_path: Optional[Path] = None, do_scan: bool = True, scan_timeout: float = 6.0) -> int:
    report = run(config_path=config_path, do_scan=do_scan, scan_timeout=scan_timeout)
    print(report.render())
    return 1 if report.failures else 0
