"""Configuration persistence with an enforced privacy contract.

Config root: ``%LOCALAPPDATA%\\RemoteMic\\RC003`` (falls back to the
user's home directory if ``LOCALAPPDATA`` is unset, e.g. when unit testing on
non-Windows). Two JSON files live there: ``config.json`` (tuning/behavior) and
``key_bindings.json`` (per-button actions plus the voice hotkey).

Hard privacy rule: neither file may ever contain a real Bluetooth address,
HID device interface path/GUID, or device token. ``save_config`` and
``save_key_bindings`` actively refuse to write any of ``FORBIDDEN_KEYS`` -
this is enforced in code, not just by convention, and is covered by
tests/test_config.py and tests/test_privacy_contract.py.

The guard walks the ENTIRE structure recursively (nested dicts, and dicts
nested inside lists at any depth), not just the top-level keys - a field
like ``bindings.menu.metadata.address`` is refused exactly the same as a
top-level ``address`` key (see XRBM-014 review RETRY P1 #6).
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Union

APP_ID = "RemoteMic"
PRODUCT_ID = "RC003"

CONFIG_FILENAME = "config.json"
KEY_BINDINGS_FILENAME = "key_bindings.json"
_SETTINGS_FILES = (CONFIG_FILENAME, KEY_BINDINGS_FILENAME)
_SETTINGS_LOCK_FILENAME = ".settings.lock"
_SETTINGS_RECOVERY_FILENAME = ".settings-recovery.json"
_SETTINGS_RECOVERY_MAX_BYTES = 32 * 1024 * 1024
_settings_locks = threading.local()

SCHEMA_VERSION = 17

VOICE_HOTKEY_SOURCE_DEFAULT = "default"
VOICE_HOTKEY_SOURCE_AUTO = "auto"
VOICE_HOTKEY_SOURCE_MANUAL = "manual"
VALID_VOICE_HOTKEY_SOURCES = frozenset(
    {
        VOICE_HOTKEY_SOURCE_DEFAULT,
        VOICE_HOTKEY_SOURCE_AUTO,
        VOICE_HOTKEY_SOURCE_MANUAL,
    }
)

CLOSE_BEHAVIOR_HIDE_TO_TRAY = "hide_to_tray"
CLOSE_BEHAVIOR_QUIT = "quit"
VALID_CLOSE_BEHAVIORS = frozenset(
    {CLOSE_BEHAVIOR_HIDE_TO_TRAY, CLOSE_BEHAVIOR_QUIT}
)

RUNTIME_LEGACY_VOICE_MODE_KEY = "_legacy_voice_trigger_mode"
RUNTIME_REMOVED_VOICE_BINDINGS_KEY = "_removed_voice_bindings"
RUNTIME_REMOVED_WINDOWS_DICTATION_KEY = "_removed_windows_dictation"
RUNTIME_READ_ONLY_KEY = "_configuration_read_only"
_SETTINGS_REVISION = "_settings_revision"
_RUNTIME_ONLY_KEYS = frozenset(
    {
        RUNTIME_LEGACY_VOICE_MODE_KEY,
        RUNTIME_REMOVED_VOICE_BINDINGS_KEY,
        RUNTIME_REMOVED_WINDOWS_DICTATION_KEY,
        RUNTIME_READ_ONLY_KEY,
        _SETTINGS_REVISION,
    }
)

# Any config key matching one of these names is refused at save time,
# regardless of which file it would land in.
FORBIDDEN_KEYS = frozenset(
    {
        "address",
        "bluetooth_address",
        "bt_address",
        "mac_address",
        "device_match",
        "device_id",
        "ble_device_id",
        "device_path",
        "hid_device_path",
        "raw_device_path",
        "device_token",
        "interface_id",
        "device_interface_id",
    }
)


class ConfigPrivacyError(Exception):
    """Raised when code attempts to persist a forbidden identity field."""


class ConfigFormatError(ValueError):
    """Raised when a persisted JSON document is not an object."""


class ConfigTransactionError(RuntimeError):
    """Raised when a paired settings save also fails to roll back."""


class ConfigReadOnlyError(ValueError):
    """A preview of unreadable settings must never replace the saved files."""


@dataclass(frozen=True)
class SettingsLoadIssue:
    filename: str
    error_type: str
    message: str


SETTINGS_READ_ERRORS = (
    OSError, ValueError, TypeError, AttributeError, RecursionError,
    ConfigPrivacyError, ConfigTransactionError,
)


def _settings_load_issue(filename: str, error: Exception) -> SettingsLoadIssue:
    from . import remote_selection, remote_settings

    if isinstance(error, json.JSONDecodeError):
        message = "JSON 内容不完整或格式错误。"
    elif isinstance(error, UnicodeError):
        message = "文件编码无法读取。"
    elif isinstance(error, OSError):
        message = "文件无法读取。"
    elif isinstance(error, ConfigPrivacyError):
        message = "含有不支持保存的设备信息。"
    elif isinstance(error, (remote_selection.SelectionError, remote_settings.RemoteSettingsError)):
        message = str(error)  # These validators contain fixed messages only.
    elif isinstance(error, ConfigFormatError) and str(error) in {
        "录音方式不受支持。", "最长录音时间不受支持。", "设置由较新版本保存，请使用较新版本打开。",
    }:
        message = str(error)
    else:
        message = "配置内容格式不正确。"
    return SettingsLoadIssue(filename, type(error).__name__, message)


def config_root() -> Path:
    from . import dev_session
    if dev_session.is_isolated():
        return dev_session.isolated_root()
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        base = str(Path.home())
    return Path(base) / APP_ID / PRODUCT_ID


def config_path(root: Path = None) -> Path:  # type: ignore[assignment]
    return (root or config_root()) / CONFIG_FILENAME


def key_bindings_path(root: Path = None) -> Path:  # type: ignore[assignment]
    return (root or config_root()) / KEY_BINDINGS_FILENAME


def default_config() -> Dict[str, Any]:
    from . import key_mapping, voice_hotkey_sync_windows, voice_program_manager

    voice_program = voice_program_manager.normalize_voice_program_settings({})
    provider_hotkeys = voice_hotkey_sync_windows.default_hotkeys_by_provider()
    current_hotkey = provider_hotkeys[str(voice_program["provider"])]["hold"]

    return {
        "schema_version": SCHEMA_VERSION,
        # Existing installations predate multi-device selection and must
        # continue to open as RC003 rather than silently switching behavior.
        "selected_device_profile": "xiaomi-rc003",
        # RC003's upstream decoder applies a 10 dB speech gain before the
        # 16 kHz PCM is sent to the virtual microphone.
        "gain_db": 10.0,
        # Remote-side gesture, distinct from the input method's hold shortcut.
        "remote_recording_mode": "hold",
        "remote_recording_limit_seconds": 120,
        "retry_delay": 5.0,
        "max_retry_delay": 60.0,
        "voice_shortcut_enabled": True,
        "voice_hotkey": current_hotkey,
        # Kept fixed for backwards compatibility with older builds. RC003's
        # supported product path is now hold-to-talk only.
        "voice_trigger_mode": "hold",
        "voice_hotkeys": {"hold": current_hotkey},
        "voice_hotkeys_by_provider": provider_hotkeys,
        "voice_program": voice_program,
        "local_transcription_enabled": False,
        "workbuddy_native_voice_enabled": False,
        "doubao_chat_voice_enabled": False,
        "codex_native_voice_enabled": False,
        # Empty until the user explicitly picks one in settings; voice fails
        # closed while this is empty (see audio_output.resolve_selected_endpoint).
        # Both fields together disambiguate endpoints that share a display
        # name across host APIs (e.g. the same device exposed via both
        # Windows WASAPI and MME) - name alone is not always unique.
        "output_endpoint_name": "",
        "output_endpoint_host_api": "",
        # Desktop-shell behavior. Windows login startup itself is owned by
        # the user's HKCU Run value and is deliberately not mirrored here.
        "launch_bridge_on_app_start": False,
        "diagnostic_trace_enabled": True,
        "close_behavior": CLOSE_BEHAVIOR_HIDE_TO_TRAY,
        # A portable build offers each exact helper binary once. The explicit
        # device-page action remains available after the automatic prompt.
        "hid_helper_setup_prompted_offer_id": "",
    }


def _find_forbidden_key_paths(
    node: Union[Dict[str, Any], List[Any], Any], path: str = ""
) -> List[str]:
    """Recursively collect dotted-path locations of any forbidden key,
    found at any nesting depth inside dicts and lists-of-dicts.
    """

    found: List[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            child_path = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and key.casefold() in FORBIDDEN_KEYS:
                found.append(child_path)
            found.extend(_find_forbidden_key_paths(value, child_path))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            found.extend(_find_forbidden_key_paths(item, f"{path}[{index}]"))
    return found


def _assert_no_forbidden_keys(data: Dict[str, Any]) -> None:
    found = _find_forbidden_key_paths(data)
    if found:
        raise ConfigPrivacyError(
            "refusing to persist forbidden identity field(s) at: "
            + ", ".join(sorted(found))
        )


def load_config(path: Path) -> Dict[str, Any]:
    path = Path(path)
    return _read_consistent(path.parent, lambda: _load_config(path))


def _load_config(path: Path, *, committed: bool = True) -> dict:
    from . import remote_selection, remote_settings
    stored = _read_settings_document(path, committed=committed)
    revision = _settings_revision(stored, remote_settings.CONFIG_FIELDS,
                                  remote_selection.active_key(stored or {}))
    result = _normalize_loaded_config(stored)
    if path.name == CONFIG_FILENAME:
        result[_SETTINGS_REVISION] = revision
    return result


def _normalize_loaded_config(stored: dict | None) -> Dict[str, Any]:
    from . import remote_selection, remote_settings
    config = default_config()
    if stored:
        stored = remote_settings.project(stored, remote_settings.CONFIG_FIELDS,
                                         remote_selection.active_key(stored))
        # Normalize the persisted voice fields before merging defaults. A
        # shallow merge would otherwise make a newly introduced default look
        # like an explicitly saved top-level/nested shortcut and could hide
        # the old value that is actually present in the file.
        _normalize_voice_program(stored)
        _normalize_voice_hotkey(stored)
    if stored is not None:
        # Even an empty saved document predates the new-install trace default.
        _normalize_desktop_behavior(stored)
        config.update(stored)
    _normalize_voice_program(config)
    _normalize_voice_hotkey(config)
    _normalize_desktop_behavior(config)
    if remote_selection.KEY in config:
        config[remote_selection.KEY] = remote_selection.normalize(config[remote_selection.KEY])
    profile = remote_selection.active_profile(config)
    if profile:
        config["selected_device_profile"] = profile
    _normalize_remote_recording_mode(config, profile)
    return config


def _preview_config(path: Path) -> Dict[str, Any]:
    """Best-effort display only. Never repair or write the original document."""
    from . import remote_selection, remote_settings

    try:
        stored = _read_settings_document(path) or {}
        try:
            active = remote_selection.active_key(stored)
        except remote_selection.SelectionError:
            stored.pop(remote_selection.KEY, None)
            # An unknown owner cannot borrow any device's private settings.
            if remote_settings.STORE in stored:
                for field in remote_settings.CONFIG_FIELDS:
                    stored.pop(field, None)
            stored.pop(remote_settings.STORE, None)
            active = ""
        try:
            stored = remote_settings.project(stored, remote_settings.CONFIG_FIELDS, active)
        except remote_settings.RemoteSettingsError:
            store = stored.get(remote_settings.STORE)
            try:
                # An unrelated broken record must not hide a valid selected
                # record in this read-only preview. The original stays intact.
                if (not isinstance(store, dict) or type(store.get("schema")) is not int
                        or store["schema"] != 1 or not isinstance(store.get("records"), dict)):
                    raise remote_settings.RemoteSettingsError("invalid preview store")
                preview = dict(stored)
                preview[remote_settings.STORE] = {
                    "schema": 1,
                    "records": {active: store["records"][active]} if active in store["records"] else {},
                    "unassigned": {} if active else store.get("unassigned", {}),
                }
                stored = remote_settings.project(preview, remote_settings.CONFIG_FIELDS, active)
            except remote_settings.RemoteSettingsError:
                for field in remote_settings.CONFIG_FIELDS:
                    stored.pop(field, None)
        stored.pop(remote_settings.STORE, None)
        stored.pop(remote_settings.OWNER, None)
        from .chromecast_voice import LIMITS, DEFAULT_LIMIT
        if stored.get("remote_recording_mode", "hold") not in ("hold", "toggle"):
            stored["remote_recording_mode"] = "hold"
        limit = stored.get("remote_recording_limit_seconds", DEFAULT_LIMIT)
        if type(limit) is not int or limit not in LIMITS:
            stored["remote_recording_limit_seconds"] = DEFAULT_LIMIT
        return _normalize_loaded_config(stored)
    except SETTINGS_READ_ERRORS:
        return _normalize_loaded_config({})


def load_window_settings(root: Path) -> tuple[dict, dict, tuple[SettingsLoadIssue, ...]]:
    """Open the settings shell even when the strict runtime loaders reject data.

    Preview values remain process-local and are write-protected as a pair.
    The bridge and all other consumers retain the strict loaders above/below.
    """
    if os.name == "nt":
        # Create the empty lock at window startup so the first interactive save
        # can acquire it as an existing file. Leave an existing lock untouched.
        try:
            root.mkdir(parents=True, exist_ok=True)
            (root / _SETTINGS_LOCK_FILENAME).touch(exist_ok=False)
        except OSError:
            # A window can still show saved settings from an unwritable folder.
            pass

    try:
        return _read_consistent(root, lambda: _load_window_settings(root))
    except OSError as error:
        issue = _settings_load_issue(CONFIG_FILENAME, error)
        return ({**default_config(), RUNTIME_READ_ONLY_KEY: True},
                {**default_key_bindings(), "bindings": {}, RUNTIME_READ_ONLY_KEY: True},
                (issue,))


def _load_window_settings(root: Path) -> tuple[dict, dict, tuple[SettingsLoadIssue, ...]]:
    from . import remote_selection

    issues = []
    try:
        settings = load_config(config_path(root))
    except SETTINGS_READ_ERRORS as error:
        issues.append(_settings_load_issue(CONFIG_FILENAME, error))
        settings = _preview_config(config_path(root))
    try:
        bindings = (_load_key_bindings_for_selection(key_bindings_path(root), settings)
                    if issues else load_key_bindings(key_bindings_path(root)))
    except SETTINGS_READ_ERRORS as error:
        issues.append(_settings_load_issue(KEY_BINDINGS_FILENAME, error))
        bindings = default_key_bindings(remote_selection.active_profile(settings))
        bindings["bindings"] = {}  # Do not present fallback actions as saved mappings.
    if issues:
        settings[RUNTIME_READ_ONLY_KEY] = True
        bindings[RUNTIME_READ_ONLY_KEY] = True
    return settings, bindings, tuple(issues)


def save_config(path: Path, config: Dict[str, Any]) -> None:
    path = Path(path)
    _assert_settings_writable(config)
    with _settings_lock(path.parent, write=True):
        _recover_settings(path.parent)
        _save_json_atomic(path, _prepare_config(config, _read_settings_document(path)))


def _prepare_config(config: dict, latest: dict | None) -> dict:
    from . import remote_selection, remote_settings
    _check_settings_revision(config, latest, remote_settings.CONFIG_FIELDS,
                             remote_selection.active_key(latest or {}))
    persisted = _without_runtime_only_keys(config)
    if remote_selection.KEY in persisted:
        persisted[remote_selection.KEY] = remote_selection.normalize(persisted[remote_selection.KEY])
    _assert_no_forbidden_keys(persisted)
    _normalize_voice_hotkey(persisted)
    _normalize_voice_program(persisted)
    _normalize_desktop_behavior(persisted)
    profile = remote_selection.active_profile(persisted)
    _normalize_remote_recording_mode(persisted, profile)
    persisted = _without_runtime_only_keys(persisted)
    if latest and remote_settings.STORE in latest and remote_selection.active_key(latest) != persisted.get(remote_settings.OWNER):
        raise remote_settings.RemoteSettingsError("当前设备已切换，请重新载入设置。")
    persisted = remote_settings.pack(persisted, remote_settings.CONFIG_FIELDS,
                                    remote_selection.active_key(persisted), latest)
    if profile:
        persisted.pop("selected_device_profile", None)  # Derived, never a second selection.
    return persisted


def _normalize_remote_recording_mode(document, profile):
    from .remote_selection import CHROMECAST_PROFILE
    from .chromecast_voice import LIMITS, DEFAULT_LIMIT
    mode = document.get("remote_recording_mode", "hold")
    if mode not in ("hold", "toggle"):
        raise ConfigFormatError("录音方式不受支持。")
    document["remote_recording_mode"] = mode if profile == CHROMECAST_PROFILE else "hold"
    limit = document.get("remote_recording_limit_seconds", DEFAULT_LIMIT)
    if type(limit) is not int or limit not in LIMITS:
        raise ConfigFormatError("最长录音时间不受支持。")
    document["remote_recording_limit_seconds"] = limit


def _read_settings_document(path: Path, *, committed: bool = True) -> dict | None:
    content = _settings_bytes(path) if committed else _read_file_snapshot(path)
    return _decode_settings_document(content)


def _decode_settings_document(content: bytes | None) -> dict | None:
    if content is None:
        return None
    value = json.loads(content.decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ConfigFormatError("设置文件不是对象。")
    version = value.get("schema_version")
    if type(version) is int and version > SCHEMA_VERSION:
        raise ConfigFormatError("设置由较新版本保存，请使用较新版本打开。")
    _assert_no_forbidden_keys(value)
    return value


def save_config_and_load(path: Path, config_data: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically save one config and restore the previous file if verification fails."""

    path = Path(path)
    _assert_settings_writable(config_data)
    with _settings_lock(path.parent, write=True):
        _recover_settings(path.parent)
        previous = _read_file_snapshot(path)
        save_config(path, config_data)
        try:
            return load_config(path)
        except BaseException as save_exc:
            try:
                _restore_file_snapshot(path, previous)
                _verify_file_snapshot(path, previous)
            except Exception:
                raise ConfigTransactionError(
                    "config save verification failed and rollback was incomplete"
                ) from save_exc
            raise


