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

from . import actions, daemon as daemon_mod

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
    ("ble", "语音链路: 未连接"),
    ("voice", "麦克风: 空闲"),
    ("caps", "能力: 未协商"),
    ("actions", "已执行动作: 0"),
)

_ACTION_ROWS = (
    ("重新连接 HID", "reconnectHid:"),
    ("重载配置", "reloadConfig:"),
    ("打开配置文件", "openConfig:"),
    ("打开日志", "openLog:"),
    ("打开录音目录", "openVoice:"),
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

    def reconnectHid_(self, sender):
        self.owner._reconnect_hid(sender)

    def reloadConfig_(self, sender):
        self.owner._reload_config(sender)

    def openConfig_(self, sender):
        self.owner._open_config(sender)

    def openLog_(self, sender):
        self.owner._open_log(sender)

    def openVoice_(self, sender):
        self.owner._open_voice(sender)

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
        if status["dry_run"]:
            title = STATUS_ICONS["dry-run"]
        if status["voice"]["recording"]:
            title = STATUS_ICONS["recording"]
        elif not status["hid"]["connected"]:
            title = STATUS_ICONS["no-hid"]
        elif not status["ble"]["connected"] and status["device"] != "chromecast-remote":
            title = STATUS_ICONS["ble-off"]
        if self.status_item is not None:
            button = self.status_item.button()
            if button is not None:
                button.setTitle_(title)

        hid = status["hid"]
        self._set("hid", f"遥控器: {hid['name'] or '未连接'}" + (f"（{hid['reports']} 帧）" if hid["connected"] else ""))
        self._set("ble", f"语音链路: {'已连接' if status['ble']['connected'] else '未连接'}")
        voice = status["voice"]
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

    def _reconnect_hid(self, _sender=None) -> None:
        reader = getattr(self.daemon, "_hid_reader", None)
        if reader is not None:
            threading.Thread(target=reader.stop, daemon=True).start()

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
