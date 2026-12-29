"""Local transcription settings and component jobs, independent of the Qt shell.

The settings thread prepares jobs and applies their results. Workers only call
the supplied reporters, so the host owns dispatch, thread tracking and shutdown.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import threading

from . import bridge_runtime_status, local_transcription, local_voice_assets as assets, logging_setup, model_storage, model_voice, polish_assets

# Non-negative values are the existing QML progress scale (0–100).
IDLE = -1
PAUSED = -2
FAILED = -3


def _size_text(files: tuple[assets.ComponentFile, ...]) -> str:
    size = sum(item.size for item in files)
    if size >= 1_000_000_000:
        return f"{size / 1_000_000_000:.2f} GB"
    if size >= 1_000_000:
        return f"{size / 1_000_000:.0f} MB"
    if size >= 1_000:
        return f"{size / 1_000:.0f} KB"
    return f"{size} B"


class LocalVoiceSettings:
    def __init__(self, root: Path, shutdown: threading.Event, *, polish=False, options=None):
        self._root = root
        self.kind = "polish" if polish else "speech"
        self.location = (options or {}).get("folders", {}).get(self.kind, "")
        self.moving = False
        self.variant = model_voice.LOCAL_POLISH if polish else assets.DEFAULT
        self.files = polish_assets if polish else assets
        self.label = "润色组件" if polish else "识别组件"
        self.polish = None if polish else LocalVoiceSettings(root, shutdown, polish=True, options=options)
        self._shutdown = shutdown
        self._cancel = threading.Event()
        self._plan: tuple[assets.ComponentFile, ...] = ()
        self.removing = False
        if not polish:
            assets.cleanup_pending(root)
            if self.location and (storage := self.storage_root()) is not None:
                assets.cleanup_pending(storage)
        self._refresh()

    @property
    def busy(self) -> bool:
        return self.moving or self.removing or self.progress >= 0 or bool(self.polish and self.polish.busy)

    @property
    def active(self):
        # The UI only schedules one component worker at a time.
        return self.polish if self.polish and self.polish.busy else self

    def storage_root(self):
        return model_storage.available(self._root, {"folders": {self.kind: self.location}}, self.kind)

    def view(self):
        return dict(ready=self.ready, storage=self.storage, progress=self.progress, removing=self.removing,
                    moving=self.moving, folder=self.location or str(self._root),
                    defaultFolder=str(self._root), folderUrl=Path(self.location or self._root).absolute().as_uri())

    def finish_move(self, location):
        self.moving = False
        self.location = location
        self.cancel_removal()
        self._refresh()

    def select(self, variant):
        if variant == self.variant:
            return
        if self.busy:
            raise assets.ComponentBusy
        self.cancel_removal()
        self.variant = variant
        self._refresh()

    def _storage_text(self, root) -> str:
        try:
            files = self.files.component_files(root, self.variant)
        except OSError:
            return "无法读取"
        return _size_text(files) if files else ""

    def _refresh(self) -> None:
        if self.variant in model_voice.CLOUD:
            self.storage, self.ready, self.progress = "", False, IDLE
            return
        root = self.storage_root()
        self.storage = self._storage_text(root) if root else ""
        self.ready = bool(root and self.files.ready(root, self.variant))
        self.progress = PAUSED if root and not self.ready and self.files.has_download_progress(root, self.variant) else IDLE

    def route_changed(self) -> None:
        if self.polish:
            self.polish.route_changed()
        # An existing download keeps its progress when the user switches routes.
        if self.variant in model_voice.CLOUD:
            return
        if not self.busy:
            self._refresh()
        self.cancel_removal()

    def open_folder(self) -> None:
        root = self.storage_root()
        if root is None:
            raise FileNotFoundError
        self.files.open_folder(root)

    def prepare_removal(self) -> str:
        self.cancel_removal()
        root = self.storage_root()
        if root is None:
            raise FileNotFoundError
        self._plan = self.files.component_files(root, self.variant)
        return _size_text(self._plan) if self._plan else ""

    def cancel_removal(self) -> None:
        self._plan = ()

    def removal_task(
        self, allowed: Callable[[], bool], report: Callable[[str, bool], None],
    ) -> Callable[[], None] | None:
        # Consume the exact confirmation once, even when the host has become busy.
        files, self._plan = self._plan, ()
        if not files or not allowed() or self.busy or self._shutdown.is_set():
            return None
        self.removing = True

        def remove():
            deferred = False
            try:
                root = self.storage_root()
                if root is None:
                    raise assets.ComponentChanged
                deferred = local_transcription.remove_components(self._root, files, self.variant, storage=root)
                error = ""
            except assets.ComponentBusy:
                error = self.label + "正在使用，请稍后再删除。"
            except assets.ComponentChanged:
                error = self.label + "已有变化，请重新确认删除。"
            except Exception as exc:
                logging_setup.get_logger(self._root).warning(
                    "Local voice component removal failed: %s", type(exc).__name__)
                error = "未能全部删除，请检查文件权限或完全退出无线麦后重新打开再试。"
            if not self._shutdown.is_set():
                report(error, deferred)

        return remove

    def finish_removal(self, deferred: bool) -> str:
        self.removing = False
        self._refresh()
        return ("已删除模型。完全退出无线麦后，下次启动会清理占用中的运行库。"
                if deferred else f"已删除{self.label}，设置和按键映射已保留。")

    def pause_download(self) -> None:
        self._cancel.set()
        if self.polish:
            self.polish.pause_download()

    def download_task(
        self, *, can_start: bool, report: Callable[[int], None],
    ) -> Callable[[], None] | None:
        if self.moving or self.removing or self.variant in model_voice.CLOUD:
            return None
        if self.progress >= 0:
            self.pause_download()
            return None
        if not can_start or self._shutdown.is_set():
            return None
        self._cancel.clear()
        self.cancel_removal()
        self.progress = 0

        def download():
            last = IDLE

            def progress(value):
                nonlocal last
                if value != last and not self._shutdown.is_set():
                    last = value
                    report(value)

            try:
                root = self.storage_root()
                if root is None:
                    raise FileNotFoundError
                self.files.install(root, self._cancel, progress, self.variant)
                result = IDLE
            except assets.Cancelled:
                result = PAUSED
            except Exception as exc:
                logging_setup.get_logger(self._root).warning(
                    "Local voice component installation failed: %s", type(exc).__name__)
                result = FAILED
            if not self._shutdown.is_set():
                report(result)

        return download

    def update_download(self, value: int) -> None:
        self.progress = value
        if value < 0:
            root = self.storage_root()
            self.storage = self._storage_text(root) if root else ""
            self.ready = bool(root and value == IDLE and self.files.ready(root, self.variant))

    def status(self, provider: str, state: str, settings=None) -> str:
        opts = model_voice.preferences(settings or {})
        missing = model_voice.missing_service(opts)
        online = opts["speech"] in model_voice.CLOUD
        if missing:
            return "请先配置" + model_voice.CLOUD[missing] + "密钥"
        if not online and not self.ready:
            return "请在语音页下载识别组件"
        if opts["enabled"] and opts["polish"] == model_voice.LOCAL_POLISH and not self.polish.ready:
            return "请在语音页下载润色组件，下载前使用识别原文"
        ready = "在线识别已配置" if online else "本地模型转写已就绪"
        if provider != local_transcription.PROVIDER:
            return ready
        return {
            "online_failed": "在线识别失败，请检查网络和服务设置",
            "model_original": "润色未完成，已输入识别原文",
            "model_display": "已显示全文，可在气泡中复制",
            "local_target": "未确认输入成功，转写结果已保留在气泡中",
            "local_failed": "本地识别失败，请在语音页检查组件",
            bridge_runtime_status.VOICE_RUNTIME_ACTIVE: "正在录音",
            bridge_runtime_status.VOICE_RUNTIME_FINISHING: "正在处理文字",
            bridge_runtime_status.VOICE_RUNTIME_SUCCESS: "转写完成，已发送文字到输入框",
            bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY: "没有识别到语音，请重试",
        }.get(state, ready)
