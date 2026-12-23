"""Offline Windows identity checks for application-owned voice controls."""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import re
from uuid import UUID

from .chromecast_pipe_windows import _bind


# Only the signer actually selected by WinVerifyTrust is eligible. Match the
# organization and registration number, not the leaf certificate's expiry/key.
_TENCENT = ("Tencent Technology (Shenzhen) Company Limited", "9144030071526726XG")
_PUBLISHERS = {
    "doubao_chat": ("北京春田知韵科技有限公司", "91110102MACQD9K640"),
    "workbuddy": _TENCENT,
}


class _File(C.Structure):
    _fields_ = [("size", W.DWORD), ("path", W.LPCWSTR), ("handle", W.HANDLE), ("subject", C.c_void_p)]


class _Trust(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("policy", C.c_void_p), ("client", C.c_void_p),
        ("ui", W.DWORD), ("revocation", W.DWORD), ("choice", W.DWORD),
        ("file", C.POINTER(_File)), ("action", W.DWORD), ("state", W.HANDLE),
        ("url", W.LPWSTR), ("flags", W.DWORD), ("context", W.DWORD), ("settings", C.c_void_p),
    ]


class _ProviderCert(C.Structure):
    # Only the first two fields of the borrowed CRYPT_PROVIDER_CERT are read.
    _fields_ = [("size", W.DWORD), ("cert", C.c_void_p)]


def _publisher(image):
    trust = C.WinDLL("wintrust")
    verify = _bind(trust, "WinVerifyTrust", W.LONG, W.HWND, C.c_void_p, C.POINTER(_Trust))
    provider = _bind(trust, "WTHelperProvDataFromStateData", C.c_void_p, W.HANDLE)
    signer = _bind(trust, "WTHelperGetProvSignerFromChain", C.c_void_p,
                   C.c_void_p, W.DWORD, W.BOOL, W.DWORD)
    leaf = _bind(trust, "WTHelperGetProvCertFromChain", C.POINTER(_ProviderCert), C.c_void_p, W.DWORD)
    name = _bind(C.WinDLL("crypt32"), "CertGetNameStringW", W.DWORD, C.c_void_p,
                 W.DWORD, W.DWORD, C.c_char_p, W.LPWSTR, W.DWORD)
    policy = C.create_string_buffer(UUID("00aac56b-cd44-11d0-8cc2-00c04fc295ee").bytes_le)
    file = _File(C.sizeof(_File), str(image))
    # Generic Authenticode, no dialogs, file subject, verify, local cache only.
    data = _Trust(size=C.sizeof(_Trust), ui=2, choice=1, file=C.pointer(file), action=1, flags=0x1000)
    try:
        if verify(-1, policy, C.byref(data)) != 0 or not data.state:
            return None
        chain = provider(data.state)
        primary = chain and signer(chain, 0, False, 0)
        entry = primary and leaf(primary, 0)
        if not entry or not entry.contents.cert:
            return None
        result = []
        for oid in (b"2.5.4.10", b"2.5.4.5"):
            value = C.create_unicode_buffer(256)
            count = name(entry.contents.cert, 3, 0, oid, value, len(value))
            if not 1 < count < len(value):
                return None
            result.append(value.value)
        return tuple(result)
    finally:
        if data.state:
            data.action = 2  # WTD_STATEACTION_CLOSE also on failed verification
            verify(-1, policy, C.byref(data))


def _package_name(pid):
    kernel = C.WinDLL("kernel32")
    open_process = _bind(kernel, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
    package = _bind(kernel, "GetPackageFullName", W.LONG, W.HANDLE, C.POINTER(W.DWORD), W.LPWSTR)
    close = _bind(kernel, "CloseHandle", W.BOOL, W.HANDLE)
    process = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return ""
    try:
        name = C.create_unicode_buffer(256)
        size = W.DWORD(len(name))
        return name.value if package(process, C.byref(size), name) == 0 else ""
    finally:
        close(process)


def _file_field(image, field):
    version = C.WinDLL("version")
    size = _bind(version, "GetFileVersionInfoSizeW", W.DWORD, W.LPCWSTR, C.c_void_p)
    read = _bind(version, "GetFileVersionInfoW", W.BOOL, W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p)
    query = _bind(version, "VerQueryValueW", W.BOOL, C.c_void_p, W.LPCWSTR,
                  C.POINTER(C.c_void_p), C.POINTER(W.UINT))
    length = size(str(image), None)
    if not 0 < length <= 1024 * 1024:
        return ""
    info = C.create_string_buffer(length)
    ptr, count = C.c_void_p(), W.UINT()
    if (read(str(image), 0, length, info)
            and query(info, r"\VarFileInfo\Translation", C.byref(ptr), C.byref(count))
            and count.value >= 4 and ptr.value):
        lang, code = C.cast(ptr, C.POINTER(W.WORD))[:2]
        key = rf"\StringFileInfo\{lang:04x}{code:04x}\{field}"
        if query(info, key, C.byref(ptr), C.byref(count)) and ptr.value and 1 < count.value <= 128:
            return C.wstring_at(ptr, count.value - 1)
    return ""


def is_chatterfly_manager(image: Path) -> bool:
    """Check the registered launcher before asking Explorer to run it."""
    return (image.name.casefold() == "chatterflycommgr.exe"
            and image.is_absolute() and image.drive.endswith(":")
            and image.resolve(strict=True) == image
            and _publisher(image) == _TENCENT
            and _file_field(image, "OriginalFilename").casefold() == image.name.casefold())


def executable_version(image: Path) -> str:
    """Log a numeric file version only. Doubao's Chromium version can differ from its launcher."""
    try:
        value = _file_field(image, "FileVersion")
        if re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8}){2,3}", value):
            return value
    except (OSError, ValueError, AttributeError):
        pass
    return "unknown"


def recognized_installation(image: Path, pid: int, provider: str) -> bool:
    """The calling worker already matched the executable name and HWND owner."""
    try:
        if not image.is_absolute() or image.resolve(strict=True) != image:
            return False
        if provider == "codex_dictation":
            package = _package_name(pid)
            return (bool(re.fullmatch(r"OpenAI\.Codex_\d+(?:\.\d+){3}_(?:x64|arm64)__2p2nqsd0c76g0",
                                      package, re.I))
                    and image.parent.parent.name.casefold() == package.casefold()
                    and image.parent.name.casefold() == "app" and image.name.casefold() == "chatgpt.exe")
        if provider == "workbuddy":
            root = Path(os.environ["ProgramFiles"]) / "WorkBuddy" / "versions"
            if (image.parent.parent != root or image.name.casefold() != "workbuddy-app.exe"
                    or not re.fullmatch(r"\d+(?:\.\d+){2,3}", image.parent.name)):
                return False
            product = "WorkBuddy"
        elif provider == "doubao_chat":
            root = Path(os.environ["LOCALAPPDATA"]) / "Doubao" / "Application" / "app"
            if image != root / "Doubao.exe":
                return False
            product = "Doubao"
        else:
            return False
        return _publisher(image) == _PUBLISHERS[provider] and _file_field(image, "ProductName") == product
    except (OSError, AttributeError, KeyError, ValueError, RuntimeError):
        return False
