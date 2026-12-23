"""Signed build identities for existing voice integrations."""
from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import struct
import tempfile
import threading
from dataclasses import dataclass
from enum import Enum
from weakref import WeakValueDictionary

from . import application_update

class Scope(Enum):
    WETYPE_FINISH = "wetype-finish-v1"
    DOUBAO_IME = "doubao-ime-v1"
    SOGOU_SUBMIT = "sogou-submit-v1"

    @property
    def filename(self):
        return self.value + ".json"


MAX_BYTES = 64 * 1024
# X and Y of the release signing public key in big-endian order.
PUBLIC_POINT = bytes.fromhex(
    "714d64a0a2ac1407e5d69efff9d5ef8bd431431b0188b297d02a0083c66ec2ce"
    "dbf1220a8088c76650b181ce3ab19691d43eda8bdc5c06606a27d67ee8506bff")
_HASH = re.compile("[0-9a-f]{64}")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Catalog:
    revision: int = 0
    active: frozenset[str] = frozenset()
    withdrawn: frozenset[str] = frozenset()

    def build_state(self, digest: str, *, built_in: bool) -> str:
        """Use the same precedence in the settings note and the voice workers."""
        if digest in self.withdrawn:
            return "withdrawn"
        return "matched" if built_in or digest in self.active else "unverified"


EMPTY = Catalog()


def _verify(payload, signature):
    # BCryptVerifySignature uses raw r || s with ECDSA P-256.
    from ctypes import c_long, c_ulong, c_void_p, c_wchar_p, POINTER, byref
    api = ctypes.WinDLL("bcrypt")
    def function(name, *types):
        fn = getattr(api, name)
        fn.restype, fn.argtypes = c_long, types
        return fn
    open_provider = function("BCryptOpenAlgorithmProvider", POINTER(c_void_p), c_wchar_p, c_wchar_p, c_ulong)
    import_key = function("BCryptImportKeyPair", c_void_p, c_void_p, c_wchar_p, POINTER(c_void_p),
                          c_void_p, c_ulong, c_ulong)
    verify = function("BCryptVerifySignature", c_void_p, c_void_p, c_void_p, c_ulong,
                      c_void_p, c_ulong, c_ulong)
    destroy = function("BCryptDestroyKey", c_void_p)
    close = function("BCryptCloseAlgorithmProvider", c_void_p, c_ulong)
    provider, key = c_void_p(), c_void_p()
    blob = struct.pack("<II", 0x31534345, 32) + PUBLIC_POINT  # BCRYPT_ECDSA_PUBLIC_P256_MAGIC
    if open_provider(byref(provider), "ECDSA_P256", None, 0):
        raise ValueError("signature_provider")
    try:
        if import_key(provider, None, "ECCPUBLICBLOB", byref(key), blob, len(blob), 0):
            raise ValueError("signature_key")
        digest = hashlib.sha256(payload).digest()
        return verify(key, None, digest, len(digest), signature, len(signature), 0) == 0
    finally:
        if key.value:
            destroy(key)
        close(provider, 0)


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate_field")
    return obj


def _hashes(items):
    if not isinstance(items, list) or any(not isinstance(h, str) or not _HASH.fullmatch(h) for h in items):
        raise ValueError("invalid_builds")
    result = frozenset(items)
    if len(result) != len(items):
        raise ValueError("duplicate_build")
    return result


