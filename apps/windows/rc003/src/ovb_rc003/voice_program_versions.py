"""Read-only version notes for the selected input method, built off the UI thread."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import sys

from . import app_voice_identity, voice_compatibility as compatibility, voice_program_manager as programs


SCOPES = {
    programs.VOICE_PROGRAM_WETYPE: compatibility.Scope.WETYPE_FINISH,
    programs.VOICE_PROGRAM_SOGOU: compatibility.Scope.SOGOU_SUBMIT,
    programs.VOICE_PROGRAM_DOUBAO_IME: compatibility.Scope.DOUBAO_IME,
}


def _version(value: str) -> str:
    match = re.fullmatch(r"[vV]?([0-9]{1,8}(?:\.[0-9]{1,8}){1,3})", str(value).strip())
    return match[1] if match else ""


def _registered_version(name: str, executable: Path | None) -> str:
    """Do not attach the version of another installation to a running component."""
    if sys.platform != "win32":
        return ""
    import winreg

    found = set()
    key = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                    directory = str(winreg.QueryValueEx(handle, "InstallLocation")[0]).strip('"')
                    root = Path(os.path.expandvars(directory))
                    if not root.is_absolute() or (executable and not executable.is_relative_to(root)):
                        continue
                    version = _version(winreg.QueryValueEx(handle, "DisplayVersion")[0])
                    if version:
                        found.add(version)
            except (OSError, ValueError):
                continue
    return found.pop() if len(found) == 1 else ""


def _stamp(stat):
    # Windows stat(path) and fstat(handle) can report different ctimes.
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@lru_cache(maxsize=8)
def _note_digest(path, stamp):
    # Cache only the read-only note. Voice actions still check their own target.
    with path.open("rb") as stream:
        if _stamp(os.fstat(stream.fileno())) != stamp:
            raise OSError("Component changed")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if _stamp(os.fstat(stream.fileno())) != stamp:
            raise OSError("Component changed")
        return digest


def _file_state(path, builds, catalog):
    try:
        stamp = _stamp(path.stat())
        digest = _note_digest(path, stamp)
        if _stamp(path.stat()) == stamp:
            return catalog.build_state(digest, built_in=digest in builds)
    except OSError:
        pass
    return "unknown"


def _number(version):
    return tuple(map(int, version.split("."))) if version else ()


def _note(details, message, state="unknown"):
    return {"details": "　".join(part for part in details if part),
            "message": message, "state": state}


def _reference(builds, catalog):
    # Catalogs may contain only file digests. Never infer an inclusive version
    # range, or name a withdrawn build as the suggested reference version.
    return max((v for digest, v in builds.items() if digest not in catalog.withdrawn),
               key=_number, default="")


def _missing(builds, catalog, *, independent=False, main=""):
    details = [f"本机 {main}"] if main else []
    reference = _reference(builds, catalog)
    if reference:
        details.append(("已适配组件 " if independent else "已适配版本 ") + reference)
    return _note(details, "未检测到语音组件" if main else "未检测到输入法")


def _build_note(main, component, state, feature, builds, catalog, *, independent=False, toggle_only=False):
    reference = _reference(builds, catalog)
    details = [f"本机 {main}" if main else "本机版本未知"]
    if independent or (component and component != main):
        details.append(f"语音组件 {component}" if component else "语音组件版本未知")
    if reference and (not component or _number(reference) > _number(component)
                      or (state != "matched" and reference != component)):
        details.append(("已适配组件 " if independent else "已适配版本 ") + reference)
    message = {
        "matched": "已适配", "withdrawn": "适配已撤回", "unverified": "尚未验证",
        "unknown": "暂时无法核对",
    }[state]
    note = _note(details, feature + message, state)
    if toggle_only:
        # Hold uses the configured shortcut. The catalog only governs automatic
        # finish in toggle mode. Switching modes requires no new disk access.
        note["holdMessage"] = {
            "matched": "语音组件已匹配",
            "unverified": "组件尚未验证，仍可尝试按住说话",
            "withdrawn": "组件适配已撤回",
            "unknown": "暂时无法核对语音组件",
        }[state]
    return note


def _chatterfly(executable):
    from . import chatterfly_control_windows as chatterfly

    main = _registered_version("Chatterfly", executable) or _version(executable.parent.name)
    details = [f"本机 {main}" if main else "本机版本未知"]
    try:
        image = Path(chatterfly.WindowsTransport().active_image())
    except OSError:
        # Several old voiceinput.exe directories can coexist. The newest one
        # need not be the one Chatterfly is using.
        return _note(details, "暂未识别到语音接口")
    component = _version(app_voice_identity.executable_version(image)) or _version(image.parent.name)
    details.append(f"语音组件 {component}" if component else "语音组件版本未知")
    return _note(details, "已识别语音接口", "matched")


def inspect_version(status: programs.VoiceProgramStatus, root: Path) -> dict[str, str]:
    provider, executable = status.provider_id, status.executable
    if provider not in SCOPES and provider != programs.VOICE_PROGRAM_CHATTERFLY:
        return {}
    if provider == programs.VOICE_PROGRAM_CHATTERFLY:
        return _chatterfly(executable) if executable else _note([], "未检测到输入法")

    catalog = compatibility.snapshot_for(root, SCOPES[provider])
    if provider == programs.VOICE_PROGRAM_SOGOU:
        from . import sogou_submit_windows as sogou

        main = _registered_version(programs._SOGOU_UNINSTALL_SUBKEY, executable)
        builds = {sogou.APP_ASAR_SHA256.lower(): sogou.COMPONENT_VERSION}
        if not executable:
            return _missing(builds, catalog, independent=True, main=main)
        component = _version(executable.parent.parent.name)
        package = executable.parent / "resources" / "app.asar"
        state = _file_state(package, builds, catalog)
        return _build_note(main, component, state, "开关型自动提交", builds, catalog,
                           independent=True, toggle_only=True)

    if provider == programs.VOICE_PROGRAM_WETYPE:
        from . import chromecast_wetype_finish as wetype

        builds = {digest: data[0] for digest, data in wetype.VERIFIED_BUILDS.items()}
        if not executable:
            return _missing(builds, catalog)
        image = executable.with_name(programs._WETYPE_SETTINGS_EXE)
        folder = _version(executable.parent.name)
        main = _registered_version("WeType", executable) or folder
        component = _version(app_voice_identity.executable_version(image)) or folder
        state = _file_state(image, builds, catalog)
        return _build_note(main, component, state, "开关型自动关麦", builds, catalog, toggle_only=True)

    from . import doubao_voice_keyboard as doubao

    if not executable:
        return _missing(doubao.SERVICE_VERSIONS, catalog)
    image = doubao.registered_service()
    main = _version(image.parent.name) if image else ""
    state = doubao.service_state(image, catalog) if image and image.is_file() else "unknown"
    note = _build_note(main, main, state, "语音服务", doubao.SERVICE_VERSIONS, catalog)
    if state == "unverified":
        note["message"] = "无线麦暂时无法启动这版豆包的语音输入。可换用其他输入法或「模型转写」。"
    return note
