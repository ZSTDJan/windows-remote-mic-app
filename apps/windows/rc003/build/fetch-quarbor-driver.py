"""Prepare the original Quarbor 0.9.2.0 files for source runs and Windows builds."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import subprocess

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from ovb_rc003 import xiaomi_button_driver as driver

SOURCE = ("https://raw.githubusercontent.com/leowzz/axonkey/v1.9.21/"
          "vendor/QuarborUniversalKeyboardDriverInstaller/")


def prepare():
    directory = ROOT / "build" / "third_party" / driver.FOLDER
    directory.mkdir(parents=True, exist_ok=True)
    for name, digest in driver.FILES.items():
        path = directory / name
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            continue
        payload = subprocess.check_output([
            "curl.exe", "--fail", "--location", "--silent", "--show-error",
            "--retry", "2", "--max-time", "60", SOURCE + name,
        ])
        if name in {"License", "QuarborUniversalKeyboardDriver.inf"}:
            # Git normalizes these text files. Reproduce the released Windows bytes
            # and check against the original signed distribution before using them.
            payload = payload.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError(f"Original Quarbor release hash mismatch: {name}")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as candidate:
            candidate.write(payload)
        try:
            os.replace(candidate.name, path)
        finally:
            Path(candidate.name).unlink(missing_ok=True)
    return directory


if __name__ == "__main__":
    directory = prepare()
    for name in driver.FILES:
        print(directory / name)