def decode(raw, scope=Scope.WETYPE_FINISH):
    if len(raw) > MAX_BYTES:
        raise ValueError("catalog_size")
    try:
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        if not isinstance(envelope, dict) or envelope.keys() != {"payload", "signature"}:
            raise ValueError("catalog_envelope")
        payload = base64.b64decode(envelope["payload"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        if len(signature) != 64 or not _verify(payload, signature):
            raise ValueError("catalog_signature")
        data = json.loads(payload.decode("utf-8"), object_pairs_hook=_object)
        fields = {"schema", "revision", "active", "withdrawn"}
        if scope is not Scope.WETYPE_FINISH:
            fields.add("scope")
        if not isinstance(data, dict) or data.keys() != fields:
            raise ValueError("catalog_fields")
        if scope is not Scope.WETYPE_FINISH and data["scope"] != scope.value:
            raise ValueError("catalog_scope")
        revision = data["revision"]
        if (type(data["schema"]) is not int or data["schema"] != 1 or type(revision) is not int
                or not 1 <= revision <= 2**31 - 1):
            raise ValueError("catalog_version")
        active, withdrawn = _hashes(data["active"]), _hashes(data["withdrawn"])
        if active & withdrawn:
            raise ValueError("conflicting_build")
        return Catalog(revision, active, withdrawn)
    except (TypeError, binascii.Error, RecursionError) as exc:
        raise ValueError("catalog_encoding") from exc


class Store:
    def __init__(self, root, scope=Scope.WETYPE_FINISH):
        self.scope = scope
        self.path = Path(root) / "updates" / scope.filename
        self._updating = threading.Lock()
        self.current = self._read_local()

    def _read_local(self):
        return _read_local(self.path, self.scope)

    def _install(self, new, raw, cancel_event):
        import msvcrt
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Two Windows sessions can share the same user's cache. Recheck the
        # durable revision under a file lock before changing it. Close unlocks.
        with self.path.with_suffix(".lock").open("a+b") as guard:
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            disk = self._read_local()
            if disk.revision > self.current.revision:
                self.current = disk
            old = self.current
            if new.revision <= old.revision:
                return
            if (old.active | old.withdrawn) - (new.active | new.withdrawn):
                raise ValueError("missing_previous_build")
            temp = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=self.path.parent, prefix=f".{self.scope.value}-", delete=False
                ) as dest:
                    temp = Path(dest.name)
                    dest.write(raw)
                    dest.flush()
                    os.fsync(dest.fileno())
                if cancel_event.is_set():
                    return
                os.replace(temp, self.path)
                self.current = new
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
        _LOG.info("Voice compatibility catalog applied scope=%s revision=%s", self.scope.value, new.revision)

    def refresh(self, cancel_event) -> str | None:
        """Keep the last good catalog and report a network error to the batch caller."""
        if cancel_event.is_set() or not self._updating.acquire(blocking=False):
            return
        try:
            raw = application_update.fetch_compatibility_catalog(self.scope.filename, MAX_BYTES, cancel_event)
            if cancel_event.is_set():
                return
            new = decode(raw, self.scope)
            self._install(new, raw, cancel_event)
        except application_update.ApplicationUpdateError as exc:
            _LOG.debug("Voice compatibility catalog deferred scope=%s reason=%s", self.scope.value, exc.code)
            return exc.code
        except (ValueError, OSError) as exc:
            _LOG.warning("Voice compatibility catalog rejected scope=%s error_type=%s",
                         self.scope.value, type(exc).__name__)
        finally:
            self._updating.release()


_stores = WeakValueDictionary()
_store_lock = threading.Lock()


def _read_local(path, scope):
    try:
        with path.open("rb") as source:
            return decode(source.read(MAX_BYTES + 1), scope)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        _LOG.warning("Voice compatibility catalog: local_copy_invalid scope=%s", scope.value)
    return EMPTY


def store_for(root: Path, scope=Scope.WETYPE_FINISH):
    key = Path(root), scope
    with _store_lock:
        store = _stores.get(key)
    if store is not None:
        return store
    loaded = Store(root, scope)
    with _store_lock:
        return _stores.setdefault(key, loaded)


def snapshot_for(root: Path, scope=Scope.WETYPE_FINISH):
    """Return the desktop snapshot or verify the saved copy in a helper process."""
    key = Path(root), scope
    with _store_lock:
        store = _stores.get(key)
    return store.current if store is not None else _read_local(key[0] / "updates" / scope.filename, scope)
