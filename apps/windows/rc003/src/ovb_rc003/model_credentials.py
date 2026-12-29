"""Protect each API credential for the current Windows user and exact endpoint."""
from __future__ import annotations

import base64
import ctypes as c
import os


class _Blob(c.Structure):
    _fields_ = [("size", c.c_uint32), ("data", c.c_void_p)]


def _blob(data):
    return _Blob(len(data), c.cast(c.create_string_buffer(data), c.c_void_p))


def _crypt(data: bytes, binding: str, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise OSError("Windows account protection unavailable")
    library = c.WinDLL("crypt32", use_last_error=True)
    call = library.CryptUnprotectData if decrypt else library.CryptProtectData
    blob = c.POINTER(_Blob)
    call.argtypes = [blob, c.c_void_p, blob, c.c_void_p, c.c_void_p, c.c_uint32, blob]
    call.restype = c.c_int
    free = c.WinDLL("kernel32").LocalFree
    free.argtypes = [c.c_void_p]
    free.restype = c.c_void_p
    source, salt, target = _blob(data), _blob(("RemoteMic/" + binding).encode()), _Blob()
    if not call(c.byref(source), None, c.byref(salt), None, None, 1, c.byref(target)):
        raise OSError("Windows account protection failed")
    try:
        return c.string_at(target.data, target.size)
    finally:
        c.memset(target.data, 0, target.size)
        free(target.data)


def protect(key, binding):
    key = key.strip()
    if not key or not key.isascii() or not all(32 < ord(ch) < 127 for ch in key):
        raise ValueError("invalid key")
    return base64.b64encode(_crypt(key.encode(), binding, decrypt=False)).decode("ascii")


def restore(secret, binding):
    return _crypt(base64.b64decode(secret, validate=True), binding, decrypt=True).decode("ascii")
