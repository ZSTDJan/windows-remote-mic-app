"""Pinned, optional CPU transcription files. Downloads only on an explicit UI action."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import threading
import time
from typing import NamedTuple

from .model_voice import DEFAULT

MODEL = "Qwen3-ASR-0.6B-Q8_0.gguf"
MODEL_SIZE = 850_423_456
MODEL_SHA = "f081b2d5e23bd669d92cc331d722a8a0681943b8e6f34b48996fd5c319b5acd8"
MODEL_URLS = (
    "https://modelscope.cn/models/aawdawd/Qwen3-ASR-0.6B-gguf/resolve/2d7d385ea3ec476db0f8c2590ef5be309c7c16b8/Qwen3-ASR-0.6B-Q8_0.gguf",
    "https://huggingface.co/handy-computer/Qwen3-ASR-0.6B-gguf/resolve/7e7c69a577fa2725dfedbe34b5e999336e30a19b/Qwen3-ASR-0.6B-Q8_0.gguf",
    "https://modelscope.cn/models/xiemom/Qwen3-ASR-0.6B-gguf/resolve/e550c73aa38bde653be4c18297a1e849c8110be9/Qwen3-ASR-0.6B-Q8_0.gguf",
    "https://github.com/samoylenkodmitry/cranslate-models/releases/download/models-v2/qwen3-asr-0.6b-Q8_0.gguf",
)


class Model(NamedTuple):
    name: str
    size: int
    digest: str
    urls: tuple[str, ...]


# Keep the original component directory and DLLs, including resumable partials.
MODELS = {
    DEFAULT: Model(MODEL, MODEL_SIZE, MODEL_SHA, MODEL_URLS),
    "qwen17": Model("Qwen3-ASR-1.7B-Q8_0.gguf", 2_185_030_624,
                    "9a0d81792dfea2d5f278b8a63deb3ea6e02139ce42c2301f32ea19c4f77526b7",
                    ("https://huggingface.co/handy-computer/Qwen3-ASR-1.7B-gguf/resolve/"
                     "0e0a596e3959c3f3f2ab7d443a5b6f0f4a4bba6f/Qwen3-ASR-1.7B-Q8_0.gguf",)),
    "sense": Model("SenseVoiceSmall-Q8_0.gguf", 252_684_608,
                   "6c759ee4c9748c9b3f7a5a60ca74f0f7e685fb9d45d1378fce7cfd62f59adf29",
                   ("https://huggingface.co/handy-computer/SenseVoiceSmall-gguf/resolve/"
                    "ff8f085a8fa2e5ccae0e849ef19ebc6dc18e608b/SenseVoiceSmall-Q8_0.gguf",)),
}

RUNTIME = "transcribe-native-windows-x86_64-cpu-vulkan"
_ARCHIVE = "transcribe-native-0.6.0-windows-x86_64-cpu-vulkan.tar.gz"
RUNTIME_URLS = (
    "https://downloads.sourceforge.net/project/transcribe-cpp.mirror/v0.6.0/" + _ARCHIVE,
    "https://github.com/handy-computer/transcribe.cpp/releases/download/v0.6.0/" + _ARCHIVE,
)
_ARCHIVE_PART = "transcribe-0.6.0.tar.gz.part"
_STALL_SECONDS = 30
_SPEED_WINDOW = 120
_MIN_SPEED = 256 * 1024
_DOWNLOAD_DOMAINS = ("modelscope.cn", "huggingface.co", "hf.co", "sourceforge.net",
                     "github.com", "release-assets.githubusercontent.com")
_RUNTIME_SHA = "d30604227513b5b6545544940806379b5d4e2349efd47265d4db6611cdab453f"
_RUNTIME_SIZE = 18_044_508
# v0.6.0 Windows x64 release. Only extract CPU backends and their notices.
_FILES = {
    "contract.json": (125, "659cb55b27f41e0a29821c6bc389139da5c2a9c7fa15a8211b59383cfb93b985"),
    "ggml-base.dll": (712192, "1b654f23ed4e0a931966564eae842cbc592baa99ff186abf3c1f79faa472ba9c"),
    "ggml-cpu-alderlake.dll": (1114624, "7f403f19221aec401ac729d56b92a2e81ed349dc5cd85e155dd07b1fe5f7f269"),
    "ggml-cpu-cannonlake.dll": (1232896, "9213efa90456d00d7b638a19809ced43f1a0b3e2de76170a7483336e925e18d5"),
    "ggml-cpu-cascadelake.dll": (1235456, "fe92aafc4d3070afcb7e3880fafa746e8e2bbd309daddf27ae35e379b3feefc1"),
    "ggml-cpu-haswell.dll": (1116160, "45b56ae5547a86bb27ac4298fae6cb1a9444be6975fe99198192636b0ecd201e"),
    "ggml-cpu-icelake.dll": (1235456, "1c085e030e136b525521b595f98219a2704f9e93526b67de673016e2d40ae3ba"),
    "ggml-cpu-sandybridge.dll": (1094144, "5e9f9f9245db70a63aaf5fdfa7459ea66d46f7bb23083b871484e2fcdbe15858"),
    "ggml-cpu-skylakex.dll": (1232896, "f3742dd33d3546df7d54bf19202190dbf38d8269646bc0e840d7b655f5781cf8"),
    "ggml-cpu-sse42.dll": (861184, "db4ff45b3fd9fa8b8f371760cdb98aed53a3141c77e7b53b1938239979061a81"),
    "ggml-cpu-x64.dll": (862208, "c636957d6b10291e8af897e33328534d5ae39fef4abbf5629da22143aa8de3eb"),
    "ggml.dll": (61440, "c2e0953c4ec01f71a0dfb991382d8c2d240a63ade24ec390d36dfb3319fe495a"),
    "transcribe.dll": (2636288, "5b6e946a852b995b1e2454c105bc418a5af30628e203d83e57ab4e6a55b852e7"),
    "licenses/LICENSE": (1104, "acef7d1711847656cdeb0007784dbe19bd7fd069767b0b38bd62714c6a8f3159"),
    "licenses/ggml/LICENSE": (1099, "bcd8ec749126d45cb06737d0690295d73df4b6e7e194205bcf91190368f27285"),
    "licenses/src/third_party/miniz/LICENSE": (1184, "0115478d567121238cf6cc1c0c361926cf07a49d9e4c9e66da97fac6a01646b3"),
    "licenses/src/third_party/silero_vad/LICENSE": (1095, "9cb98d261a9f2dfd347ee43b314343c68fe063ecc7f31514e24b248b1be727c6"),
}
_INSTALL_LOCK = threading.Lock()


def folder(root: Path) -> Path:
    return Path(root) / "local-asr" / "qwen3-0.6b-q8"


class ComponentBusy(RuntimeError):
    pass


class ComponentChanged(RuntimeError):
    pass


class ComponentFile(NamedTuple):
    path: Path
    device: int
    index: int
    modified: int
    size: int


def _real_directory(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError("unsafe component directory")
    return True


def _checked_folder(root):
    base = folder(root)
    return all(_real_directory(p) for p in (Path(root).parent, Path(root), base.parent, base))


def open_folder(root):
    if not _checked_folder(root):
        raise FileNotFoundError("component folder missing")
    os.startfile(str(folder(root)))


def _file_record(root, path):
    # Only descend through real directories, including the nested licence paths.
    return record_under(folder(root), path)


def record_under(base, path):
    relative = path.relative_to(base)
    if ".." in relative.parts:
        raise ValueError("outside component folder")
    parent = base
    for part in relative.parts[:-1]:
        parent = parent / part
        if not _real_directory(parent):
            return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError("unsafe component file")
    return ComponentFile(path, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def group_files(root):
    """All three recognizers share one runtime, including unfinished downloads."""
    if not _checked_folder(root):
        return ()
    base = folder(root)
    paths = [base / _ARCHIVE_PART]
    for spec in MODELS.values():
        paths.extend((base / spec.name, base / (spec.name + ".part")))
    for name in _FILES:
        paths.extend((base / RUNTIME / name, base / RUNTIME / (name + ".part")))
    return tuple(record for path in paths if (record := _file_record(root, path)) is not None)


def component_files(root, variant=DEFAULT):
    """Snapshot only this model's installed files and resumable downloads."""
    if not _checked_folder(root):
        return ()
    base = folder(root)
    model = MODELS[variant].name
    paths = [base / model, base / (model + ".part")]
    shared = any(_file_record(root, base / (other.name + suffix))
                 for key, other in MODELS.items() if key != variant for suffix in ("", ".part"))
    if not shared:
        return group_files(root)
    return tuple(record for path in paths if (record := _file_record(root, path)) is not None)