def _normalize_voice_hotkey(config: Dict[str, Any]) -> None:
    """Normalize legacy voice settings into provider-scoped hold shortcuts."""

    current = str(config.get("voice_hotkey", "")).strip().lower()
    from . import key_mapping, voice_hotkey_sync_windows, voice_program_manager

    provider_settings = voice_program_manager.normalize_voice_program_settings(
        config.get("voice_program")
    )
    provider_id = str(provider_settings["provider"])
    config["voice_program"] = provider_settings

    raw_mode = str(config.get("voice_trigger_mode", "hold")).strip().lower()
    raw_mode_hotkeys = config.get("voice_hotkeys")
    if not isinstance(raw_mode_hotkeys, dict):
        raw_mode_hotkeys = {}
    saved_hold_hotkey = str(raw_mode_hotkeys.get("hold", "")).strip()
    explicit_current_override = bool(
        current and saved_hold_hotkey and current != saved_hold_hotkey
    )

    if raw_mode == key_mapping.VoiceTriggerMode.TOGGLE.value:
        config[RUNTIME_LEGACY_VOICE_MODE_KEY] = raw_mode
        # Never reinterpret a toggle shortcut as hold-to-talk. Use the
        # separately stored hold shortcut when available. Otherwise retain
        # the right-Alt fallback shipped with those old files; the new-install
        # default must not silently rewrite a historical configuration.
        current = saved_hold_hotkey or key_mapping.LEGACY_HOLD_VOICE_HOTKEY
    elif saved_hold_hotkey and not current:
        current = saved_hold_hotkey

    if not current:
        current = key_mapping.voice_hotkey_for_trigger_mode(
            key_mapping.VoiceTriggerMode.HOLD
        )

    raw_provider_hotkeys = config.get("voice_hotkeys_by_provider")
    has_provider_hotkeys = isinstance(raw_provider_hotkeys, dict)
    if not has_provider_hotkeys:
        # These two repairs apply only to the old global field. They must not
        # rewrite WeType's real native Ctrl+Win default after schema 7.
        if current in {"lctrl+win", "lctrl+lwin"}:
            current = key_mapping.LEGACY_HOLD_VOICE_HOTKEY
        if current == "lalt":
            current = key_mapping.LEGACY_HOLD_VOICE_HOTKEY
        raw_provider_hotkeys = {}

    provider_hotkeys = voice_hotkey_sync_windows.default_hotkeys_by_provider()
    for candidate_provider in voice_program_manager.VOICE_PROGRAM_PROVIDER_ORDER:
        raw_entry = raw_provider_hotkeys.get(candidate_provider)
        if not isinstance(raw_entry, dict):
            continue
        candidate = str(raw_entry.get("hold", "")).strip().lower()
        source = str(raw_entry.get("source", "")).strip().lower()
        if source not in VALID_VOICE_HOTKEY_SOURCES:
            source = VOICE_HOTKEY_SOURCE_MANUAL
        validation = (
            voice_hotkey_sync_windows.validate_provider_hotkey(
                candidate_provider,
                candidate,
            )
            if candidate
            else None
        )
        if validation is None or not validation.ok:
            source = VOICE_HOTKEY_SOURCE_DEFAULT
        provider_hotkeys[candidate_provider] = {
            "hold": validation.hotkey if validation is not None and validation.ok else "",
            "source": source,
        }

    # This provider has no historical scalar shortcut.  Selecting it in an
    # older configuration must not inherit the previous input method's key.
    if (
        not (provider_id == voice_program_manager.VOICE_PROGRAM_CHATTERFLY
             and provider_id not in raw_provider_hotkeys)
        and (
            explicit_current_override
            or not has_provider_hotkeys
            or provider_id not in raw_provider_hotkeys
        )
    ):
        validation = voice_hotkey_sync_windows.validate_provider_hotkey(
            provider_id,
            current,
        )
        provider_hotkeys[provider_id] = {
            "hold": validation.hotkey if validation.ok else "",
            "source": VOICE_HOTKEY_SOURCE_MANUAL,
        }

    current = provider_hotkeys[provider_id]["hold"]

    # Additive per-provider field; never migrate a held shortcut into a toggle.
    for toggle_provider in ("wetype", "sogou", "doubao_ime"):
        entry = raw_provider_hotkeys.get(toggle_provider, {})
        if isinstance(entry, dict) and "toggle" in entry:
            result = voice_hotkey_sync_windows.validate_provider_hotkey(toggle_provider, entry.get("toggle", ""))
            provider_hotkeys[toggle_provider]["toggle"] = result.hotkey if result.ok else ""
            toggle_source = str(entry.get("toggle_source", VOICE_HOTKEY_SOURCE_DEFAULT)).strip().lower()
            provider_hotkeys[toggle_provider]["toggle_source"] = (toggle_source if result.ok and
                toggle_source in VALID_VOICE_HOTKEY_SOURCES else VOICE_HOTKEY_SOURCE_DEFAULT)

    config["schema_version"] = SCHEMA_VERSION
    config["voice_trigger_mode"] = key_mapping.VoiceTriggerMode.HOLD.value
    config["voice_hotkey"] = current
    config["voice_hotkeys"] = {"hold": current}
    config["voice_hotkeys_by_provider"] = provider_hotkeys
    config.pop("voice_release_finish_tap_enabled", None)


