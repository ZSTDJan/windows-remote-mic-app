"""macOS 侧的“执行器”：把映射动作变成真实的系统输入。

替换 Windows 版的 uiautomation / SendInput / win32 调用：

* 键盘：``CGEventCreateKeyboardEvent`` + ``CGEventPost(kCGHIDEventTap)``；
* 文本：``CGEventKeyboardSetUnicodeString``，中文可直接上屏；
* 媒体键（音量/播放/亮度）：``NSEvent`` 系统定义事件；
* 鼠标：``CGEventCreateMouseEvent``（点击当前光标位置）；
* 打开程序/链接/命令：``open`` 与 ``/bin/zsh -lc``。

需要“辅助功能（Accessibility）”权限，否则按键会被系统静默丢弃。
"""

from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

try:  # 允许在没有 pyobjc 的机器上导入本模块跑单元测试
    import Quartz  # type: ignore
    from AppKit import NSEvent, NSSystemDefined  # type: ignore

    HAS_QUARTZ = True
except Exception:  # pragma: no cover - 非 macOS/缺 pyobjc 环境
    Quartz = None  # type: ignore
    NSEvent = None  # type: ignore
    NSSystemDefined = 0
    HAS_QUARTZ = False

# AXIsProcessTrusted 在 ApplicationServices 框架里；pyobjc 的 Quartz 模块不导出它，
# 用 ctypes 直接绑定（只读查询，不申请权限）。
try:
    import ctypes

    _AXLib = ctypes.cdll.LoadLibrary(
        "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
    )
    _AXLib.AXIsProcessTrusted.restype = ctypes.c_bool
    AXIsProcessTrusted = _AXLib.AXIsProcessTrusted  # type: ignore
except Exception:  # pragma: no cover
    AXIsProcessTrusted = None  # type: ignore


# macOS 虚拟键码（kVK_*）
KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26,
    "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35,
    "return": 36, "enter": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
    ",": 43, "/": 44, "n": 45, "m": 46, ".": 47,
    "tab": 48, "space": 49, "`": 50,
    "delete": 51, "backspace": 51, "escape": 53, "esc": 53,
    "capslock": 57, "fn": 63,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98,
    "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111, "f13": 105,
    "f14": 107, "f15": 113, "f16": 106, "f17": 64, "f18": 79, "f19": 80, "f20": 90,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "forwarddelete": 117,
    "left": 123, "right": 124, "down": 125, "up": 126,
}

MODIFIER_NAMES = {
    "cmd": "command", "command": "command", "⌘": "command", "super": "command",
    "lcmd": "command", "rcmd": "command",
    "ctrl": "control", "control": "control", "⌃": "control",
    "lctrl": "control", "rctrl": "control",
    "alt": "option", "option": "option", "opt": "option", "⌥": "option",
    "lalt": "option", "ralt": "option", "roption": "option",
    "shift": "shift", "⇧": "shift",
    "lshift": "shift", "rshift": "shift",
    "fn": "fn",
}

MODIFIER_KEYCODES = {
    "fn": 63,
    "cmd": 55, "command": 55, "⌘": 55, "super": 55, "lcmd": 55, "rcmd": 54,
    "shift": 56, "⇧": 56, "lshift": 56, "rshift": 60,
    "alt": 58, "option": 58, "opt": 58, "⌥": 58, "lalt": 58, "ralt": 61, "roption": 61,
    "ctrl": 59, "control": 59, "⌃": 59, "lctrl": 59, "rctrl": 62,
}

# NX_KEYTYPE_* （系统定义事件里的功能键）
MEDIA_NX_KEYS = {
    "volume_up": 0,
    "volume_down": 1,
    "brightness_up": 2,
    "brightness_down": 3,
    "mute": 7,
    "play_pause": 16,
    "next_track": 17,
    "previous_track": 18,
    "fast_forward": 19,
    "rewind": 20,
}
# 与配置里的媒体动作名对齐
MEDIA_ALIASES = {
    "volume_mute": "mute",
    "volume_up": "volume_up",
    "volume_down": "volume_down",
    "play_pause": "play_pause",
    "next_track": "next_track",
    "previous_track": "previous_track",
    "fast_forward": "fast_forward",
    "rewind": "rewind",
    "brightness_up": "brightness_up",
    "brightness_down": "brightness_down",
}


class ActionError(Exception):
    """动作无法执行（键名未知、权限缺失、外部程序失败）。"""


def accessibility_trusted() -> bool:
    if not HAS_QUARTZ or AXIsProcessTrusted is None:
        return False
    try:
        return bool(AXIsProcessTrusted())
    except Exception:
        return False


def _flags(modifiers: Sequence[str]) -> int:
    flags = 0
    for name in modifiers:
        canonical = MODIFIER_NAMES.get(str(name).lower())
        if canonical == "command":
            flags |= Quartz.kCGEventFlagMaskCommand
        elif canonical == "control":
            flags |= Quartz.kCGEventFlagMaskControl
        elif canonical == "option":
            flags |= Quartz.kCGEventFlagMaskAlternate
        elif canonical == "shift":
            flags |= Quartz.kCGEventFlagMaskShift
        elif canonical == "fn":
            flags |= Quartz.kCGEventFlagMaskSecondaryFn
    return flags


