"""Read and validate an applied pair of bridge settings without running input or audio."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import config, hotkey, key_mapping, remote_layout, remote_selection


def runtime_voice_hotkey_text(config_data: dict) -> str:
    configured = str(config_data.get("voice_hotkey", "")).strip()
    return configured or key_mapping.voice_hotkey_for_trigger_mode(
        key_mapping.VoiceTriggerMode.HOLD
    )


def file_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


@dataclass(frozen=True)
class SettingsChange:
    revision: tuple[int, int]
    settings: dict
    bindings: dict
    removed_voice_bindings: dict
    hotkey: hotkey.HotkeySpec


class SettingsSource:
    """Track paired revisions. The bridge decides when it is safe to apply one."""

    def __init__(self, settings_path: Path, bindings_path: Path):
        self.settings_path = settings_path
        self.bindings_path = bindings_path
        self.applied = self._revision()
        self._retry = None

    def _revision(self):
        return file_mtime_ns(self.settings_path), file_mtime_ns(self.bindings_path)

    def read_change(self, current: dict, *, logger, retry) -> SettingsChange | None:
        revision = self._revision()
        if revision == self.applied:
            return None
        try:
            settings, bindings = config.load_settings_pair(self.settings_path, self.bindings_path)
            if remote_selection.active_key(settings) != remote_selection.active_key(current):
                raise remote_selection.SelectionError("设备选择已变化，须先停止旧服务再切换。")
            removed = config.normalize_voice_product_boundary(settings, bindings)
            shortcut = hotkey.HotkeySpec.parse(runtime_voice_hotkey_text(settings))
        except Exception as exc:  # Keep the last valid pair.
            logger.warning("settings reload skipped: %s", exc)
            if isinstance(exc, OSError) and self._retry != revision:
                self._retry = revision
                retry()
            else:
                self._retry = None
                self.applied = revision
            return None
        self._retry = None
        return SettingsChange(revision, settings, bindings, removed, shortcut)


def needs_navigation(profile, bindings, removed_voice_bindings) -> bool:
    """Only active mappings count. A primary voice action owns its entire button."""
    for button in remote_layout.button_order(profile):
        if button in removed_voice_bindings:
            continue
        primary = key_mapping.button_action_for(bindings, button, key_mapping.ButtonTrigger.SINGLE_CLICK)
        if key_mapping.is_voice_action(primary):
            continue
        if any(key_mapping.button_action_for(bindings, button, trigger).kind
               == key_mapping.ActionKind.ELEMENT_NAVIGATION_TOGGLE
               for trigger in key_mapping.ButtonTrigger):
            return True
    return False
