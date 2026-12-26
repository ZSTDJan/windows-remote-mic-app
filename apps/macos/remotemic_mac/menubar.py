"""菜单栏外壳（原生 AppKit，纯 PyObjC）：没有窗口、点开就能看状态、随手重连和改配置。

为什么不用 rumps：在 macOS 27 上实测 rumps 0.4.0 的 NSStatusItem 落位失败
（isVisible 为 True，但按钮窗口高度为 0，菜单栏里看不到任何图标）。
这里直接用 NSStatusBar / NSMenu / NSTimer，原生探针已验证图标能正常出现。
"""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import Optional

from . import actions, btlog, daemon as daemon_mod, transcribe

try:
    import objc  # type: ignore
    from AppKit import (  # type: ignore
        NSAlert,
        NSApplication,
        NSApplicationActivationPolicyAccessory,
        NSMenu,
        NSMenuItem,
        NSStatusBar,
    )
    from Foundation import NSObject, NSTimer  # type: ignore

    _HAS_APPKIT = True
except Exception:  # pragma: no cover
    objc = None  # type: ignore
    _HAS_APPKIT = False

    class NSObject:  # type: ignore
        pass


STATUS_ICONS = {
    "ready": "🎤",
    "recording": "🔴",
    "no-hid": "🎤̶",
    "ble-off": "🎤?",
    "dry-run": "🧪",
}

_STATUS_ROWS = (
    ("hid", "遥控器: 未连接"),
    ("btlog", "按键恢复(26.7): 未启用"),
    ("ble", "语音链路: 未连接"),
    ("bh", "虚拟麦克风: 检测中"),
    ("mode", "语音模式: 按住说话"),
    ("voice", "麦克风: 空闲"),
    ("caps", "能力: 未协商"),
    ("actions", "已执行动作: 0"),
)

_ACTION_ROWS = (
    ("断开蓝牙去系统配对（暂停 2 分钟）", "pauseForPairing:"),
    ("重新连接蓝牙 (HID + 语音)", "reconnectAll:"),
    ("切换固件 26.7 按键恢复（开/关）", "toggleBtLogRecovery:"),
    ("安装蓝牙日志描述文件（修复 26.7 单键）", "installLoggingProfile:"),
    ("切换语音模式（按住 / 开关）", "toggleVoiceMode:"),
    ("试听最近录音", "playLastVoice:"),
    ("重载配置", "reloadConfig:"),
    ("打开配置文件", "openConfig:"),
    ("打开日志", "openLog:"),
    ("打开录音目录", "openVoice:"),
    ("声音设置…", "openSound:"),
    ("蓝牙设置…", "openBluetooth:"),
    ("输入监控设置…", "openInputMonitoring:"),
    ("辅助功能设置…", "openAccessibility:"),
    ("复制诊断信息", "copyDiag:"),
    ("按住说话说明", "help:"),
)


class _MenuTarget(NSObject):
    """NSMenu / NSTimer 的 Objective-C 回调目标。"""

    def initWithOwner_(self, owner):
        self = objc.super(_MenuTarget, self).init()
        if self is None:
            return None
        self.owner = owner
        return self

    def tick_(self, _timer):
        self.owner._tick()

    def pauseForPairing_(self, sender):
        self.owner._pause_for_pairing(sender)

    def reconnectAll_(self, sender):
        self.owner._reconnect_all(sender)

    def toggleBtLogRecovery_(self, sender):
        self.owner._toggle_bt_log_recovery(sender)

    def installLoggingProfile_(self, sender):
        self.owner._install_logging_profile(sender)

    def toggleVoiceMode_(self, sender):
        self.owner._toggle_voice_mode(sender)

    def playLastVoice_(self, sender):
        self.owner._play_last_voice(sender)

    def reloadConfig_(self, sender):
        self.owner._reload_config(sender)

    def openConfig_(self, sender):
        self.owner._open_config(sender)

    def openLog_(self, sender):
        self.owner._open_log(sender)

    def openVoice_(self, sender):
        self.owner._open_voice(sender)

    def openSound_(self, sender):
        self.owner._open_sound(sender)

    def openBluetooth_(self, sender):
        self.owner._open_bluetooth(sender)

    def openInputMonitoring_(self, sender):
        self.owner._open_input_monitoring(sender)

    def openAccessibility_(self, sender):
        self.owner._open_accessibility(sender)

    def copyDiag_(self, sender):
        self.owner._copy_diag(sender)

    def help_(self, sender):
        self.owner._help(sender)

    def quit_(self, sender):
        self.owner._quit(sender)