def voice_hotkey_trigger_for_settings(config_data, provider_id=None):
    """UI selection only; the legacy runtime mirrors remain held shortcuts."""
    provider = provider_id or config_data.get("voice_program", {}).get("provider")
    return "toggle" if provider in ("wetype", "sogou", "doubao_ime") and config_data.get("remote_recording_mode") == "toggle" else "hold"


def voice_hotkey_for_provider(
    config_data: Dict[str, Any], provider_id: object, *, trigger="hold"
) -> str:
    """Return one provider's normalized hold shortcut without changing selection."""

    from . import voice_hotkey_sync_windows

    provider = str(provider_id).strip().lower()
    entries = config_data.get("voice_hotkeys_by_provider")
    if isinstance(entries, dict):
        entry = entries.get(provider)
        if isinstance(entry, dict):
            candidate = str(entry.get(trigger, "")).strip().lower()
            if candidate:
                validation = voice_hotkey_sync_windows.validate_provider_hotkey(
                    provider,
                    candidate,
                )
                return validation.hotkey if validation.ok else ""
            return ""
    return "" if trigger == "toggle" else voice_hotkey_sync_windows.default_hotkey(provider)


def voice_hotkey_source_for_provider(
    config_data: Dict[str, Any], provider_id: object, *, trigger="hold"
) -> str:
    provider = str(provider_id).strip().lower()
    entries = config_data.get("voice_hotkeys_by_provider")
    if isinstance(entries, dict):
        entry = entries.get(provider)
        if isinstance(entry, dict):
            source = str(entry.get("toggle_source" if trigger == "toggle" else "source", "")).strip().lower()
            if source not in VALID_VOICE_HOTKEY_SOURCES:
                return VOICE_HOTKEY_SOURCE_DEFAULT
            candidate = str(entry.get(trigger, "")).strip().lower()
            if source in {
                VOICE_HOTKEY_SOURCE_AUTO,
                VOICE_HOTKEY_SOURCE_MANUAL,
            }:
                from . import voice_hotkey_sync_windows

                validation = voice_hotkey_sync_windows.validate_provider_hotkey(
                    provider,
                    candidate,
                )
                if not validation.ok:
                    return VOICE_HOTKEY_SOURCE_DEFAULT
            return source
    return VOICE_HOTKEY_SOURCE_DEFAULT