def keycode_for(name: str) -> int:
    key = name.strip().lower()
    if key in KEYCODES:
        return KEYCODES[key]
    if len(key) == 1:
        # 单字符按键走 unicode 输入，不需要键码
        raise ActionError(f"单字符 {name!r} 请使用 text 动作")
    raise ActionError(f"未知键名: {name}")


@dataclass
class Executor:
    dry_run: bool = False
    verbose: bool = False
    _lock: threading.Lock = threading.Lock()

    # ------------------------------------------------------------ 键盘

    def post_key_combo(self, keys: Iterable[str], hold: float = 0.0) -> None:
        parts = [str(item) for item in keys if str(item).strip()]
        if not parts:
            raise ActionError("组合键为空")
        modifiers, main_keys = [], []
        for part in parts:
            if MODIFIER_NAMES.get(part.lower()):
                modifiers.append(part)
            else:
                main_keys.append(part)

        flag = _flags(modifiers) if HAS_QUARTZ else 0
        if not main_keys:
            # 独立修饰键（如单独按 Fn / Option / Command）需用 FlagsChanged 事件
            for mod in modifiers:
                code = MODIFIER_KEYCODES[mod.lower()]
                self._modifier_event(code, True, flag)
            time.sleep(hold if hold else 0.04)
            for mod in reversed(modifiers):
                code = MODIFIER_KEYCODES[mod.lower()]
                self._modifier_event(code, False, 0)
            return

        for name in main_keys:
            code = keycode_for(name)
            self._key_event(code, True, flag)
            if hold:
                time.sleep(hold)
            self._key_event(code, False, flag)

    def key_hold(self, keys: Iterable[str], down: bool) -> None:
        """按住或松开组合键（用于 voice.hotkey_mode == 'hold' 与第三方语音输入法同步）。"""

        parts = [str(item) for item in keys if str(item).strip()]
        if not parts:
            raise ActionError("组合键为空")
        modifiers, main_keys = [], []
        for part in parts:
            if MODIFIER_NAMES.get(part.lower()):
                modifiers.append(part)
            else:
                main_keys.append(part)

        flag = _flags(modifiers) if HAS_QUARTZ else 0
        if not main_keys:
            for mod in modifiers:
                code = MODIFIER_KEYCODES[mod.lower()]
                self._modifier_event(code, down, flag)
            return

        for name in main_keys:
            code = keycode_for(name)
            self._key_event(code, down, flag)

    def _modifier_event(self, keycode: int, down: bool, flags: int) -> None:
        if self.dry_run or not HAS_QUARTZ:
            if self.verbose:
                print(f"[dry-run] mod {keycode} {'down' if down else 'up'} flags={flags}")
            return
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, down)
        if event is None:
            raise ActionError("创建修饰键事件失败（缺少辅助功能权限？）")
        Quartz.CGEventSetType(event, Quartz.kCGEventFlagsChanged)
        Quartz.CGEventSetFlags(event, flags if down else 0)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def _key_event(self, keycode: int, down: bool, flags: int) -> None:
        if self.dry_run or not HAS_QUARTZ:
            if self.verbose:
                print(f"[dry-run] key {keycode} {'down' if down else 'up'} flags={flags}")
            return
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, down)
        if event is None:
            raise ActionError("创建键盘事件失败（缺少辅助功能权限？）")
        if flags:
            Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def paste_text(self, text: str, restore_delay: float = 0.25) -> None:
        """通过剪贴板 + ⌘V 上屏（对中文/Electron/终端比逐字 Unicode 注入更稳），随后自动还原原剪贴板。"""

        if not text:
            return
        if self.dry_run or not HAS_QUARTZ:
            if self.verbose:
                print(f"[dry-run] paste {text!r}")
            return

        saved: Optional[bytes] = None
        try:
            proc = subprocess.run(
                ["pbpaste"],
                capture_output=True,
                check=False,
                timeout=2,
            )
            if proc.returncode == 0:
                saved = proc.stdout
        except Exception:
            saved = None

        payload = text.encode("utf-8")
        try:
            subprocess.run(
                ["pbcopy"],
                input=payload,
                check=True,
                timeout=2,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            raise ActionError(f"写入剪贴板失败: {exc}") from exc

        self.post_key_combo(["cmd", "v"])

        if saved is not None and restore_delay > 0:
            def _restore() -> None:
                try:
                    cur = subprocess.run(
                        ["pbpaste"],
                        capture_output=True,
                        check=False,
                        timeout=2,
                    )
                    if cur.returncode == 0 and cur.stdout == payload:
                        subprocess.run(
                            ["pbcopy"],
                            input=saved,
                            check=False,
                            timeout=2,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                except Exception:
                    pass

            timer = threading.Timer(restore_delay, _restore)
            timer.daemon = True
            timer.start()

    def type_text(self, text: str, interval: float = 0.0) -> None:
        if not text:
            return
        if self.dry_run or not HAS_QUARTZ:
            if self.verbose:
                print(f"[dry-run] type {text!r}")
            return
        # 分段发送，避免一次性超长字符串被截断
        chunk_size = 16
        for start in range(0, len(text), chunk_size):
            chunk = text[start:start + chunk_size]
            for down in (True, False):
                event = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
                if event is None:
                    raise ActionError("创建文本事件失败（缺少辅助功能权限？）")
                Quartz.CGEventKeyboardSetUnicodeString(event, len(chunk), chunk)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
            if interval:
                time.sleep(interval)

    def media(self, name: str) -> None:
        canonical = MEDIA_ALIASES.get(name, name)
        nx_key = MEDIA_NX_KEYS.get(canonical)
        if nx_key is None:
            raise ActionError(f"未知媒体键: {name}")
        self._system_defined(nx_key)

    def _system_defined(self, nx_key: int) -> None:
        if self.dry_run or not HAS_QUARTZ or NSEvent is None:
            if self.verbose:
                print(f"[dry-run] media nx_key={nx_key}")
            return
        for down in (True, False):
            event = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                NSSystemDefined,
                (0, 0),
                0xA00 if down else 0xB00,
                0,
                0,
                0,
                8,                      # subtype: 辅助功能按键
                (nx_key << 16) | ((0x0A if down else 0x0B) << 8),
                -1,
            )
            if event is None:
                raise ActionError("创建媒体键事件失败")
            cg_event = event.CGEvent()
            if cg_event is None:
                raise ActionError("媒体键事件转换失败")
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, cg_event)

    # ------------------------------------------------------------ 鼠标

    def mouse_click(self, button: str = "left", count: int = 1) -> None:
        if self.dry_run or not HAS_QUARTZ:
            if self.verbose:
                print(f"[dry-run] mouse {button} x{count}")
            return
        location = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        names = {
            "left": (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft),
            "right": (Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight),
            "middle": (Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp, Quartz.kCGMouseButtonCenter),
        }
        down_type, up_type, cg_button = names.get(button, names["left"])
        for index in range(max(1, count)):
            for event_type in (down_type, up_type):
                event = Quartz.CGEventCreateMouseEvent(None, event_type, location, cg_button)
                if event is None:
                    raise ActionError("创建鼠标事件失败（缺少辅助功能权限？）")
                Quartz.CGEventSetIntegerValueField(
                    event, Quartz.kCGMouseEventClickState, index + 1
                )
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
            if count > 1:
                time.sleep(0.05)

    # ------------------------------------------------------------ 动作派发

    def execute(self, action) -> None:
        """执行一个 mapping.Action；未知种类直接报错，便于暴露配置笔误。"""

        kind = getattr(action, "kind", "none")
        if kind in ("none", "", None) or kind in ("voice_hold", "voice_toggle"):
            return

        if kind.startswith("arrow_"):
            self.post_key_combo([kind.split("_", 1)[1]])
            return
        if kind in ("return", "escape", "delete", "tab", "space"):
            self.post_key_combo([kind])
            return
        if kind == "key_combo":
            self.post_key_combo(getattr(action, "keys", []))
            return
        if kind == "media":
            self.media(getattr(action, "value", ""))
            return
        if kind == "mouse":
            button = getattr(action, "value", "") or "left"
            text = str(getattr(action, "text", "") or "1")
            try:
                count = max(1, int(text))
            except ValueError:
                count = 1
            self.mouse_click(button, count)
            return
        if kind == "text":
            self.type_text(getattr(action, "text", "") or getattr(action, "value", ""))
            return
        if kind == "open_app":
            self.open_app(getattr(action, "target", "") or getattr(action, "value", ""))
            return
        if kind == "open_url":
            self.open_url(getattr(action, "target", "") or getattr(action, "value", ""))
            return
        if kind == "shell":
            self.shell(getattr(action, "value", "") or getattr(action, "text", ""))
            return
        raise ActionError(f"未实现的动作种类: {kind}")

    # ------------------------------------------------------ 外部程序/命令

    def open_app(self, target: str) -> None:
        if not target:
            raise ActionError("open_app 缺少 target")
        self._spawn(["open", "-a", target])

    def open_url(self, target: str) -> None:
        if not target:
            raise ActionError("open_url 缺少 target")
        self._spawn(["open", target])

    def shell(self, command: str) -> None:
        if not command:
            raise ActionError("shell 缺少命令")
        self._spawn(["/bin/zsh", "-lc", command])

    def _spawn(self, argv: List[str]) -> None:
        if self.dry_run:
            if self.verbose:
                print(f"[dry-run] spawn {argv}")
            return
        try:
            subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise ActionError(f"启动失败 {argv[0]}: {exc}") from exc
