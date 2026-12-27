"""Named button snapshots, independent of the current per-device settings.

Only this module owns mapping_presets.json (reads schemas 1–3) under config_root.
It is user data, never a build asset. Removing a saved snapshot never writes
config.json or key_bindings.json. Portable exports contain no device identity.
"""
from __future__ import annotations

import copy
import json
from collections import Counter
from pathlib import Path
from uuid import UUID, uuid4

from . import config, device_catalog, key_mapping, remote_layout, remote_selection, settings_ui, win32_keys

FILENAME = "mapping_presets.json"
FORMAT = "RemoteMic.key-mapping"
MAX_BYTES = 2 * 1024 * 1024
MAX_PRESETS = 100
MAPPING_FIELDS = ("bindings", "secondary_bindings", "display_notes")
PROFILES = (device_catalog.RC003_ID, device_catalog.CHROMECAST_ID)
AUTO_ID = "automatic"
AUTO_NAME = "26-1012 自动保存"


class PresetNameError(ValueError):
    """The user can retry this operation with a different name."""


def validate_name(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 64:
        raise PresetNameError("名称须为 1～64 个字符。")
    if any(ord(char) < 32 for char in value):
        raise PresetNameError("名称不能包含换行或控制字符。")
    return value.strip()


def validate_mapping(value: object, profile: str) -> dict:
    if profile not in PROFILES:
        raise ValueError("此配置的遥控器型号不受支持。")
    if not isinstance(value, dict) or set(value) != set(MAPPING_FIELDS):
        raise ValueError("按键配置内容不完整或含有不支持的字段。")
    allowed = set(remote_layout.button_order(profile))
    result = copy.deepcopy(value)
    for field in MAPPING_FIELDS:
        if not isinstance(result[field], dict) or set(result[field]) - allowed:
            raise ValueError("配置包含不属于此型号的按键。")
    if set(result["bindings"]) != allowed:
        raise ValueError("配置必须包含此型号的全部按键。")
    for button, raw in result["bindings"].items():
        _validate_action(raw, button, "single_click", profile)
    for button, actions in result["secondary_bindings"].items():
        if not isinstance(actions, dict) or set(actions) - {"double_click", "long_press"}:
            raise ValueError("双击或长按配置无效。")
        for trigger, raw in actions.items():
            # Xiaomi's voice primary takes precedence over these dormant
            # actions. Preserve them when copying or restoring a snapshot.
            _validate_action(raw, button, trigger, profile)
    for notes in result["display_notes"].values():
        if not isinstance(notes, dict) or set(notes) - {trigger.value for trigger in key_mapping.ButtonTrigger}:
            raise ValueError("按键备注格式无效。")
        if any(not isinstance(note, str) or len(note) > 256 for note in notes.values()):
            raise ValueError("每条备注最多 256 个字符。")
    return result


def _validate_action(raw: object, button: str, trigger: str, profile: str) -> key_mapping.ButtonAction:
    name = remote_layout.display_names(profile)[button]
    gesture = settings_ui._BUTTON_TRIGGER_LABELS[trigger]
    field = f"「{name}」{gesture}"
    if not isinstance(raw, dict) or set(raw) - {"kind", "keys", "uri", "text", "program_path"}:
        raise ValueError(f"{field}的按键动作格式无效。")
    try:
        action = key_mapping.ButtonAction.from_dict(raw)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{field}的动作无法识别。") from exc
    if action.kind in {key_mapping.ActionKind.VOICE, key_mapping.ActionKind.VOICE_TOGGLE}:
        raise ValueError(f"{field}含已停用的语音动作，请重新选择后保存。")
    try:
        if action.kind == key_mapping.ActionKind.KEY_COMBO:
            win32_keys.resolve_vk_codes(action.keys)
        settings_ui._validated_button_action(button, trigger, settings_ui._action_to_display(action),
                                            text_content=action.text, program_path=action.program_path)
    except settings_ui.SettingsValidationError as exc:
        raise ValueError(f"{field}，{exc.message}") from exc
    except win32_keys.UnknownKeyTokenError as exc:
        raise ValueError(f"{field}含无法识别的快捷键。") from exc
    if profile == device_catalog.CHROMECAST_ID and button == "mic":
        if trigger == "single_click" and action.kind != key_mapping.ActionKind.VOICE_HOLD:
            raise ValueError("谷歌话筒键须保留语音动作。")
        if trigger != "single_click" and action.kind != key_mapping.ActionKind.DISABLED:
            raise ValueError("谷歌话筒键不支持双击或长按映射。")
    return action


def snapshot(bindings: dict, profile: str) -> dict:
    allowed = remote_layout.button_order(profile)
    value = {field: {button: copy.deepcopy(data) for button, data in bindings.get(field, {}).items()
                     if button in allowed} for field in MAPPING_FIELDS}
    # Absent primary actions have always meant disabled at runtime.
    value["bindings"] = {button: value["bindings"].get(button, {"kind": "disabled", "keys": []})
                         for button in allowed}
    return validate_mapping(value, profile)


def apply_to(bindings: dict, preset: dict, profile: str) -> dict:
    if preset["profile"] != profile:
        raise ValueError("只能应用同一遥控器型号的配置。")
    result = copy.deepcopy(bindings)
    result.update(validate_mapping(preset["mapping"], profile))
    return result


def _comparable_mapping(mapping: dict, profile: str) -> dict:
    """Match the loader's normalization without rewriting the saved snapshot."""
    result = copy.deepcopy(mapping)
    config._normalize_semantic_actions(result)
    config._normalize_display_notes(result, profile)
    result["bindings"] = {button: key_mapping.ButtonAction.from_dict(raw).to_dict()
                          for button, raw in result["bindings"].items()}
    secondary = {}
    for button, actions in result["secondary_bindings"].items():
        enabled = {}
        for trigger, raw in actions.items():
            action = key_mapping.ButtonAction.from_dict(raw)
            if action.kind != key_mapping.ActionKind.DISABLED:
                enabled[trigger] = action.to_dict()
        if enabled:
            secondary[button] = enabled
    result["secondary_bindings"] = secondary
    return result


def _read(path: Path) -> dict:
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("配置文件过大（最多 2 MB）。")
    try:
        value = json.loads(data.decode("utf-8-sig"))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("不是有效的按键配置文件。") from exc
    if not isinstance(value, dict):
        raise ValueError("按键配置文件格式无效。")
    return value


def _validate_document(value: dict) -> dict:
    if (set(value) != {"format", "schema_version", "name", "profile", "mapping"}
            or value.get("format") != FORMAT or type(value.get("schema_version")) is not int
            or value["schema_version"] != 1):
        raise ValueError("请选择本软件导出的按键配置文件（版本 1）。")
    return {**value, "name": validate_name(value["name"]),
            "mapping": validate_mapping(value["mapping"], value["profile"])}


class PresetStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / FILENAME

    def _load_document(self) -> dict:
        try:
            value = _read(self.path)
        except FileNotFoundError:
            return {"schema_version": 2, "presets": [], "applied_ids": {}}
        version = value.get("schema_version")
        expected = {"schema_version", "presets"}
        if version in (2, 3):
            expected.add("applied_ids")
        if version == 3:
            expected.add("applied_by_remote")
        if (set(value) - expected or type(version) is not int
                or version not in (1, 2, 3) or not isinstance(value.get("presets"), list)
                or len(value["presets"]) > MAX_PRESETS):
            raise ValueError("保存的配置列表损坏或版本不受支持；原文件已保留。")
        value["schema_version"] = max(version, 2)
        for field in ("applied_ids", "applied_by_remote"):
            if field in expected or field == "applied_ids":
                if not isinstance(value.get(field), dict):
                    value[field] = {}
        return value

    @staticmethod
    def _entries(document: dict) -> dict[str, dict]:
        """Index identifiable entries without changing any saved payload."""
        candidates = []
        ids: Counter[str] = Counter()
        for entry in document["presets"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                continue
            try:
                identity = str(UUID(entry["id"]))
            except ValueError:
                continue
            ids[identity] += 1
            try:
                validate_name(entry.get("name"))
            except PresetNameError:
                continue
            if entry.get("profile") in PROFILES:
                candidates.append((identity, entry))
        # A duplicated identity cannot safely be selected, renamed or deleted.
        return {identity: entry for identity, entry in candidates if ids[identity] == 1}

    @staticmethod
    def _read_entry(identity: str, raw: dict) -> dict:
        entry = {"id": identity, "name": validate_name(raw["name"]), "profile": raw["profile"]}
        try:
            if set(raw) != {"id", "name", "profile", "mapping"}:
                raise ValueError("保存的配置格式无效。")
            entry["mapping"] = validate_mapping(raw["mapping"], raw["profile"])
        except (TypeError, ValueError) as exc:
            entry["mapping"] = None
            entry["problem"] = f"这套备份无法使用，原内容已保留。{exc}"
        return entry

    def load(self) -> list[dict]:
        return [self._read_entry(identity, raw) for identity, raw
                in self._entries(self._load_document()).items()]

    def view(self, bindings: dict, profile: str, *, remote_key: str = "",
             applied_override: str | None = None) -> list[dict]:
        """Read list metadata even when the active mapping needs correction.

        The automatic row never owns a second saved mapping. An unavailable
        snapshot is display-only; copying/exporting must validate it separately.
        """
        if profile not in PROFILES:
            raise ValueError("此配置的遥控器型号不受支持。")
        document = self._load_document()
        issue = ""
        try:
            current = snapshot(bindings, profile)
        except (KeyError, TypeError, ValueError) as exc:
            current = None
            issue = f"当前按键无法复制或导出。{exc}请检查该动作，或应用有效备份、恢复内置默认。"
        entries = [self._read_entry(identity, raw) for identity, raw in self._entries(document).items()
                   if raw["profile"] == profile]
        if remote_key:
            active = document.get("applied_by_remote", {}).get(remote_key, AUTO_ID)
        else:
            active = document["applied_ids"].get(profile, AUTO_ID)
        active = applied_override or active
        if current is None or not any(
            entry["id"] == active and entry["mapping"] is not None
            and _comparable_mapping(entry["mapping"], profile) == _comparable_mapping(current, profile)
            for entry in entries
        ):
            active = AUTO_ID
        rows = [{"id": AUTO_ID, "name": AUTO_NAME, "profile": profile, "mapping": current}, *entries]
        if issue:
            rows[0]["problem"] = issue
        return [{**entry, "automatic": entry["id"] == AUTO_ID, "applied": entry["id"] == active}
                for entry in rows]

    def mark_applied(self, profile: str, identity: str, *, remote_key: str = "") -> None:
        if profile not in PROFILES:
            raise ValueError("此配置的遥控器型号不受支持。")
        document = self._load_document()
        if identity != AUTO_ID and self._find(document, identity)["profile"] != profile:
            raise ValueError("所选配置与当前遥控器型号不符。")
        if remote_key:
            if not remote_selection.valid_key(remote_key):
                raise ValueError("选中的遥控器无效。")
            by_remote = document.setdefault("applied_by_remote", {})
            document["schema_version"] = 3
            if identity == AUTO_ID:
                by_remote.pop(remote_key, None)
            else:
                by_remote[remote_key] = identity
        else:
            document["applied_ids"][profile] = identity
        self._save(document)

    def _save(self, document: dict) -> None:
        if len(document["presets"]) > MAX_PRESETS:
            raise ValueError("最多保存 100 套配置，请先导出或删除不用的配置。")
        if len((json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")) > MAX_BYTES:
            raise ValueError("保存的配置总量超过 2 MB，请先导出或删除不用的配置。")
        config._save_json_atomic(self.path, document)

    def _find(self, document: dict, identity: str) -> dict:
        entry = self._entries(document).get(identity)
        if entry is None:
            raise ValueError("所选配置已不存在或无法识别，请重新选择。")
        return entry

    def get(self, identity: str) -> dict:
        return self._read_entry(identity, self._find(self._load_document(), identity))

    def create(self, name: str, profile: str, mapping: dict, *, unique: bool = False) -> str:
        document = self._load_document()
        entries = document["presets"]
        name = validate_name(name)
        names = {validate_name(entry["name"]).casefold()
                 for entry in self._entries(document).values() if entry["profile"] == profile}
        names.add(AUTO_NAME.casefold())
        if unique:
            base, index = name, 2
            while name.casefold() in names:
                suffix = f" ({index})"
                name = base[:64 - len(suffix)] + suffix
                index += 1
        elif name.casefold() in names:
            raise PresetNameError("已有同名配置，请换一个名称。")
        identity = str(uuid4())
        entries.append({"id": identity, "name": name, "profile": profile,
                        "mapping": validate_mapping(mapping, profile)})
        self._save(document)
        return identity

    def rename(self, identity: str, name: str) -> None:
        document = self._load_document()
        entries = self._entries(document)
        entry = self._find(document, identity)
        name = validate_name(name)
        if name.casefold() == AUTO_NAME.casefold() or any(
               key != identity and other["profile"] == entry["profile"]
               and validate_name(other["name"]).casefold() == name.casefold() for key, other in entries.items()):
            raise PresetNameError("已有同名配置，请换一个名称。")
        entry["name"] = name
        self._save(document)

    def delete(self, identity: str) -> None:
        document = self._load_document()
        entries = document["presets"]
        target = self._find(document, identity)
        document["presets"] = [entry for entry in entries if entry is not target]
        document["applied_ids"] = {profile: AUTO_ID if active == identity else active
                                   for profile, active in document["applied_ids"].items()}
        if "applied_by_remote" in document:
            document["applied_by_remote"] = {
                key: active for key, active in document["applied_by_remote"].items() if active != identity
            }
        self._save(document)

    def import_file(self, path: Path, profile: str) -> str:
        document = _validate_document(_read(Path(path)))
        if document["profile"] != profile:
            raise ValueError("配置的遥控器型号与当前型号不同，请先切换设备。")
        return self.create(document["name"], profile, document["mapping"], unique=True)

    def export_file(self, identity: str, path: Path) -> None:
        self.export_entry(self.get(identity), path)

    def export_entry(self, entry: dict, path: Path) -> None:
        if problem := entry.get("problem"):
            raise ValueError(problem)
        destination = Path(path).resolve()
        if destination.is_relative_to(self.root.resolve()):
            raise ValueError("请导出到桌面等位置，不能覆盖软件的数据目录。")
        document = _validate_document({"format": FORMAT, "schema_version": 1,
                    **{key: entry[key] for key in ("name", "profile", "mapping")}})
        config._save_json_atomic(destination, document)