def set_voice_hotkey_for_provider(
    config_data: Dict[str, Any],
    provider_id: object,
    shortcut: str,
    *,
    source: object = None,
    trigger="hold",
) -> None:
    """Update one provider and keep legacy current-provider mirrors coherent."""

    from . import voice_program_manager

    provider = str(provider_id).strip().lower()
    if trigger not in ("hold", "toggle") or trigger == "toggle" and provider not in ("wetype", "sogou", "doubao_ime"):
        raise ValueError("unsupported voice shortcut trigger")
    normalized = str(shortcut).strip().lower()
    entries = config_data.get("voice_hotkeys_by_provider")
    next_entries = dict(entries) if isinstance(entries, dict) else {}
    existing = next_entries.get(provider)
    existing_source = (
        str(existing.get("toggle_source" if trigger == "toggle" else "source", "")).strip().lower()
        if isinstance(existing, dict)
        else ""
    )
    resolved_source = str(source or "").strip().lower()
    if resolved_source not in VALID_VOICE_HOTKEY_SOURCES:
        resolved_source = (
            existing_source
            if existing_source in VALID_VOICE_HOTKEY_SOURCES
            else VOICE_HOTKEY_SOURCE_MANUAL
        )
    next_entries[provider] = dict(existing) if isinstance(existing, dict) else {}
    next_entries[provider].update({trigger: normalized,
        "toggle_source" if trigger == "toggle" else "source": resolved_source})
    config_data["voice_hotkeys_by_provider"] = next_entries
    current_provider = str(
        voice_program_manager.normalize_voice_program_settings(
            config_data.get("voice_program")
        )["provider"]
    )
    if provider == current_provider and trigger == "hold":
        config_data["voice_hotkey"] = normalized
        config_data["voice_hotkeys"] = {"hold": normalized}


