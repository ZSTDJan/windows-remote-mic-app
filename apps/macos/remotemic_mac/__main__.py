"""命令行入口：``python -m remotemic_mac <子命令>``。

子命令一览：

* ``run``       菜单栏 App（默认）或 ``--headless`` 纯后台；
* ``doctor``    体检并给出修复建议；
* ``sniff``     扫 BLE，看遥控器是否在广播、ATVV 服务在不在；
* ``hid``       打印遥控器原始 HID 报告（验证按键解码）；
* ``mic-test``  录一段并给出 peak/verdict（验证虚拟声卡链路）；
* ``simulate``  不接硬件，直接注入按键走一遍映射（验证动作与权限）；
* ``show-config`` 打印生效配置 JSON。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Optional

from . import actions, audio, ble, daemon as daemon_mod, devices, doctor, hid, mapping, transcribe


def _config(path: Optional[str]) -> Optional[Path]:
    return Path(path).expanduser() if path else None


def cmd_run(args: argparse.Namespace) -> int:
    config_path = _config(args.config)
    if args.headless:
        return daemon_mod.run(
            config_path=config_path,
            dry_run=args.dry_run,
            verbose=not args.quiet,
            duration=args.duration,
        )
    from . import menubar

    return menubar.run(config_path=config_path, dry_run=args.dry_run, verbose=not args.quiet)


def cmd_doctor(args: argparse.Namespace) -> int:
    return doctor.main(
        config_path=_config(args.config),
        do_scan=not args.no_ble,
        scan_timeout=args.scan_timeout,
    )


def cmd_sniff(args: argparse.Namespace) -> int:
    results = asyncio.run(ble.scan_all(timeout=args.seconds))
    if not results:
        print("没有扫描到任何 BLE 设备。检查蓝牙权限，或先按一下遥控器唤醒它。")
        return 1
    results.sort(key=lambda item: (not item["supported"], not item.get("connected")))
    print(f"{'可用':<4} {'状态':<6} {'RSSI':>5}  {'名称':<28} 地址 / profile")
    for item in results:
        mark = "★" if item["supported"] else " "
        state = "[已连接]" if item.get("connected") else ""
        print(
            f"{mark:<4} {state:<6} {str(item.get('rssi') or '-'):>5}  "
            f"{str(item.get('name') or '(无名)'):<28} {item['address']} {item.get('profile') or ''}"
        )
    return 0


def cmd_hid(args: argparse.Namespace) -> int:
    hid.dump(seconds=args.seconds)
    return 0


def cmd_mic_test(args: argparse.Namespace) -> int:
    if not audio.audio_available():
        print("缺少 sounddevice：pip install sounddevice")
        return 1
    devices_list = audio.list_devices()
    print("音频设备：")
    for item in devices_list:
        role = []
        if item["inputs"]:
            role.append(f"in{item['inputs']}")
        if item["outputs"]:
            role.append(f"out{item['outputs']}")
        print(f"  [{item['index']:>2}] {item['name']}  ({','.join(role) or '无'}) @ {int(item['rate'])}Hz")

    found = audio.find_input_device(args.device)
    if found is None:
        print(f"\n找不到可录音设备 {args.device!r}。先装 BlackHole：brew install --cask blackhole-2ch && sudo killall coreaudiod")
        return 1
    print(f"\n从 {found['name']!r} 录 {args.seconds:.0f} 秒…（按住遥控器语音键说话）")
    result = audio.record_microphone(seconds=args.seconds, device_name=args.device)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def cmd_simulate(args: argparse.Namespace) -> int:
    d = daemon_mod.Daemon(
        config_path=_config(args.config),
        dry_run=True if args.dry_run else False,
        verbose=True,
    )
    d.executor.dry_run = True if args.dry_run else d.executor.dry_run
    print(f"配置文件: {d.config.path}")
    print(f"设备: {d.config.device}")
    print(f"dry-run: {d.executor.dry_run}（True 时不真的按键）")

    button = args.button
    binding = d.config.bindings.get(button)
    if binding is None:
        print(f"配置里没有按钮 {button!r}；可用: {', '.join(sorted(d.config.bindings))}")
        return 1

    print(f"{button}: single={binding.single.kind} double={binding.double.kind if binding.double else '-'} "
          f"long={binding.long.kind if binding.long else '-'}")

    def pump(seconds: float) -> None:
        """按真实时钟推进手势状态机，模拟 daemon 的 tick 循环。"""

        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for fired in d.router.tick(time.monotonic()):
                d._fire(fired.button, fired.trigger)
            time.sleep(0.02)

    d.inject(button, "down")
    if args.double:
        pump(args.hold)
        d.inject(button, "up")
        pump(0.08)
        d.inject(button, "down")
        pump(min(args.hold, 0.08))
        d.inject(button, "up")
    else:
        pump(args.hold)
        d.inject(button, "up")
    pump(0.8)  # 让延时单击/连发收尾

    print(f"已执行动作数: {d.action_count}")
    return 0


def cmd_show_config(args: argparse.Namespace) -> int:
    config = mapping.MappingConfig.load(_config(args.config))
    print(json.dumps(config.to_json(), ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="remotemic",
        description="macOS 上的蓝牙语音遥控器桥：按键注入 + 按住说话 + 可选本地转写",
    )
    parser.add_argument("--config", help="配置文件路径（默认 ~/.config/remotemic-mac/config.json）")
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="启动（默认菜单栏）")
    run_p.add_argument("--headless", action="store_true", help="不开菜单栏，纯后台运行")
    run_p.add_argument("--dry-run", action="store_true", help="不真正注入按键，只打日志")
    run_p.add_argument("--quiet", action="store_true", help="减少输出")
    run_p.add_argument("--duration", type=float, default=None, help="运行 N 秒后自动退出（自测）")
    run_p.set_defaults(func=cmd_run)

    doc_p = sub.add_parser("doctor", help="体检")
    doc_p.add_argument("--no-ble", action="store_true", help="跳过蓝牙扫描")
    doc_p.add_argument("--scan-timeout", type=float, default=6.0)
    doc_p.set_defaults(func=cmd_doctor)

    sniff_p = sub.add_parser("sniff", help="扫描 BLE 设备")
    sniff_p.add_argument("--seconds", type=float, default=8.0)
    sniff_p.set_defaults(func=cmd_sniff)

    hid_p = sub.add_parser("hid", help="打印遥控器原始 HID 报告")
    hid_p.add_argument("--seconds", type=float, default=20.0)
    hid_p.set_defaults(func=cmd_hid)

    mic_p = sub.add_parser("mic-test", help="录一段验证虚拟声卡")
    mic_p.add_argument("--seconds", type=float, default=3.0)
    mic_p.add_argument("--device", default="BlackHole")
    mic_p.set_defaults(func=cmd_mic_test)

    sim_p = sub.add_parser("simulate", help="注入一个按键走一遍映射（无需硬件）")
    sim_p.add_argument("button", help="按钮名，如 ok/back/mic/up")
    sim_p.add_argument("--hold", type=float, default=0.08, help="按住时长，>0.55 触发长按")
    sim_p.add_argument("--double", action="store_true", help="在双击窗口内按两下，触发 double")
    sim_p.add_argument("--dry-run", action="store_true", default=True, help="只打日志（默认开）")
    sim_p.add_argument("--real", dest="dry_run", action="store_false", help="真的注入按键")
    sim_p.set_defaults(func=cmd_simulate)

    cfg_p = sub.add_parser("show-config", help="打印生效配置")
    cfg_p.set_defaults(func=cmd_show_config)

    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        args = parser.parse_args(["run"] + (argv or sys.argv[1:]))
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