def _pending_name(name, record):
    return f"{name}.{record.device:x}-{record.index:x}-{record.modified:x}"


def _prune_empty(root, paths, *, base=None):
    base = base or folder(root)
    # Only try parents of the files just removed, never the profile itself.
    directories = set()
    for path in paths:
        for directory in path.parents:
            if directory == Path(root):
                break
            directories.add(directory)
    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        try:
            if (directory.is_relative_to(base.parent)
                    and directory.resolve(strict=True) == directory.absolute()
                    and _real_directory(directory)):
                directory.rmdir()
        except OSError:
            pass  # Not empty, or a path changed. Never descend or force a cleanup.


def _defer_loaded_library(root, record):
    # A mapped Windows DLL may be renamed but not unlinked until process exit.
    # Move the exact verified file away from any subsequent installation.
    base = folder(root)
    name = record.path.name
    if (os.name != "nt" or record.path.parent != base / RUNTIME or not name.endswith(".dll")
            or name not in _FILES or not _matches(record.path, *_FILES[name])):
        return False
    pending = base / ".pending-removal"
    pending.mkdir(exist_ok=True)
    if (not _checked_folder(root) or not _real_directory(pending)
            or _file_record(root, record.path) != record):
        raise ComponentChanged
    # On Windows rename refuses to replace an existing destination.
    record.path.rename(pending / _pending_name(name, record))
    return True