def _normalize_voice_program(config: Dict[str, Any]) -> None:
    from . import voice_program_manager

    raw = config.get("voice_program")
    if (
        isinstance(raw, dict)
        and str(raw.get("provider", "")).strip().lower()
        == voice_program_manager.LEGACY_VOICE_PROGRAM_WINDOWS_DICTATION
    ):
        config[RUNTIME_REMOVED_WINDOWS_DICTATION_KEY] = True
    config["voice_program"] = voice_program_manager.normalize_voice_program_settings(
        raw
    )


def _normalize_desktop_behavior(config: Dict[str, Any]) -> None:
    config["local_transcription_enabled"] = config.get("local_transcription_enabled") is True
    config["launch_bridge_on_app_start"] = bool(
        config.get("launch_bridge_on_app_start", False)
    )
    config["diagnostic_trace_enabled"] = bool(
        config.get("diagnostic_trace_enabled", False)
    )
    prompted_offer_id = config.get("hid_helper_setup_prompted_offer_id", "")
    if not isinstance(prompted_offer_id, str) or len(prompted_offer_id) > 128:
        prompted_offer_id = ""
    prompted_offer_id = prompted_offer_id.strip()
    legacy_generation = config.pop("hid_helper_setup_prompted_generation", None)
    legacy_prompted = config.pop("hid_helper_setup_prompted", False)
    if not prompted_offer_id:
        if (
            isinstance(legacy_generation, int)
            and not isinstance(legacy_generation, bool)
            and legacy_generation > 0
        ):
            prompted_offer_id = f"legacy-generation:{legacy_generation}"
        elif legacy_prompted is True:
            prompted_offer_id = "legacy-generation:1"
    config["hid_helper_setup_prompted_offer_id"] = prompted_offer_id
    close_behavior = str(
        config.get("close_behavior", CLOSE_BEHAVIOR_HIDE_TO_TRAY)
    ).strip()
    if close_behavior not in VALID_CLOSE_BEHAVIORS:
        close_behavior = CLOSE_BEHAVIOR_HIDE_TO_TRAY
    config["close_behavior"] = close_behavior
    config["schema_version"] = SCHEMA_VERSION


def default_key_bindings(profile: str = "xiaomi-rc003") -> Dict[str, Any]:
    # Imported lazily to avoid a hard import-order dependency between the two
    # modules at package-load time.
    from . import key_mapping, remote_layout

    return {
        "schema_version": SCHEMA_VERSION,
        "bindings": {
            button_id: action.to_dict()
            for button_id, action in remote_layout.default_actions(profile).items()
        },
        # Secondary gestures follow the reference project's separate map.
        # Keeping the primary action flat preserves compatibility with all
        # existing Windows config files.
        "secondary_bindings": {},
        # One optional remote-button combination layer.  The modifier is
        # inert until at least one second-key action is configured.
        "combo_bindings": {
            "modifier": key_mapping.COMBO_MODIFIER_BUTTON_IDS[0],
            "bindings": {},
            "display_notes": {},
        },
        # Optional user-facing labels for each gesture. They never participate
        # in action parsing or execution and are safe to omit in older files.
        "display_notes": {},
        # Physical signatures are learned from Raw Input captures. They are
        # deliberately independent of semantic actions and contain no device
        # path or Bluetooth identity.
        "physical_bindings": {},
    }


def load_key_bindings(path: Path) -> Dict[str, Any]:
    path = Path(path)
    def load():
        selected = _read_settings_document(path.with_name(CONFIG_FILENAME)) or {}
        return _load_key_bindings_for_selection(path, selected)
    return _read_consistent(path.parent, load)


def load_settings_pair(config_file: Path, bindings_file: Path) -> tuple[dict, dict]:
    root = _settings_pair_root(config_file, bindings_file)
    return _read_consistent(root, lambda: (load_config(config_file), load_key_bindings(bindings_file)))


def _load_key_bindings_for_selection(path: Path, selected: dict, *, committed: bool = True) -> Dict[str, Any]:
    from . import remote_settings, remote_selection
    stored = _read_settings_document(path, committed=committed)
    active = remote_selection.active_key(selected)
    profile = remote_selection.active_profile(selected) or remote_selection.RC003_PROFILE
    bindings = default_key_bindings(profile)
    revision = _settings_revision(stored, remote_settings.BINDING_FIELDS, active)
    if stored is not None:
        if remote_settings.STORE in stored:
            stored = remote_settings.project(stored, remote_settings.BINDING_FIELDS, active)
        for key, value in stored.items():
            if key in {
                "bindings",
                "secondary_bindings",
                "combo_bindings",
                "physical_bindings",
                "display_notes",
            }:
                if isinstance(value, dict):
                    current = bindings.get(key)
                    if not isinstance(current, dict):
                        current = {}
                        bindings[key] = current
                    current.update(value)
                else:
                    bindings[key] = value
            else:
                bindings[key] = value
    if not isinstance(bindings.get("bindings"), dict):
        bindings["bindings"] = {}
    if not isinstance(bindings.get("secondary_bindings"), dict):
        bindings["secondary_bindings"] = {}
    _normalize_physical_bindings(bindings)
    _normalize_semantic_actions(bindings)
    _normalize_secondary_bindings(bindings)
    _normalize_combo_bindings(bindings)
    _normalize_display_notes(bindings, profile)
    if profile == remote_selection.CHROMECAST_PROFILE:
        from . import remote_layout
        valid_buttons = set(remote_layout.button_order(profile))
        for field in ("bindings", "secondary_bindings"):
            bindings[field] = {key: value for key, value in bindings[field].items() if key in valid_buttons}
    bindings["schema_version"] = SCHEMA_VERSION
    if path.name == KEY_BINDINGS_FILENAME:
        bindings[_SETTINGS_REVISION] = revision
    return bindings


def normalize_voice_product_boundary(
    config_data: Dict[str, Any], bindings: Dict[str, Any]
) -> Dict[str, str]:
    """Fail closed for voice mappings the RC003 cannot actually support.

    The returned map is runtime-only and names every button that requires an
    explicit user choice. The caller may display it, log it, or suppress the
    whole button gesture. The original file is not overwritten until save.
    """

    from . import key_mapping

    primary = bindings.get("bindings")
    if not isinstance(primary, dict):
        bindings[RUNTIME_REMOVED_VOICE_BINDINGS_KEY] = {}
        return {}
    legacy_mode = str(
        config_data.get(
            RUNTIME_LEGACY_VOICE_MODE_KEY,
            config_data.get("voice_trigger_mode", "hold"),
        )
    ).strip().lower()
    removed: Dict[str, str] = {}
    for button_id, raw_action in list(primary.items()):
        try:
            action = key_mapping.ButtonAction.from_dict(raw_action)
        except (KeyError, TypeError, ValueError):
            continue
        if action.kind == key_mapping.ActionKind.VOICE:
            if button_id == "mic" and legacy_mode == "hold":
                primary[button_id] = key_mapping.ButtonAction(
                    key_mapping.ActionKind.VOICE_HOLD
                ).to_dict()
            else:
                removed[button_id] = action.kind.value
        elif action.kind == key_mapping.ActionKind.VOICE_TOGGLE:
            removed[button_id] = action.kind.value
        elif (
            action.kind == key_mapping.ActionKind.VOICE_HOLD
            and button_id != "mic"
        ):
            removed[button_id] = action.kind.value

    secondary = bindings.get("secondary_bindings")
    if isinstance(secondary, dict):
        for button_id, trigger_map in secondary.items():
            if not isinstance(trigger_map, dict):
                continue
            for raw_action in trigger_map.values():
                try:
                    action = key_mapping.ButtonAction.from_dict(raw_action)
                except (KeyError, TypeError, ValueError):
                    continue
                if key_mapping.is_voice_action(action):
                    removed.setdefault(button_id, action.kind.value)
    bindings[RUNTIME_REMOVED_VOICE_BINDINGS_KEY] = removed
    return dict(removed)


