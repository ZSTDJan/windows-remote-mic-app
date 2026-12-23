"""Build the standalone local diagnostic ZIP; never builds/publishes the client.

Sources live in scripts/. Third-party wheel is pinned, cached only in .build/,
and checked before extraction. Output is explicitly selected by the caller.
Runtime needs Windows PowerShell 5.1/.NET, with no runtime download or install.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import urllib.request
import zipfile


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build(output: Path, cache: Path) -> dict:
    scripts = Path(__file__).resolve().parent
    metadata = json.loads((scripts / "device_read_capture_tools.json").read_text(encoding="utf-8"))
    cache.mkdir(parents=True, exist_ok=True)
    wheel = cache / metadata["url"].rsplit("/", 1)[-1]
    if not wheel.exists():
        partial = wheel.with_suffix(".download")
        with urllib.request.urlopen(metadata["url"], timeout=60) as response:
            partial.write_bytes(response.read())
        if digest(partial.read_bytes()) != metadata["archive_sha256"]:
            raise ValueError("Downloaded diagnostic wheel checksum mismatch")
        partial.replace(wheel)
    if digest(wheel.read_bytes()) != metadata["archive_sha256"]:
        raise ValueError("Cached diagnostic wheel checksum mismatch")
    with zipfile.ZipFile(wheel) as source:
        binary = source.read(metadata["binary_member"])
        license_text = source.read(metadata["license_member"])
    if digest(binary) != metadata["binary_sha256"] or digest(license_text) != metadata["license_sha256"]:
        raise ValueError("Extracted diagnostic component checksum mismatch")
    root = "无线麦设备读取诊断工具/"
    entries = {
        root + "无线麦设备读取诊断.cmd": (scripts / "collect-device-read-report.cmd").read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"),
        root + "使用说明.txt": b"\xef\xbb\xbf" + (scripts / "device_read_diagnostics_README.txt").read_bytes(),
        root + "诊断组件/py-spy.exe": binary,
        root + "诊断组件/py-spy-LICENSE.txt": license_text,
    }
    for name in ("device_read_capture.ps1", "device_read_capture.cs", "device_read_capture_tools.json"):
        data = (scripts / name).read_bytes()
        if name.endswith(".ps1") and not data.startswith(b"\xef\xbb\xbf"):
            data = b"\xef\xbb\xbf" + data  # Windows PowerShell 5.1, Unicode paths/text
        entries[root + "诊断组件/" + name] = data
    checksums = {name.removeprefix(root): {"bytes": len(data), "sha256": digest(data)} for name, data in entries.items()}
    entries[root + "校验信息.json"] = json.dumps({"schema": 3, "client_modified": False, "files": checksums}, ensure_ascii=False, indent=2).encode("utf-8")
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing diagnostic package: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as target:
        for name, data in entries.items():
            target.writestr(name, data)
    with zipfile.ZipFile(output) as target:
        assert target.testzip() is None
        assert set(target.namelist()) == set(entries)
        for name, data in entries.items():
            assert target.read(name) == data
    return {"path": str(output.resolve()), "files": len(entries), "bytes": output.stat().st_size, "sha256": digest(output.read_bytes()), "py_spy": metadata["version"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=Path(__file__).resolve().parents[1] / ".build" / "device-read-tool-deps")
    args = parser.parse_args()
    print(json.dumps(build(args.output, args.cache), ensure_ascii=False))


if __name__ == "__main__":
    main()