def _osascript_quote(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace('"', '\\"')


class MenuBarApp:
    """原生状态栏应用：一个 NSStatusItem + 一个 NSMenu + 每秒刷新。"""

    def __init__(self, daemon: daemon_mod.Daemon) -> None:
        self.daemon = daemon
        self.status_item = None
        self.menu = None
        self._target = None
        self._timer = None
        self._status_items = {}
        self._stopped = False

    # ------------------------------------------------------------------ 构建

    def build(self):
        if not _HAS_APPKIT:
            raise RuntimeError("缺少 pyobjc（pip install pyobjc-framework-Cocoa）")

        nsapp = NSApplication.sharedApplication()
        nsapp.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

        self._target = _MenuTarget.alloc().initWithOwner_(self)

        status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(-1)
        self.status_item = status_item
        button = status_item.button()
        if button is not None:
            button.setTitle_(STATUS_ICONS["ready"])
            button.setToolTip_("RemoteMic：点击查看状态")

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        self.menu = menu

        # 状态行（不可点击）
        for key, title in _STATUS_ROWS:
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, None, "")
            if item is None:
                raise RuntimeError("创建菜单项失败")
            menu.addItem_(item)
            self._status_items[key] = item

        menu.addItem_(NSMenuItem.separatorItem())

        # 操作行
        for title, selector in _ACTION_ROWS:
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, selector, "")
            item.setTarget_(self._target)
            menu.addItem_(item)

        menu.addItem_(NSMenuItem.separatorItem())
        quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("退出 RemoteMic", "quit:", "")
        quit_item.setTarget_(self._target)
        menu.addItem_(quit_item)

        status_item.setMenu_(menu)

        self._timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            1.0, self._target, "tick:", None, True
        )
        self._tick()
        return status_item

    # ----------------------------------------------------------------- 刷新

    def _tick(self, _sender=None) -> None:
        try:
            status = self.daemon.status()
        except Exception:
            return
        title = STATUS_ICONS["ready"]
        if status["voice"]["recording"]:
            title = STATUS_ICONS["recording"]
        elif status["dry_run"]:
            title = STATUS_ICONS["dry-run"]
        elif status["ble"]["connected"]:
            title = STATUS_ICONS["ready"]
        elif status["hid"]["connected"]:
            title = STATUS_ICONS["ble-off"]
        else:
            title = STATUS_ICONS["no-hid"]
        if self.status_item is not None:
            button = self.status_item.button()
            if button is not None:
                button.setTitle_(title)

        hid = status["hid"]
        if hid["connected"]:
            self._set("hid", f"遥控器: {hid['name'] or '已连接'}（{hid['reports']} 帧）")
        elif status["ble"]["connected"]:
            self._set("hid", "遥控器按键(HID): 未配对（请点下方暂停配对）")
        else:
            self._set("hid", "遥控器: 未连接")
        btl = status.get("btlog") or {}
        if not btl.get("enabled"):
            self._set("btlog", "按键恢复(26.7): 未启用")
        elif btl.get("reports", 0) > 0:
            self._set("btlog", f"按键恢复(26.7): 已生效（已捕获 {btl['reports']} 帧）")
        elif btl.get("private_masked"):
            self._set("btlog", "按键恢复(26.7): 需安装描述文件（日志被脱敏）")
        elif not hid["connected"]:
            self._set("btlog", "按键恢复(26.7): 等待加密配对（HID未创建）")
        else:
            self._set("btlog", "按键恢复(26.7): 监听中（按遥控器键测试）")
        self._set("ble", f"语音链路: {'已连接' if status['ble']['connected'] else '未连接'}")
        bh = status.get("blackhole") or {}
        if not bh.get("installed"):
            self._set("bh", "虚拟麦克风: 未安装 BlackHole 2ch")
        elif bh.get("is_default"):
            self._set("bh", f"虚拟麦克风: {bh.get('input_name') or 'BlackHole'}（默认输入）")
        else:
            self._set("bh", f"虚拟麦克风: {bh.get('input_name') or 'BlackHole'}（未设默认）")
        voice = status["voice"]
        mode_text = "点击开关" if voice.get("mode") == "toggle" else "按住说话"
        self._set("mode", f"语音模式: {mode_text}")
        if voice["recording"]:
            self._set("voice", f"麦克风: 录音中 {voice['elapsed']}s（{voice['sink']}）")
        else:
            last = voice.get("last") or {}
            tail = f"，上次 {last.get('seconds')}s/{last.get('verdict')}" if last else ""
            self._set("voice", f"麦克风: 空闲（{voice['sink']}）{tail}")
        self._set("caps", f"能力: {status['ble']['caps']}")
        self._set("actions", f"已执行动作: {status['actions']}")

    def _set(self, key: str, title: str) -> None:
        item = self._status_items.get(key)
        if item is not None and item.title() != title:
            item.setTitle_(title)

    # ------------------------------------------------------------------ 菜单

    def _pause_for_pairing(self, _sender=None) -> None:
        pause = getattr(self.daemon.link, "pause_for_pairing", None)
        if pause is not None:
            pause(120.0)
        actions.Executor().open_url("x-apple.systempreferences:com.apple.BluetoothSettings")
        self._notify("RemoteMic", "已暂停蓝牙 2 分钟", "请在系统设置 → 蓝牙 中完成遥控器配对（按住 主页+返回 3 秒）")

    def _reconnect_all(self, _sender=None) -> None:
        readers = list(getattr(self.daemon, "_hid_readers", []) or [])
        if not readers:
            reader = getattr(self.daemon, "_hid_reader", None)
            if reader is not None:
                readers = [reader]
        for reader in readers:
            threading.Thread(target=reader.stop, daemon=True).start()
        force_reconnect = getattr(self.daemon.link, "force_reconnect", None)
        if force_reconnect is not None:
            force_reconnect()
        self._notify("RemoteMic", "正在重连", "已触发 HID 与 BLE 语音链路重连")

    def _toggle_bt_log_recovery(self, _sender=None) -> None:
        current = bool(getattr(self.daemon.config, "bt_log_recovery", False))
        next_state = not current
        setter = getattr(self.daemon, "set_bt_log_recovery", None)
        if setter is not None:
            setter(next_state)
        self._notify(
            "RemoteMic",
            "固件 26.7 按键恢复已" + ("开启" if next_state else "关闭"),
            "已启用蓝牙日志恢复（仅限 com.apple.bluetooth）" if next_state else "已停止监听蓝牙调试日志",
        )
        self._tick()

    def _install_logging_profile(self, _sender=None) -> None:
        profile_path = btlog.write_logging_profile()
        executor = actions.Executor()
        executor.open_url(str(profile_path))
        executor.open_url("x-apple.systempreferences:com.apple.Profiles-Settings.extension")
        self._notify(
            "RemoteMic",
            "已打开描述文件",
            "请在 系统设置 → 通用 → 设备管理 中点击安装「RemoteMic 蓝牙按键兼容日志」",
        )

    def _toggle_voice_mode(self, _sender=None) -> None:
        current = self.daemon.config.voice.mode
        next_mode = "toggle" if current == "hold" else "hold"
        self.daemon.config.voice.mode = next_mode
        self.daemon.link.voice_mode = next_mode
        try:
            self.daemon.config.save()
        except Exception:
            pass
        label = "点击开关（免按住）" if next_mode == "toggle" else "按住说话"
        self._notify("RemoteMic", "语音模式已切换", label)
        self._tick()

    def _play_last_voice(self, _sender=None) -> None:
        wav_path = getattr(self.daemon.voice, "last_wav_path", None)
        if wav_path is None or not Path(wav_path).exists():
            self._notify("RemoteMic", "没有可试听录音", "WAV 仅在未装 BlackHole 或开启转写时保留")
            return
        if not transcribe.playback(Path(wav_path)):
            self._notify("RemoteMic", "播放失败", str(wav_path))

    def _reload_config(self, _sender=None) -> None:
        self.daemon.reload_config()

    def _open_config(self, _sender=None) -> None:
        path = Path(self.daemon.config.path)
        if not path.exists():
            self.daemon.config.save(path)
            actions.Executor().open_url(str(path.parent))
        else:
            actions.Executor().open_url(str(path))

    def _open_log(self, _sender=None) -> None:
        daemon_mod.LOG_DIR.mkdir(parents=True, exist_ok=True)
        actions.Executor().open_url(str(daemon_mod.LOG_DIR))

    def _open_voice(self, _sender=None) -> None:
        daemon_mod.VOICE_DIR.mkdir(parents=True, exist_ok=True)
        actions.Executor().open_url(str(daemon_mod.VOICE_DIR))

    def _open_sound(self, _sender=None) -> None:
        actions.Executor().open_url("x-apple.systempreferences:com.apple.Sound-Settings.extension")

    def _open_bluetooth(self, _sender=None) -> None:
        actions.Executor().open_url("x-apple.systempreferences:com.apple.BluetoothSettings")

    def _open_input_monitoring(self, _sender=None) -> None:
        actions.Executor().open_url(
            "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"
        )

    def _open_accessibility(self, _sender=None) -> None:
        actions.Executor().open_url(
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
        )

    def _notify(self, title: str, subtitle: str, text: str) -> None:
        script = (
            f'display notification "{_osascript_quote(text)}" '
            f'with title "{_osascript_quote(title)}" subtitle "{_osascript_quote(subtitle)}"'
        )
        try:
            subprocess.run(["osascript", "-e", script], check=False, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    def _copy_diag(self, _sender=None) -> None:
        status = self.daemon.status()
        lines = [f"{key}: {value}" for key, value in status.items()]
        payload = "\n".join(str(line) for line in lines)
        try:
            subprocess.run(["pbcopy"], input=payload.encode(), check=False, timeout=5)
            self._notify("RemoteMic", "诊断信息已复制", "粘贴到对话里即可")
        except Exception:
            pass

    def _help(self, _sender=None) -> None:
        if not _HAS_APPKIT:
            return
        try:
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        except Exception:
            pass
        alert = NSAlert.alloc().init()
        alert.setMessageText_("按住说话")
        alert.setInformativeText_(
            "1. 语音键按住 → 说话 → 松开：声音写进 BlackHole 2ch。\n"
            "2. 在目标应用里把麦克风选成 BlackHole 2ch。\n"
            "3. 打开 voice.transcribe 可让本地 whisper 把话转成文字直接上屏。\n"
            "4. 首次使用需在 系统设置 → 隐私与安全性 里授予：蓝牙、辅助功能、麦克风。"
        )
        alert.addButtonWithTitle_("好")
        alert.runModal()

    def _quit(self, _sender=None) -> None:
        self._stopped = True
        try:
            self.daemon.stop()
        except Exception:
            pass
        NSApplication.sharedApplication().terminate_(None)

    # ------------------------------------------------------------------- 运行

    def run(self) -> None:
        self.build()
        NSApplication.sharedApplication().run()


def run(config_path: Optional[Path] = None, dry_run: bool = False, verbose: bool = True) -> int:
    daemon_mod.setup_logging(verbose=verbose)
    d = daemon_mod.Daemon(config_path=config_path, dry_run=dry_run, verbose=verbose)
    d.start()
    app = MenuBarApp(d)
    try:
        app.run()
    finally:
        if not app._stopped:
            d.stop()
    return 0