def _normalize_semantic_actions(bindings: Dict[str, Any]) -> None:
    """Migrate old reference-looking key chords to real action kinds.

    Builds before the semantic action layer wrote values such as
    ``{"kind":"key_combo","keys":["up"]}``.  Keeping those values in
    memory would make the UI look correct while the runtime still takes the
    generic shortcut path.  Convert only the exact built-in chords; arbitrary
    user-recorded combinations remain custom ``key_combo`` actions.
    """

    from . import key_mapping

    def normalize(raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        try:
            action = key_mapping.ButtonAction.from_dict(raw)
        except (KeyError, TypeError, ValueError):
            return raw
        migrated = key_mapping.semantic_action_for_keys(action.keys)
        return migrated.to_dict() if migrated is not None else raw

    primary = bindings.get("bindings")
    if isinstance(primary, dict):
        for button_id, raw in list(primary.items()):
            primary[button_id] = normalize(raw)

    secondary = bindings.get("secondary_bindings")
    if isinstance(secondary, dict):
        for button_id, trigger_map in list(secondary.items()):
            if not isinstance(trigger_map, dict):
                continue
            for trigger_name, raw in list(trigger_map.items()):
                trigger_map[trigger_name] = normalize(raw)

    combo = bindings.get("combo_bindings")
    if isinstance(combo, dict):
        combo_actions = combo.get("bindings")
        if isinstance(combo_actions, dict):
            for button_id, raw in list(combo_actions.items()):
                combo_actions[button_id] = normalize(raw)


def _normalize_secondary_bindings(bindings: Dict[str, Any]) -> None:
    """Keep optional double/long mappings structurally safe on load.

    A malformed secondary entry is ignored by the runtime action lookup, but
    the container itself must still be a mapping so a damaged config cannot
    make the settings page or save path crash. Every physical button,
    including the microphone button, may use ordinary secondary gestures.
    """

    secondary = bindings.get("secondary_bindings")
    if not isinstance(secondary, dict):
        bindings["secondary_bindings"] = {}
        return
    for button_id in list(secondary):
        entry = secondary[button_id]
        if not isinstance(entry, dict):
            secondary.pop(button_id, None)
            continue
        for trigger in list(entry):
            if trigger not in {"double_click", "long_press"} or not isinstance(
                entry[trigger], dict
            ):
                entry.pop(trigger, None)
        if not entry:
            secondary.pop(button_id, None)


def _normalize_combo_bindings(bindings: Dict[str, Any]) -> None:
    """Keep the optional one-modifier combination layer fail-closed."""

    from . import key_mapping

    raw_combo = bindings.get("combo_bindings")
    if not isinstance(raw_combo, dict):
        raw_combo = {}
    modifier = raw_combo.get("modifier")
    if modifier not in key_mapping.COMBO_MODIFIER_BUTTON_IDS:
        modifier = key_mapping.COMBO_MODIFIER_BUTTON_IDS[0]

    normalized_actions: Dict[str, dict] = {}
    raw_actions = raw_combo.get("bindings")
    if isinstance(raw_actions, dict):
        for button_id in key_mapping.COMBO_ACTION_BUTTON_IDS:
            raw_action = raw_actions.get(button_id)
            if not isinstance(raw_action, dict):
                continue
            try:
                action = key_mapping.ButtonAction.from_dict(raw_action)
            except (KeyError, TypeError, ValueError):
                continue
            if (
                action.kind != key_mapping.ActionKind.DISABLED
                and not key_mapping.is_voice_action(action)
            ):
                normalized_actions[button_id] = action.to_dict()

    # A hand-edited file must not let the same physical modifier own both
    # the Fn-style combination layer and delayed double/long gestures. Keep
    # the older single-button gestures and fail the newer combination layer
    # closed until the conflict is resolved in Settings.
    if normalized_actions and key_mapping.has_secondary_action(
        bindings, str(modifier)
    ):
        normalized_actions = {}

    normalized_notes: Dict[str, str] = {}
    raw_notes = raw_combo.get("display_notes")
    if isinstance(raw_notes, dict):
        for button_id in normalized_actions:
            note = raw_notes.get(button_id)
            if isinstance(note, str) and note.strip() and note.strip() != "未命名":
                normalized_notes[button_id] = note.strip()

    bindings["combo_bindings"] = {
        "modifier": str(modifier),
        "bindings": normalized_actions,
        "display_notes": normalized_notes,
    }


def _normalize_physical_bindings(bindings: Dict[str, Any]) -> None:
    """Keep learned physical overrides portable and action-safe."""

    from . import device_profile

    physical = bindings.get("physical_bindings")
    if not isinstance(physical, dict):
        bindings["physical_bindings"] = {}
        return
    bindings["physical_bindings"] = {
        str(signature): str(button_id)
        for signature, button_id in physical.items()
        if isinstance(signature, str)
        and signature.strip()
        and isinstance(button_id, str)
        and button_id in device_profile.ALL_BUTTON_IDS
    }


def _normalize_display_notes(bindings: Dict[str, Any], profile: str = "xiaomi-rc003") -> None:
    """Keep optional display-only labels separate from executable actions."""

    from . import device_profile, key_mapping, remote_layout

    valid_buttons = (set(remote_layout.button_order(profile)) if profile == "chromecast-remote"
                     else device_profile.ALL_BUTTON_IDS)

    raw_notes = bindings.get("display_notes")
    if not isinstance(raw_notes, dict):
        bindings["display_notes"] = {}
        return
    valid_triggers = {
        key_mapping.ButtonTrigger.SINGLE_CLICK.value,
        key_mapping.ButtonTrigger.DOUBLE_CLICK.value,
        key_mapping.ButtonTrigger.LONG_PRESS.value,
    }
    normalized: Dict[str, Dict[str, str]] = {}
    for button_id, trigger_map in raw_notes.items():
        if button_id not in valid_buttons or not isinstance(
            trigger_map, dict
        ):
            continue
        clean_trigger_map = {
            str(trigger): str(note).strip()
            for trigger, note in trigger_map.items()
            if trigger in valid_triggers
            and isinstance(note, str)
            and note.strip()
            and note.strip() != "未命名"
        }
        if clean_trigger_map:
            normalized[str(button_id)] = clean_trigger_map
    bindings["display_notes"] = normalized


def save_key_bindings(path: Path, bindings: Dict[str, Any]) -> None:
    path = Path(path)
    _assert_settings_writable(bindings)
    with _settings_lock(path.parent, write=True):
        _recover_settings(path.parent)
        latest = _read_settings_document(path)
        selected = _read_settings_document(path.with_name(CONFIG_FILENAME)) or {}
        _save_json_atomic(path, _prepare_bindings(bindings, latest, selected))


def _prepare_bindings(bindings: dict, latest: dict | None, selected: dict, *,
                      previous_selection: dict | None = None) -> dict:
    from . import remote_settings, remote_selection
    active = remote_selection.active_key(selected)
    previous_active = active if previous_selection is None else remote_selection.active_key(previous_selection)
    _check_settings_revision(bindings, latest, remote_settings.BINDING_FIELDS, previous_active)
    persisted = _without_runtime_only_keys(bindings)
    persisted["schema_version"] = SCHEMA_VERSION
    _assert_no_forbidden_keys(persisted)
    return remote_settings.pack(persisted, remote_settings.BINDING_FIELDS, active, latest)


def _saved_unassigned_remote_settings(stored, stored_bindings):
    from . import remote_settings, remote_selection
    previous = remote_selection.active_key(stored)
    result = []
    for document, fields, defaults in (
        (stored, remote_settings.CONFIG_FIELDS, default_config()),
        (stored_bindings, remote_settings.BINDING_FIELDS, default_key_bindings()),
    ):
        if remote_settings.STORE in document:
            values = remote_settings.validate(document[remote_settings.STORE], fields)["unassigned"]
            if fields == remote_settings.CONFIG_FIELDS and set(values) == fields:
                # Loading a saved document with only desktop fields used the
                # legacy voice normalizer before it filled the device defaults.
                desktop_only_defaults = _normalize_loaded_config({"schema_version": SCHEMA_VERSION})
                if values == remote_settings.capture(desktop_only_defaults, fields):
                    values = {}
        else:
            values = {} if previous else remote_settings.capture(document, fields)
        # Earlier builds could create an unassigned row from in-memory
        # defaults on the first selection, even with no saved settings.
        result.append(values if any(value != defaults[key] for key, value in values.items()) else {})
    return tuple(result)


def has_unassigned_remote_settings(config_file: Path, bindings_file: Path) -> bool:
    root = _settings_pair_root(config_file, bindings_file)
    return _read_consistent(root, lambda: any(_saved_unassigned_remote_settings(
        _read_settings_document(config_file) or {}, _read_settings_document(bindings_file) or {})))


def switch_remote_settings(config_file: Path, bindings_file: Path, selection: dict,
                           *, allow_legacy_binding: bool = True, restore_unassigned: bool = False,
                           expected_selection: dict | None = None):
    """Switch canonical records only after the caller has stopped old execution.

    Migration is explicit and reversible, not a side effect of load. Unbound
    legacy fields stay unassigned, never inherited by an arbitrary new device.
    """
    config_file, bindings_file = Path(config_file), Path(bindings_file)
    root = _settings_pair_root(config_file, bindings_file)
    with _settings_lock(root, write=True):
        _recover_settings(root)
        return _switch_remote_settings(config_file, bindings_file, selection, allow_legacy_binding,
                                       restore_unassigned, expected_selection)


def _switch_remote_settings(config_file, bindings_file, selection, allow_legacy_binding,
                            restore_unassigned, expected_selection):
    from . import remote_settings, remote_selection
    stored = _read_settings_document(config_file) or {}
    if (expected_selection is not None
            and remote_selection.normalize(stored.get(remote_selection.KEY)) != expected_selection):
        raise remote_settings.RemoteSettingsError("设备列表已更改，请重新打开无线麦后再保存。")
    stored_bindings = _read_settings_document(bindings_file) or {}
    legacy_config, legacy_bindings = _saved_unassigned_remote_settings(stored, stored_bindings)
    if restore_unassigned and not (legacy_config or legacy_bindings):
        raise remote_settings.RemoteSettingsError("没有待恢复的旧设置。")
    # Normalize a saved voice configuration as a group, so a legacy shortcut
    # also replaces its per-provider mirror. Leave other absent fields alone.
    voice_fields = {"voice_program", "voice_hotkey", "voice_trigger_mode",
                    "voice_hotkeys", "voice_hotkeys_by_provider"}
    if voice_fields.intersection(legacy_config):
        legacy_config.update(remote_settings.capture(_normalize_loaded_config(legacy_config), voice_fields))
    old_config = _normalize_loaded_config(stored)
    old_bindings = _load_key_bindings_for_selection(bindings_file, stored)
    settings, bindings = remote_settings.switch_views(
        old_config, old_bindings, selection, legacy=(legacy_config, legacy_bindings),
        allow_legacy_binding=allow_legacy_binding,
        restore_unassigned=restore_unassigned)
    # Supply fresh defaults for a genuinely new entity, never the old view.
    merged = default_config()
    merged.update(settings)
    settings = merged
    merged = default_key_bindings(remote_selection.active_profile(settings))
    merged.update(bindings)
    bindings = merged
    _normalize_voice_program(settings)
    _normalize_voice_hotkey(settings)
    profile = remote_selection.active_profile(settings)
    _normalize_remote_recording_mode(settings, profile)
    active = remote_selection.active_key(settings)
    settings = remote_settings.pack(_without_runtime_only_keys(settings), remote_settings.CONFIG_FIELDS, active)
    bindings = remote_settings.pack(_without_runtime_only_keys(bindings), remote_settings.BINDING_FIELDS, active)
    settings.pop("selected_device_profile", None)
    _assert_no_forbidden_keys(settings)
    _assert_no_forbidden_keys(bindings)
    # Older readers use the active pointer in config.json. Write that last.
    return _commit_settings(config_file, bindings_file, settings, bindings)


def save_settings_pair(
    config_file: Path,
    config_data: Dict[str, Any],
    bindings_file: Path,
    bindings_data: Dict[str, Any],
) -> None:
    save_settings_pair_and_load(config_file, config_data, bindings_file, bindings_data)


def save_settings_pair_and_load(
    config_file: Path,
    config_data: Dict[str, Any],
    bindings_file: Path,
    bindings_data: Dict[str, Any],
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Publish both validated settings files together and return the saved view."""

    config_file, bindings_file = Path(config_file), Path(bindings_file)
    root = _settings_pair_root(config_file, bindings_file)
    _assert_settings_writable(config_data)
    _assert_settings_writable(bindings_data)
    with _settings_lock(root, write=True):
        _recover_settings(root)
        previous_settings = _read_settings_document(config_file)
        settings = _prepare_config(config_data, previous_settings)
        bindings = _prepare_bindings(bindings_data, _read_settings_document(bindings_file),
                                     settings, previous_selection=previous_settings or {})
        return _commit_settings(config_file, bindings_file, settings, bindings)


def _settings_pair_root(config_file: Path, bindings_file: Path) -> Path:
    config_file, bindings_file = Path(config_file), Path(bindings_file)
    if ((config_file.name, bindings_file.name) != _SETTINGS_FILES
            or config_file.parent.resolve() != bindings_file.parent.resolve()):
        raise ValueError("paired settings must use the standard files in one directory")
    return config_file.parent


def _settings_revision(stored, fields, active) -> str:
    from . import remote_settings
    view = None
    if stored is not None:
        view = remote_settings.project(stored, fields, active)
        for key in _RUNTIME_ONLY_KEYS | {remote_settings.STORE, remote_settings.OWNER}:
            view.pop(key, None)
    # A save may retain newer settings for another remote. Only the active
    # view and shared fields participate in this conflict check.
    content = json.dumps((active, view), sort_keys=True).encode("ascii")
    return hashlib.sha256(content).hexdigest()


def _check_settings_revision(candidate, latest, fields, active) -> None:
    expected = candidate.get(_SETTINGS_REVISION)
    if expected is not None and expected != _settings_revision(latest, fields, active):
        from .remote_settings import RemoteSettingsError
        raise RemoteSettingsError("设置已被更新，请重新打开无线麦后再保存。")


@contextmanager
def _settings_lock(root: Path, *, write: bool = False):
    """One writer or coherent reader across processes sharing the same directory."""
    root = Path(root).resolve()
    held = getattr(_settings_locks, "root", None)
    if held == root:
        yield True
        return
    lock_path = root / _SETTINGS_LOCK_FILENAME
    if write:
        root.mkdir(parents=True, exist_ok=True)
    try:
        stream = lock_path.open("a+b" if write else "rb")
    except FileNotFoundError:
        if write:
            raise
        yield False
        return
    with stream:
        _lock_settings_file(stream)
        _settings_locks.root = root
        try:
            yield True
        finally:
            _settings_locks.root = held
        # Closing the handle releases the OS lock, including after a crash.


def _lock_settings_file(stream) -> None:
    deadline = time.monotonic() + 2.0
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            if time.monotonic() >= deadline:
                raise OSError("设置正在保存，请稍后重试。") from error
            time.sleep(0.025)


def _read_consistent(root: Path, read):
    root = Path(root)
    with _settings_lock(root) as locked:
        if locked:
            return read()
        # Opening an untouched or legacy directory creates no files. If its
        # first writer starts during this read, retry under the new lock.
        try:
            result = read()
        except SETTINGS_READ_ERRORS:
            if not (root / _SETTINGS_LOCK_FILENAME).exists():
                raise
        else:
            if not (root / _SETTINGS_LOCK_FILENAME).exists():
                return result
    with _settings_lock(root):
        return read()


def _recovery_snapshot(root: Path) -> dict[str, bytes | None] | None:
    try:
        with (root / _SETTINGS_RECOVERY_FILENAME).open("rb") as stream:
            data = stream.read(_SETTINGS_RECOVERY_MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    try:
        if len(data) > _SETTINGS_RECOVERY_MAX_BYTES:
            raise ValueError("recovery file too large")
        snapshot = json.loads(data)
        if not isinstance(snapshot, dict) or set(snapshot) != set(_SETTINGS_FILES):
            raise ValueError("invalid recovery entries")
        return {name: None if content is None else base64.b64decode(content, validate=True)
                for name, content in snapshot.items()}
    except (ValueError, TypeError, RecursionError) as error:
        raise ConfigTransactionError("设置恢复记录无法读取，已保留原文件。") from error


def _settings_bytes(path: Path, *, limit: int | None = None) -> bytes | None:
    path = Path(path)
    snapshot = _recovery_snapshot(path.parent) if path.name in _SETTINGS_FILES else None
    if snapshot is not None:
        return snapshot[path.name]
    try:
        with path.open("rb") as stream:
            return stream.read() if limit is None else stream.read(limit + 1)
    except FileNotFoundError:
        return None


def read_saved_selection_bytes(path: Path, limit: int) -> bytes | None:
    """Read only the committed file, including for the narrow device helper."""
    path = Path(path)
    return _read_consistent(path.parent, lambda: _settings_bytes(path, limit=limit))


def _recover_settings(root: Path) -> None:
    snapshot = _recovery_snapshot(root)
    if snapshot is None:
        return
    try:
        for name, previous in snapshot.items():
            path = root / name
            if _read_file_snapshot(path) != previous:
                _restore_file_snapshot(path, previous)
                _verify_file_snapshot(path, previous)
        (root / _SETTINGS_RECOVERY_FILENAME).unlink()
    except OSError as error:
        raise ConfigTransactionError("设置恢复尚未完成，已保留上次完整保存的内容。") from error


def _commit_settings(config_file, bindings_file, settings, bindings) -> tuple[dict, dict]:
    root = config_file.parent
    journal = root / _SETTINGS_RECOVERY_FILENAME
    snapshots = {path.name: _read_file_snapshot(path) for path in (config_file, bindings_file)}
    recovery = {name: None if previous is None else base64.b64encode(previous).decode("ascii")
                for name, previous in snapshots.items()}
    settings_bytes = _json_bytes(settings)
    bindings_bytes = _json_bytes(bindings)
    if len(_json_bytes(recovery)) > _SETTINGS_RECOVERY_MAX_BYTES:
        raise ConfigTransactionError("原设置文件过大，无法安全保存。")
    _save_json_atomic(journal, recovery)
    try:
        _save_json_atomic(bindings_file, bindings)
        _save_json_atomic(config_file, settings)
        _verify_file_snapshot(config_file, settings_bytes)
        _verify_file_snapshot(bindings_file, bindings_bytes)
        saved = _load_config(config_file, committed=False)
        saved_bindings = _load_key_bindings_for_selection(bindings_file, saved, committed=False)
        # Readers use the previous pair until this commit point.
        journal.unlink()
    except BaseException:
        _recover_settings(root)
        raise
    return saved, saved_bindings


def _save_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    """Write one settings file without exposing a half-written JSON file."""
    _save_bytes_atomic(path, _json_bytes(data))


def _json_bytes(data: dict) -> bytes:
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _without_runtime_only_keys(data: Dict[str, Any]) -> Dict[str, Any]:
    _assert_settings_writable(data)
    return {
        key: value
        for key, value in data.items()
        if key not in _RUNTIME_ONLY_KEYS
    }


def _assert_settings_writable(data: dict) -> None:
    if data.get(RUNTIME_READ_ONLY_KEY):
        raise ConfigReadOnlyError("配置读取异常，原文件已保留；修复后请重新打开无线麦。")


def _save_bytes_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(file_descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def _restore_file_snapshot(path: Path, content: bytes | None) -> None:
    if content is None:
        path.unlink(missing_ok=True)
        return
    _save_bytes_atomic(path, content)


def _read_file_snapshot(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _verify_file_snapshot(path: Path, content: bytes | None) -> None:
    if content is None:
        try:
            path.stat()
        except FileNotFoundError:
            return
        raise OSError("restored file should not exist")
    if not path.is_file() or path.read_bytes() != content:
        raise OSError("restored file does not match its previous contents")