def cleanup_pending(root):
    """Retry only DLLs explicitly removed earlier. Never touch the live runtime."""
    pending = folder(root) / ".pending-removal"
    if not _INSTALL_LOCK.acquire(blocking=False):
        return
    try:
        if not _checked_folder(root) or not _real_directory(pending):
            return
        removed = []
        for path in pending.iterdir():
            name = path.name.rpartition(".")[0]
            if name not in _FILES or not name.endswith(".dll"):
                continue
            try:
                record = _file_record(root, path)
                if (record and path.name == _pending_name(name, record)
                        and _matches(path, *_FILES[name]) and _checked_folder(root)
                        and _file_record(root, path) == record):
                    path.unlink()
                    removed.append(path)
            except OSError:
                continue
        _prune_empty(root, removed)
    except OSError:
        # In-use, unexpected or inaccessible files stay put. Never block launch.
        pass
    finally:
        _INSTALL_LOCK.release()


def remove(root, expected, variant=DEFAULT):
    """Never accept deletion paths from the UI or recursively delete a directory."""
    if not _INSTALL_LOCK.acquire(blocking=False):
        raise ComponentBusy
    try:
        files = component_files(root, variant)
        if not files or files != expected:
            raise ComponentChanged
        deferred = False
        for record in files:
            if not _checked_folder(root) or _file_record(root, record.path) != record:
                raise ComponentChanged
            try:
                record.path.unlink()
            except PermissionError:
                if not _defer_loaded_library(root, record):
                    raise
                deferred = True
        _prune_empty(root, (record.path for record in files))
        return deferred
    finally:
        _INSTALL_LOCK.release()


def _regular(path, size):
    try:
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_size == size
                and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return False


def _paths_safe(base):
    return not any(p.is_symlink() or p.is_junction() for p in (base.parent, base, base / RUNTIME))


