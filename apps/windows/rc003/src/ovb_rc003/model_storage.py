"""Move one local model family without moving config, unrelated files or links."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile

from . import local_voice_assets as assets, polish_assets


def _directory(path, *, create=False):
    """Never traverse a network share, junction, or redirected component parent."""
    if (not path.is_absolute() or ".." in path.parts or "\0" in str(path)
            or (os.name == "nt" and (len(path.drive) != 2 or not path.drive[0].isalpha()
                                     or ":" in str(path)[2:]))):
        raise ValueError("invalid local folder")
    if os.name == "nt":
        from ctypes import windll
        if windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            raise OSError("unavailable local drive")
    for parent in (*reversed(path.parents), path):
        if not assets._real_directory(parent):
            if not create:
                raise FileNotFoundError
            parent.mkdir()
            if not assets._real_directory(parent):
                raise OSError("unsafe folder")


def available(root, options, kind):
    value = options.get("folders", {}).get(kind)
    if not value:
        return root
    path = Path(value)
    try:
        _directory(path)
    except (ValueError, OSError):
        return None  # Never download to C: when the chosen disk is missing.
    return path


def _files(provider, root):
    if provider is polish_assets:
        return provider.component_files(root)
    return assets.group_files(root)


def _discard(base, records):
    """Only remove unchanged files from this transaction, never a directory tree."""
    retained = False
    for item in records:
        try:
            _directory(base)
            if assets.record_under(base, item.path) != item:
                retained = True
                continue
            item.path.unlink()
        except OSError:
            retained = True
    if records:
        assets._prune_empty(base.parent.parent, (r.path for r in records), base=base)
    return retained


class Move:
    """Prepare and verify on a worker. Publish and save on the settings thread."""
    def __init__(self, provider, source, destination):
        self.provider = provider
        self.source = source
        self.destination = destination
        self.base = provider.folder(destination)
        self.originals = ()
        self.staged = []
        self.temp = None

    def prepare(self, shutdown):
        _directory(self.destination)
        if self.source is not None:
            old = self.provider.folder(self.source)
            if self.destination.is_relative_to(old) or old.is_relative_to(self.base):
                raise ValueError("overlapping storage")
            self.originals = _files(self.provider, self.source)
        # Probe write access even before the first download.
        self.temp = tempfile.TemporaryDirectory(prefix=".mic-", dir=self.destination)
        self.existing = _files(self.provider, self.destination)
        # Windows can keep a loaded recognizer DLL at the previous location.
        # Returning there may reuse only identical runtime DLLs, never a model.
        reuse = {item.path for item in self.existing}
        if self.originals and reuse:
            libraries = {self.base / assets.RUNTIME / item.path.name for item in self.originals
                         if item.path.parent == old / assets.RUNTIME and item.path.suffix == ".dll"}
            if self.provider is not assets or not reuse.issubset(libraries):
                raise FileExistsError
        for i, item in enumerate(self.originals):
            relative = item.path.relative_to(old)
            dest = self.base / relative
            if dest in reuse:
                with item.path.open("rb") as src:
                    expected = hashlib.file_digest(src, "sha256").hexdigest()
                if not assets._matches(dest, item.size, expected):
                    raise FileExistsError
                continue
            staged = Path(self.temp.name) / str(i)
            digest = hashlib.sha256()
            with item.path.open("rb") as src, staged.open("xb") as dst:
                while chunk := src.read(1024 * 1024):
                    assets._check(shutdown)
                    digest.update(chunk)
                    dst.write(chunk)
            if not assets._matches(staged, item.size, digest.hexdigest()):
                raise assets.ComponentChanged
            self.staged.append((assets.record_under(staged.parent, staged), dest))

    def commit(self, save):
        """Caller holds the session gate. Windows rename refuses existing targets."""
        _directory(self.destination)
        if self.source is not None and _files(self.provider, self.source) != self.originals:
            raise assets.ComponentChanged
        if _files(self.provider, self.destination) != self.existing:
            raise FileExistsError
        published = []
        try:
            for record, dest in self.staged:
                staged = record.path
                _directory(staged.parent)
                if assets.record_under(staged.parent, staged) != record:
                    raise assets.ComponentChanged
                _directory(dest.parent, create=True)
                if assets.record_under(self.base, dest) is not None:
                    raise FileExistsError
                staged.rename(dest)
                if assets.record_under(self.base, dest) != record._replace(path=dest):
                    raise assets.ComponentChanged
                published.append(record._replace(path=dest))
            if not save():
                _discard(self.base, published)
                return None
        except Exception:
            _discard(self.base, published)
            raise
        if not self.originals:
            return False
        # A removable disk could disappear while the settings write is in flight.
        try:
            _directory(self.base)
            if any(assets.record_under(self.base, r.path) != r for r in (*published, *self.existing)):
                return True
        except OSError:
            return True
        return _discard(self.provider.folder(self.source), self.originals)

    def close(self):
        if self.temp is not None:
            self.temp.cleanup()
