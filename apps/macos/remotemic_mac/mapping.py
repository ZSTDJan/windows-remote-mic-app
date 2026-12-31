"""配置模型：按键映射、语音参数、默认值。

配置文件默认位于 ``~/.config/remotemic-mac/config.json``（可用
``REMOTEMIC_CONFIG`` 覆盖）。读取时与默认值合并，未知动作按“禁用”处理，
不会因为手改配置写错一个字段就让整个程序起不来。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional

from . import devices, events

CONFIG_VERSION = 1
DEFAULT_CONFIG_PATH = Path(
    os.environ.get(
        "REMOTEMIC_CONFIG",
        str(Path.home() / ".config" / "remotemic-mac" / "config.json"),
    )
)

ACTIONS = frozenset(
    {
        "none",
        "arrow_up", "arrow_down", "arrow_left", "arrow_right",
        "return", "escape", "delete", "tab", "space",
        "key_combo", "media", "mouse",
        "text", "open_app", "open_url", "shell",
        "voice_hold", "voice_toggle",
    }
)

MEDIA_KEYS = frozenset(
    {
        "volume_up", "volume_down", "volume_mute",
        "play_pause", "next_track", "previous_track",
        "fast_forward", "rewind", "brightness_up", "brightness_down",
    }
)

MOUSE_BUTTONS = frozenset({"left", "right", "middle"})

TRIGGERS = ("single", "double", "long")


@dataclass
class Action:
    kind: str = "none"
    keys: List[str] = field(default_factory=list)
    value: str = ""
    text: str = ""
    target: str = ""

    def is_none(self) -> bool:
        return self.kind == "none"

    def to_json(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"kind": self.kind}
        if self.keys:
            data["keys"] = list(self.keys)
        if self.value:
            data["value"] = self.value
        if self.text:
            data["text"] = self.text
        if self.target:
            data["target"] = self.target
        return data

    @classmethod
    def from_json(cls, raw: Any) -> "Action":
        if raw is None:
            return cls(kind="none")
        if isinstance(raw, str):
            # 允许简写： "arrow_up" / "return" / "none"
            return cls(kind=raw if raw in ACTIONS else "none")
        if not isinstance(raw, dict):
            return cls(kind="none")

        kind = str(raw.get("kind", "none"))
        if kind not in ACTIONS:
            kind = "none"
        keys = raw.get("keys") or []
        if isinstance(keys, str):
            keys = [part for part in keys.replace("+", " ").split() if part]
        if not isinstance(keys, list):
            keys = []
        return cls(
            kind=kind,
            keys=[str(key) for key in keys],
            value=str(raw.get("value", "")),
            text=str(raw.get("text", "")),
            target=str(raw.get("target", "")),
        )


@dataclass
class ButtonBinding:
    single: Action = field(default_factory=lambda: Action("none"))
    double: Optional[Action] = None
    long: Optional[Action] = None

    def action_for(self, trigger: str) -> Optional[Action]:
        if trigger == events.Trigger.SINGLE.value:
            return self.single
        if trigger == events.Trigger.DOUBLE.value:
            return self.double
        if trigger == events.Trigger.LONG.value:
            return self.long
        if trigger == events.Trigger.REPEAT.value:
            return self.single
        return None

    def to_json(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"single": self.single.to_json()}
        if self.double is not None:
            data["double"] = self.double.to_json()
        if self.long is not None:
            data["long"] = self.long.to_json()
        return data

    @classmethod
    def from_json(cls, raw: Any) -> "ButtonBinding":
        if isinstance(raw, str):
            return cls(single=Action.from_json(raw))
        if not isinstance(raw, dict):
            return cls()
        return cls(
            single=Action.from_json(raw.get("single")),
            double=Action.from_json(raw["double"]) if raw.get("double") is not None else None,
            long=Action.from_json(raw["long"]) if raw.get("long") is not None else None,
        )


@dataclass
class VoiceConfig:
    mode: str = "hold"            # hold | toggle
    sink: str = "blackhole"       # blackhole | wav | none
    blackhole_name: str = "BlackHole"
    gain_db: float = 10.0
    max_seconds: float = 0.0      # 0 = 跟随设备
    transcribe: bool = False
    transcribe_command: str = (
        "whisper-cli -m {model} -f {wav} -otxt -of {stub} -l zh -nt"
    )
    transcribe_model: str = "~/models/ggml-base.bin"
    type_text: bool = True
    type_method: str = "clipboard"  # clipboard | unicode
    hotkey: List[str] = field(default_factory=list)
    hotkey_mode: str = "toggle"     # toggle | hold | start_only
    keep_wav_count: int = 30        # 0 = 不自动清理

    def to_json(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "sink": self.sink,
            "blackhole_name": self.blackhole_name,
            "gain_db": self.gain_db,
            "max_seconds": self.max_seconds,
            "transcribe": self.transcribe,
            "transcribe_command": self.transcribe_command,
            "transcribe_model": self.transcribe_model,
            "type_text": self.type_text,
            "type_method": self.type_method,
            "hotkey": list(self.hotkey),
            "hotkey_mode": self.hotkey_mode,
            "keep_wav_count": self.keep_wav_count,
        }

    @classmethod
    def from_json(cls, raw: Any) -> "VoiceConfig":
        cfg = cls()
        if not isinstance(raw, dict):
            return cfg
        cfg.mode = raw.get("mode", cfg.mode) if raw.get("mode") in ("hold", "toggle") else cfg.mode
        cfg.sink = raw.get("sink", cfg.sink) if raw.get("sink") in ("blackhole", "wav", "none") else cfg.sink
        cfg.blackhole_name = str(raw.get("blackhole_name", cfg.blackhole_name))
        try:
            cfg.gain_db = float(raw.get("gain_db", cfg.gain_db))
        except (TypeError, ValueError):
            pass
        try:
            cfg.max_seconds = float(raw.get("max_seconds", cfg.max_seconds))
        except (TypeError, ValueError):
            pass
        cfg.transcribe = bool(raw.get("transcribe", cfg.transcribe))
        cfg.transcribe_command = str(raw.get("transcribe_command", cfg.transcribe_command))
        cfg.transcribe_model = str(raw.get("transcribe_model", cfg.transcribe_model))
        cfg.type_text = bool(raw.get("type_text", cfg.type_text))
        type_method = raw.get("type_method", cfg.type_method)
        if type_method in ("clipboard", "unicode"):
            cfg.type_method = type_method
        raw_hotkey = raw.get("hotkey")
        if isinstance(raw_hotkey, str):
            cfg.hotkey = [part.strip() for part in raw_hotkey.replace("+", " ").split() if part.strip()]
        elif isinstance(raw_hotkey, list):
            cfg.hotkey = [str(part).strip() for part in raw_hotkey if str(part).strip()]
        hotkey_mode = raw.get("hotkey_mode", cfg.hotkey_mode)
        if hotkey_mode in ("toggle", "hold", "start_only"):
            cfg.hotkey_mode = hotkey_mode
        try:
            keep = int(raw.get("keep_wav_count", cfg.keep_wav_count))
            cfg.keep_wav_count = max(0, keep)
        except (TypeError, ValueError):
            pass
        return cfg


def _default_rc003() -> Dict[str, ButtonBinding]:
    def press(kind: str, **extra: Any) -> ButtonBinding:
        return ButtonBinding(single=Action(kind, **extra))

    return {
        "up": press("arrow_up"),
        "down": press("arrow_down"),
        "left": press("arrow_left"),
        "right": press("arrow_right"),
        "ok": press("return"),
        "back": press("escape"),
        "home": press("key_combo", keys=["cmd", "tab"]),
        "menu": press("media", value="play_pause"),
        "tv": press("none"),
        "power": press("none"),
        "volume_up": press("media", value="volume_up"),
        "volume_down": press("media", value="volume_down"),
        "volume_mute": press("media", value="volume_mute"),
        "mic": press("voice_hold"),
    }


def _default_chromecast() -> Dict[str, ButtonBinding]:
    base = _default_rc003()
    # Chromecast 的语音键不产生 HID 报告：按住时遥控器自己通过 ATVV 推流，
    # 由 BLE 语音链路的 on_device_voice 驱动录音，因此这里不需要 mic 绑定。
    base.pop("mic", None)
    base.update(
        {
            # 看剧默认：中间 OK 键单击空格（播放/暂停，兼容网页与本地播放器），
            # 长按触发系统媒体播放/暂停（后台播放器也生效）。
            "ok": ButtonBinding(
                single=Action("space"),
                long=Action("media", value="play_pause"),
            ),
            "youtube": press_none(),
            "netflix": press_none(),
            "input_source": press_none(),
        }
    )
    return base


def press_none() -> ButtonBinding:
    return ButtonBinding(single=Action("none"))


def default_bindings(device_id: str) -> Dict[str, ButtonBinding]:
    if device_id == devices.CHROMECAST_REMOTE:
        return _default_chromecast()
    return _default_rc003()


@dataclass
class MappingConfig:
    # 默认适配谷歌 Chromecast 遥控器（Google TV / Chromecast with Google TV）
    device: str = devices.CHROMECAST_REMOTE
    bindings: Dict[str, ButtonBinding] = field(default_factory=dict)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    double_click_seconds: float = 0.300
    long_press_seconds: float = 0.550
    repeat: bool = True
    suppress_system_keys: bool = True
    bt_log_recovery: bool = False
    path: Path = DEFAULT_CONFIG_PATH

    # ------------------------------------------------------------ 载入/保存

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "MappingConfig":
        target = Path(path) if path else DEFAULT_CONFIG_PATH
        config = cls(path=target)
        if not target.exists():
            config.bindings = default_bindings(config.device)
            return config

        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            config.bindings = default_bindings(config.device)
            return config

        if not isinstance(raw, dict):
            config.bindings = default_bindings(config.device)
            return config

        device = raw.get("device")
        if device in devices.PROFILES:
            config.device = device

        config.voice = VoiceConfig.from_json(raw.get("voice"))

        options = raw.get("options") if isinstance(raw.get("options"), dict) else {}
        config.double_click_seconds = _as_float(options.get("double_click_seconds"), config.double_click_seconds)
        config.long_press_seconds = _as_float(options.get("long_press_seconds"), config.long_press_seconds)
        config.repeat = bool(options.get("repeat", config.repeat))
        config.bt_log_recovery = bool(options.get("bt_log_recovery", config.bt_log_recovery))
        suppress = raw.get("suppress") if isinstance(raw.get("suppress"), dict) else {}
        config.suppress_system_keys = bool(suppress.get("system_keys", config.suppress_system_keys))

        bindings = default_bindings(config.device)
        raw_buttons = raw.get("buttons")
        if isinstance(raw_buttons, dict):
            for button, value in raw_buttons.items():
                if button in devices.RC003_BUTTONS or button in devices.CHROMECAST_BUTTONS:
                    bindings[button] = ButtonBinding.from_json(value)
        config.bindings = bindings
        return config

    @classmethod
    def create_default(cls, device_id: str = devices.CHROMECAST_REMOTE, path: Optional[Path] = None) -> "MappingConfig":
        return cls(
            device=device_id,
            bindings=default_bindings(device_id),
            path=Path(path) if path else DEFAULT_CONFIG_PATH,
        )

    def to_json(self) -> Dict[str, Any]:
        return {
            "version": CONFIG_VERSION,
            "device": self.device,
            "options": {
                "double_click_seconds": self.double_click_seconds,
                "long_press_seconds": self.long_press_seconds,
                "repeat": self.repeat,
                "bt_log_recovery": self.bt_log_recovery,
            },
            "suppress": {"system_keys": self.suppress_system_keys},
            "voice": self.voice.to_json(),
            "buttons": {button: binding.to_json() for button, binding in self.bindings.items()},
        }

    def save(self, path: Optional[Path] = None) -> Path:
        target = Path(path) if path else self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_json()
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return target

    # ---------------------------------------------------------------- 派生

    def plans(self) -> Dict[str, events.ButtonPlan]:
        plans: Dict[str, events.ButtonPlan] = {}
        for button, binding in self.bindings.items():
            if button == "mic":
                continue
            single = binding.single
            has_double = binding.double is not None and not binding.double.is_none()
            has_long = binding.long is not None and not binding.long.is_none()
            plan = events.ButtonPlan(
                has_single=not single.is_none(),
                has_double=has_double,
                has_long=has_long,
                repeat=self.repeat and _is_repeatable(single) and not has_double and not has_long,
            )
            if plan.has_single or plan.has_double or plan.has_long:
                plans[button] = plan
        return plans

    def gesture_options(self) -> events.GestureOptions:
        return events.GestureOptions(
            double_click_seconds=self.double_click_seconds,
            long_press_seconds=self.long_press_seconds,
        )

    def action_for(self, button: str, trigger: str) -> Optional[Action]:
        binding = self.bindings.get(button)
        if binding is None:
            return None
        return binding.action_for(trigger)


def _is_repeatable(action: Action) -> bool:
    if action.kind in ("arrow_up", "arrow_down", "arrow_left", "arrow_right", "delete"):
        return True
    if action.kind == "media" and action.value in ("volume_up", "volume_down"):
        return True
    return False


def _as_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback
