"""Optional Windows CPU polish package, separate from the recognition DLLs."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import threading

from . import local_voice_assets as assets
from .model_voice import LOCAL_POLISH

MODEL = assets.Model(
    "Qwen3.5-2B-Q4_K_M.gguf", 1_280_835_840,
    "aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223",
    ("https://modelscope.cn/models/unsloth/Qwen3.5-2B-GGUF/resolve/master/Qwen3.5-2B-Q4_K_M.gguf",
     "https://huggingface.co/unsloth/Qwen3.5-2B-GGUF/resolve/"
     "f6d5376be1edb4d416d56da11e5397a961aca8ae/Qwen3.5-2B-Q4_K_M.gguf"),
)
PACKAGE = assets.Model(
    "llama-b13368-bin-win-cpu-x64.zip", 27_446_602,
    "6ddc1b22f4d41c191097cb1474e6ccc64d76f006c2b178cb04c61e64cddc103f",
    ("https://github.com/ggml-org/llama.cpp/releases/download/b13368/llama-b13368-bin-win-cpu-x64.zip",),
)
RUNTIME = "llama-b13368"
# Only the CPU server, dependencies and notice from the pinned Windows archive.
_FILES = {
    "ggml-base.dll": (889344, "71ece3f497486a5cd3c08893039b0ae44a8eae3833c157b7ef55e475ba3892c1"),
    "ggml-cpu-alderlake.dll": (1544192, "3bcf7f7d7f01101e189cbb5758fc33ac9e0f3241d6f9134c1ee792b47077cf90"),
    "ggml-cpu-cannonlake.dll": (1781760, "f9fb5c4033e0655cf11586cba2d3d0100592260e96fcb7351b20ac14fa837537"),
    "ggml-cpu-cascadelake.dll": (1751552, "cbf18d2dd1f2a394c1351ae9ecaeb2b0ccf62592c7120d94b697acd9104b5c64"),
    "ggml-cpu-cooperlake.dll": (1760256, "f8e5d7440010aa6ebe6d0d0fcee4e3c0b53d6c395ce1c6c25227fff769a893fd"),
    "ggml-cpu-haswell.dll": (1551872, "f172cffa8600ade4d46d8c0ea403c5f3159b48d589202cfb058a6befd2355c77"),
    "ggml-cpu-icelake.dll": (1760256, "cdad66b5ed5ad8ad16e63f5a77eda192029dac2b1e9808e0810aba174531aadb"),
    "ggml-cpu-ivybridge.dll": (1418240, "2192762a2ddf644c67635d2916422be1488a19d84e6de20bc9b142e59d3aeb90"),
    "ggml-cpu-piledriver.dll": (1413120, "10c72c810179201b4a6f801a37593f724580f833cde7be6c827bd50df1edb479"),
    "ggml-cpu-sandybridge.dll": (1390080, "7fd77da17d81509ede9978177f95d8590e3157bb9d2fb00ae7f71b38a3614ec0"),
    "ggml-cpu-sapphirerapids.dll": (2038784, "0c736ece3cd7d1c9b53d41a0caa2d8beee5d6ab927582585e3439f1a5caa6c3c"),
    "ggml-cpu-skylakex.dll": (1773056, "d71160cdb034b017c238b352cbbbbe6750d7a9358245183e608ff55df2c843e5"),
    "ggml-cpu-sse42.dll": (1012736, "4b80a936290ef3a493569c122ae7b0751cb56fd721640c9d70592a9f83a771d8"),
    "ggml-cpu-x64.dll": (1000448, "d23cd00a3fe8eed14f99b91a73187f2d1e900d0ddfb8673780159d14e223d416"),
    "ggml-cpu-zen4.dll": (1769472, "e72f464e72aa0f2ceb876bbc33efab741e7de67a62c02fb94160cac5653f5eaf"),
    "ggml.dll": (78848, "7e929a23a5c800668d81862aad853286cf23c828651bf8adfef38567c85fd3d7"),
    "libomp.dll": (856064, "1e4222f195d84e7355109d778e751dfe3c085e42c947f7fe3d7853181329dd40"),
    "LICENSE-LLVM-OpenMP": (19741, "fdad1758a9e1f9d5a81e18879b3406772115edc92c24bfa36b70c654f325e8e4"),
    "llama-common.dll": (8876032, "953a9c36db72f4edc162a728ef9cb9b02da7d85bbb0d1b0eaeb031a552361ebb"),
    "llama-server-impl.dll": (10365440, "31923b72b5b436294df62dc2804ece4bbffc30228166bc0cad6b9e3f63b6703c"),
    "llama-server.exe": (10240, "489ac235aecb3e3778bc2d42dec27d9eb06079cffbd9471a3d20dc97dd68fae2"),
    "llama.dll": (4456960, "626c7a7d36af55e49eafafa7027006d3acce3514330be559d9c49376d7251d8e"),
    "mtmd.dll": (3492352, "987ae9aba8773228d4c0043a60f0ffff833693fc9e2c0fd6268f4f2058119ca2"),
}
_LOCK = threading.Lock()
_verified_model = None


def folder(root):
    return Path(root) / "local-polish" / "qwen3.5-2b-q4_k_m"


def _exists(root):
    base = folder(root)
    return all(assets._real_directory(p) for p in (Path(root).parent, Path(root), base.parent, base))


def open_folder(root):
    if not _exists(root):
        raise FileNotFoundError
    os.startfile(str(folder(root)))


def component_files(root, variant=LOCAL_POLISH):
    if variant != LOCAL_POLISH or not _exists(root):
        return ()
    base = folder(root)
    paths = [base / MODEL.name, base / (MODEL.name + ".part"), base / (PACKAGE.name + ".part")]
    for name in _FILES:
        paths.extend((base / RUNTIME / name, base / RUNTIME / (name + ".part")))
    return tuple(r for p in paths if (r := assets.record_under(base, p)) is not None)


def ready(root, variant=LOCAL_POLISH):
    try:
        if variant != LOCAL_POLISH or not _exists(root):
            return False
        base = folder(root)
        runtime = base / RUNTIME
        return (assets._real_directory(runtime) and assets._regular(base / MODEL.name, MODEL.size)
                and all(assets._regular(runtime / name, size) for name, (size, _) in _FILES.items())
                and all(p.name in _FILES for p in runtime.iterdir()))
    except OSError:
        return False


def has_download_progress(root, variant=LOCAL_POLISH):
    try:
        return any(r.size for r in component_files(root, variant))
    except OSError:
        return False


def _runtime_valid(base):
    return (assets._real_directory(base / RUNTIME)
            and all(assets.record_under(base, base / RUNTIME / name)
                    and assets._matches(base / RUNTIME / name, size, sha)
                    for name, (size, sha) in _FILES.items()))


def verify(root):
    # The large model is verified once per unchanged file per process.
    # Executables and DLLs are always checked immediately before launch.
    global _verified_model
    base = folder(root)
    if not ready(root):
        raise ValueError("incomplete polish components")
    model = base / MODEL.name
    record = assets.record_under(base, model)
    if not record or not _runtime_valid(base):
        raise ValueError("invalid polish runtime")
    if record != _verified_model:
        if not assets._matches(model, MODEL.size, MODEL.digest) or assets.record_under(base, model) != record:
            raise ValueError("invalid polish model")
        _verified_model = record
    return base


def _extract(base, archive, cancel):
    import zipfile
    runtime = base / RUNTIME
    runtime.mkdir(exist_ok=True)
    if not assets._real_directory(runtime):
        raise OSError("invalid polish folder")
    with zipfile.ZipFile(archive) as bundle:
        for name, (size, sha) in _FILES.items():
            assets._check(cancel)
            path = runtime / name
            if bundle.getinfo(name).file_size != size:
                raise ValueError("invalid polish member")
            data = bundle.read(name)
            if hashlib.sha256(data).hexdigest() != sha:
                raise ValueError("invalid polish file")
            part = runtime / (name + ".part")
            if assets.record_under(base, part):
                part.unlink()
            assets.record_under(base, path)
            with part.open("xb") as out:
                out.write(data)
            os.replace(part, path)


def install(root, cancel, progress, variant=LOCAL_POLISH):
    if variant != LOCAL_POLISH or not _LOCK.acquire(blocking=False):
        raise assets.ComponentBusy
    try:
        assets._check(cancel)
        base = folder(root)
        for directory in (Path(root).parent, Path(root), base.parent, base):
            if not assets._real_directory(directory):
                directory.mkdir(exist_ok=True)
                if not assets._real_directory(directory):
                    raise OSError("invalid polish directory")
        if not _exists(root):
            raise OSError("invalid polish folder")
        total = MODEL.size + PACKAGE.size
        model = base / MODEL.name
        if not assets.record_under(base, model) or not assets._matches(model, MODEL.size, MODEL.digest):
            part = base / (MODEL.name + ".part")
            assets._download(MODEL.urls, part, MODEL.size, MODEL.digest, cancel,
                             lambda n: progress(n * 100 // total))
            assets._check(cancel)
            os.replace(part, model)
        assets._check(cancel)
        if not _runtime_valid(base) or not ready(root):
            archive = base / (PACKAGE.name + ".part")
            assets._download(PACKAGE.urls, archive, PACKAGE.size, PACKAGE.digest, cancel,
                             lambda n: progress((MODEL.size + n) * 100 // total), attempts=4)
            assets._check(cancel)
            _extract(base, archive, cancel)
            archive.unlink()
        assets._check(cancel)
        progress(100)
        verify(root)
    finally:
        _LOCK.release()


def remove(root, expected, variant=LOCAL_POLISH):
    if not _LOCK.acquire(blocking=False):
        raise assets.ComponentBusy
    try:
        files = component_files(root, variant)
        if not files or files != expected:
            raise assets.ComponentChanged
        base = folder(root)
        for item in files:
            if not _exists(root) or assets.record_under(base, item.path) != item:
                raise assets.ComponentChanged
            item.path.unlink()
        assets._prune_empty(root, (r.path for r in files), base=base)
        return False
    finally:
        _LOCK.release()
