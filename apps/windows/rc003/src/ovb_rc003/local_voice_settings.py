"""Local transcription settings and component jobs, independent of the Qt shell.

The settings thread prepares jobs and applies their results. Workers only call
the supplied reporters, so the host owns dispatch, thread tracking and shutdown.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import threading

from . import bridge_runtime_status, local_transcription, local_voice_assets as assets, logging_setup

# Non-negative values are the existing QML progress scale (0–100).
IDLE = -1
PAUSED = -2
FAILED = -3


def _size_text(files: tuple[assets.ComponentFile, ...]) -> str:
    size = sum(item.size for item in files)
    if size >= 1_000_000:
        return f"{size / 1_000_000:.0f} MB"
    if size >= 1_000:
        return f"{size / 1_000:.0f} KB"
    return f"{size} B"


class LocalVoiceSettings:
    def __init__(self, root: Path, shutdown: threading.Event):
        self._root = root
        self._shutdown = shutdown
        self._cancel = threading.Event()
        self._plan: tuple[assets.ComponentFile, ...] = ()
        self.removing = False
        assets.cleanup_pending(root)
        self._refresh()

    @property
    def busy(self) -> bool:
        return self.removing or self.progress >= 0

    def _storage_text(self) -> str:
        try:
            files = assets.component_files(self._root)
        except OSError:
            return "无法读取"
        return _size_text(files) if files else ""

    def _refresh(self) -> None:
        self.storage = self._storage_text()
        self.ready = assets.ready(self._root)
        self.progress = PAUSED if not self.ready and assets.has_download_progress(self._root) else IDLE

    def route_changed(self) -> None:
        # An existing download keeps its progress when the user switches routes.
        self.ready = assets.ready(self._root)
        self.storage = self._storage_text()
        self.cancel_removal()

    def open_folder(self) -> None:
        assets.open_folder(self._root)

    def prepare_removal(self) -> str:
        self.cancel_removal()
        self._plan = assets.component_files(self._root)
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
                deferred = local_transcription.remove_components(self._root, files)
                error = ""
            except assets.ComponentBusy:
                error = "识别组件正在使用，请稍后再删除。"
            except assets.ComponentChanged:
                error = "识别组件已有变化，请重新确认删除。"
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
                if deferred else "已删除识别组件，设置和按键映射已保留。")

    def pause_download(self) -> None:
        self._cancel.set()

    def download_task(
        self, *, can_start: bool, report: Callable[[int], None],
    ) -> Callable[[], None] | None:
        if self.removing:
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
                assets.install(self._root, self._cancel, progress)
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
            self.storage = self._storage_text()
            self.ready = value == IDLE and assets.ready(self._root)

    def status(self, provider: str, state: str) -> str:
        if not self.ready:
            return "请在语音页下载识别组件"
        if provider != local_transcription.PROVIDER:
            return "本地模型转写已就绪"
        return {
            "local_target": "未确认输入成功，转写结果已保留在气泡中",
            "local_failed": "本地识别失败，请在语音页检查组件",
            bridge_runtime_status.VOICE_RUNTIME_ACTIVE: "正在录音",
            bridge_runtime_status.VOICE_RUNTIME_FINISHING: "正在本地转写",
            bridge_runtime_status.VOICE_RUNTIME_SUCCESS: "转写完成，已发送文字到输入框",
            bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY: "没有识别到语音，请重试",
        }.get(state, "本地模型转写已就绪")
