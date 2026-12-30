"""CPU-only transcribe.cpp v0.6.0 binding, imported on first local recording."""
from __future__ import annotations

import array
import ctypes as c
import os
from pathlib import Path

from . import local_voice_assets as assets

# Public transcribe.h layouts. Reject a different ABI before allowing native writes.
_P, _I, _U, _S, _B = c.c_void_p, c.c_int, c.c_uint64, c.c_char_p, c.c_bool


class _Init(c.Structure):
    _fields_ = [("size", _U), ("directory", _S), ("mask", c.c_uint32)]


class _Load(c.Structure):
    _fields_ = [("size", _U), ("backend", _I), ("device", _P), ("no_mmap", _B), ("metadata", _B)]


class _Session(c.Structure):
    _fields_ = [("size", _U), ("threads", _I), ("kv_type", _I), ("context", _I)]


class _Run(c.Structure):
    _fields_ = [
        ("size", _U), ("task", _I), ("timestamps", _I), ("pnc", _I), ("itn", _I),
        ("diarize", _I), ("language", _S), ("target", _S), ("special", _B),
        ("family", _P), ("drafts", _I), ("vocabulary", _P), ("count", _I),
        ("prompt", _S), ("prefix", _S), ("style", _I),
    ]


def _check(code):
    if code:
        raise RuntimeError(f"transcribe status {code}")


class Engine:
    def __init__(self, root: Path, variant=assets.DEFAULT):
        base = assets.verify(root, variant)
        directory = (base / assets.RUNTIME).resolve(strict=True)
        self.model, self.session = _P(), _P()
        with os.add_dll_directory(str(directory)):
            self.lib = c.CDLL(str(directory / "transcribe.dll"))
            if self._fn("version", _S)() != b"0.6.0":
                raise RuntimeError("unexpected transcribe version")
            init = self._params(15, _Init, "backend_init")
            init.directory = str(directory).encode()
            init.mask = 1  # TRANSCRIBE_BACKEND_MASK_CPU
            _check(self._fn("init_backends_ex", _I, _P)(c.byref(init)))
        load = self._params(0, _Load, "model_load")
        load.backend = 1  # TRANSCRIBE_BACKEND_CPU
        session = self._params(1, _Session, "session")
        session.threads = min(6, os.cpu_count() or 1)
        session.context = 2048
        self.params = self._params(2, _Run, "run")
        try:
            _check(self._fn("model_load_file", _I, _S, _P, _P)(
                str(base / assets.MODELS[variant].name).encode(), c.byref(load), c.byref(self.model)))
            _check(self._fn("session_init", _I, _P, _P, _P)(
                self.model, c.byref(session), c.byref(self.session)))
        except Exception:
            self.close()
            raise

    def _fn(self, name, result, *args):
        f = getattr(self.lib, "transcribe_" + name)
        f.restype, f.argtypes = result, args
        return f

    def _params(self, index, layout, name):
        if self._fn("abi_struct_size", c.c_size_t, _I)(index) != c.sizeof(layout):
            raise RuntimeError("incompatible transcribe ABI")
        params = layout()
        self._fn(name + "_params_init", None, _P)(c.byref(params))
        return params

    def close(self):
        if self.session:
            self._fn("session_free", None, _P)(self.session)
            self.session = _P()
        if self.model:
            self._fn("model_free", None, _P)(self.model)
            self.model = _P()

    def recognize(self, pcm):
        floats = array.array("f", (v / 32768.0 for v in pcm))
        samples = (c.c_float * len(floats)).from_buffer(floats)
        _check(self._fn("run", _I, _P, _P, _I, _P)(
            self.session, samples, len(samples), c.byref(self.params)))
        return (self._fn("full_text", _S, _P)(self.session) or b"").decode("utf-8").strip()