def _partial_size(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError("unsafe partial file")
    return info.st_size


def has_download_progress(root, variant=DEFAULT):
    model = MODELS[variant]
    base = folder(root)
    try:
        return _paths_safe(base) and (
            _regular(base / model.name, model.size)
            or 0 < _partial_size(base / (model.name + ".part")) <= model.size
            or 0 < _partial_size(base / _ARCHIVE_PART) <= _RUNTIME_SIZE
        )
    except OSError:
        return False


def ready(root, variant=DEFAULT):
    """Cheap presence check. Always verify the actual bytes before loading."""
    base = folder(root)
    model = MODELS[variant]
    return (_paths_safe(base) and _regular(base / model.name, model.size)
            and all(_regular(base / RUNTIME / name, size) for name, (size, _) in _FILES.items()))


def _matches(path, size, digest):
    if not _regular(path, size):
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def verify(root, variant=DEFAULT):
    model = MODELS[variant]
    base = folder(root)
    runtime = base / RUNTIME
    if (not ready(root, variant) or not _matches(base / model.name, model.size, model.digest)
            or any(not _matches(runtime / name, n, sha) for name, (n, sha) in _FILES.items())
            or any(p.name not in _FILES and p.name != "licenses" for p in runtime.iterdir())):
        raise ValueError("local voice component verification failed")
    return base


class Cancelled(Exception):
    pass


def _check(cancel):
    if cancel.is_set():
        raise Cancelled()


class _SourceError(Exception):
    """Only remote failures should trigger another network request."""


class _RangeUnsupported(_SourceError):
    pass


def _trusted_redirect(url):
    from urllib.parse import urlsplit

    target = urlsplit(url)
    host = target.hostname or ""
    return (target.scheme == "https" and target.username is None and target.port in (None, 443)
            and any(host == domain or host.endswith("." + domain) for domain in _DOWNLOAD_DOMAINS))


def _remote_chunks(opener, url, start, size, cancel, *, allow_slow):
    import http.client
    import urllib.error
    import urllib.request

    headers = {"User-Agent": "RemoteMic/1.0", "Accept-Encoding": "identity"}
    if start:
        headers["Range"] = f"bytes={start}-"
    request = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(request, timeout=_STALL_SECONDS) as response:
            _check(cancel)
            if response.status == 200 and start:
                raise _RangeUnsupported()
            if response.status == 206:
                if response.headers.get("Content-Range") != f"bytes {start}-{size - 1}/{size}":
                    raise _SourceError("unexpected component range")
            elif response.status != 200 or response.headers.get("Content-Range"):
                raise _SourceError("unexpected component response")
            if (int(response.headers.get("Content-Length", size - start)) != size - start
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise _SourceError("unexpected component length or encoding")
            received = window_start = start
            since = time.monotonic()
            while received < size:
                _check(cancel)
                # One socket read per iteration, even if the server trickles bytes.
                chunk = response.read1(min(128 * 1024, size - received))
                _check(cancel)
                if not chunk:
                    raise _SourceError("incomplete component")
                received += len(chunk)
                yield chunk
                now = time.monotonic()
                if not allow_slow and received < size and now - since >= _SPEED_WINDOW:
                    if received - window_start < _MIN_SPEED * (now - since):
                        raise _SourceError("slow component source")
                    since, window_start = now, received
    except urllib.error.HTTPError as exc:
        exc.close()
        if start and exc.code == 416:
            raise _RangeUnsupported() from exc
        raise _SourceError("component HTTP error") from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise _SourceError("component connection failed") from exc


def _fetch_part(opener, url, part, size, digest, cancel, progress, *, allow_slow, restart=False):
    from contextlib import closing
    from itertools import chain

    _check(cancel)
    offset = _partial_size(part)
    if offset >= size:
        valid = _matches(part, size, digest)
        _check(cancel)
        if valid:
            progress(size)
            return
        part.unlink()
        offset = 0
    progress(offset)
    # Only replay a full response after all resumable sources fail. Keep the
    # existing prefix on disk even if the replay is interrupted before it.
    skip = offset if restart else 0
    chunks = _remote_chunks(opener, url, offset - skip, size, cancel, allow_slow=allow_slow)
    with closing(chunks):
        first = next(chunks)
        with part.open("ab") as out:
            opened = os.fstat(out.fileno())
            if (_partial_size(part) != offset or opened.st_nlink != 1
                    or not os.path.samestat(opened, part.lstat())):
                raise OSError("partial file changed")
            for chunk in chain((first,), chunks):
                if skip:
                    discard = min(skip, len(chunk))
                    skip -= discard
                    chunk = chunk[discard:]
                    if not chunk:
                        continue
                out.write(chunk)
                offset += len(chunk)
                progress(offset)
    _check(cancel)
    valid = _matches(part, size, digest)
    _check(cancel)
    if not valid:
        part.unlink()
        raise _SourceError("component checksum mismatch")


def _download(urls, part, size, digest, cancel, progress, *, attempts=2):
    import urllib.request

    class SecureRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not _trusted_redirect(newurl):
                raise _SourceError("untrusted component redirect")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(SecureRedirect)
    sources = tuple(dict.fromkeys(urls))
    full_only = []
    for attempt in range(attempts):
        # Give a slow but working connection a chance on the second pass.
        for url in sources:
            if url in full_only:
                continue
            try:
                _fetch_part(opener, url, part, size, digest, cancel, progress,
                            allow_slow=attempt > 0)
                return
            except _RangeUnsupported:
                full_only.append(url)
            except _SourceError:
                pass
            _check(cancel)
    for url in full_only:
        try:
            _fetch_part(opener, url, part, size, digest, cancel, progress,
                        allow_slow=True, restart=True)
            return
        except _SourceError:
            _check(cancel)
    raise OSError("component download failed")


def install(root, cancel, progress, variant=DEFAULT):
    """Keep resumable partials, publish only verified files, never run an installer."""
    import tarfile
    if not _INSTALL_LOCK.acquire(blocking=False):
        raise RuntimeError("component installation busy")
    try:
        _check(cancel)
        base = folder(root)
        if not _paths_safe(base):
            raise OSError("invalid component folder")
        base.mkdir(parents=True, exist_ok=True)
        spec = MODELS[variant]
        model = base / spec.name
        total = spec.size + _RUNTIME_SIZE
        if not _matches(model, spec.size, spec.digest):
            part = base / (spec.name + ".part")
            _download(spec.urls, part, spec.size, spec.digest, cancel,
                      lambda n: progress(n * 100 // total))
            _check(cancel)
            os.replace(part, model)
        _check(cancel)
        if not ready(root, variant) or any(not _matches(base / RUNTIME / name, n, sha)
                                  for name, (n, sha) in _FILES.items()):
            archive = base / _ARCHIVE_PART
            _download(RUNTIME_URLS, archive, _RUNTIME_SIZE, _RUNTIME_SHA, cancel,
                      lambda n: progress((spec.size + n) * 100 // total))
            _check(cancel)
            with tarfile.open(archive, "r:gz") as bundle:
                for name, (size, sha) in _FILES.items():
                    _check(cancel)
                    path = base / RUNTIME / name
                    if any(p.is_symlink() or p.is_junction() for p in path.parents if p.is_relative_to(base)):
                        raise OSError("invalid component path")
                    member = bundle.getmember(f"{RUNTIME}/{name}")
                    if not member.isfile() or member.size != size:
                        raise ValueError("bad package member")
                    data = bundle.extractfile(member).read(size)
                    if hashlib.sha256(data).hexdigest() != sha:
                        raise ValueError("bad runtime file")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary = path.with_suffix(path.suffix + ".part")
                    if temporary.is_symlink() or temporary.is_junction():
                        raise OSError("bad temporary file")
                    temporary.unlink(missing_ok=True)
                    with temporary.open("xb") as output:
                        output.write(data)
                    os.replace(temporary, path)
            archive.unlink()
        _check(cancel)
        verify(root, variant)
    finally:
        _INSTALL_LOCK.release()
