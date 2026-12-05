"""Maintain the local signed compatibility file after a WeType toggle acceptance test."""
import argparse
import base64
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

RC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RC / "src"))
from ovb_rc003 import wetype_catalog as catalog

DEST = RC.parents[2] / "compat" / catalog.FILENAME
CERTIFICATE = "3D78E11879BADC462003565ABDCC21E381B78F4D"
POWERSHELL = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"


def powershell(command, *, stdin=b"", **env):
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop';$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules');" + command],
        env={**os.environ, **env}, input=stdin, capture_output=True, check=True, timeout=25,
    )
    return result.stdout.decode("ascii").strip()


def checked_build(path):
    path = path.resolve(strict=True)
    if path.name.casefold() != "wetype_update.exe":
        raise ValueError("expected the tested wetype_update.exe")
    with path.open("rb") as stream:
        before = hashlib.file_digest(stream, "sha256").hexdigest()
    signed_hash = powershell("""
        $s=Get-AuthenticodeSignature -LiteralPath $env:WETYPE_CATALOG_IMAGE
        if ($s.Status -ne 'Valid' -or $s.SignerCertificate.GetNameInfo('SimpleName',$false) -ne
            'Tencent Technology (Shenzhen) Company Limited') { throw 'Publisher verification failed' }
        (Get-FileHash -Algorithm SHA256 -LiteralPath $env:WETYPE_CATALOG_IMAGE).Hash
    """, WETYPE_CATALOG_IMAGE=str(path))
    if before != signed_hash.lower():
        raise ValueError("image changed while checking its identity")
    return before


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    op = parser.add_mutually_exclusive_group(required=True)
    op.add_argument("--initialize", action="store_true", help="create an empty revision 1 once")
    op.add_argument("--add", type=Path, metavar="TESTED_WETYPE_EXE")
    op.add_argument("--withdraw", metavar="SHA256")
    args = parser.parse_args()
    lock_dir = RC / ".build" / "wetype-catalog"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / "maintain.lock").open("a+b") as guard:
        guard.seek(0)
        msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        update(args, parser)


def update(args, parser):
    if args.initialize == DEST.exists():
        parser.error("initialize requires a new file; changes require the existing signed catalog")
    original = None if args.initialize else DEST.read_bytes()
    old = catalog.EMPTY if original is None else catalog.decode(original)
    active, withdrawn = set(old.active), set(old.withdrawn)
    if args.add:
        digest = checked_build(args.add)
        withdrawn.discard(digest)
        active.add(digest)
    if args.withdraw:
        if not re.fullmatch("[a-f0-9]{64}", args.withdraw):
            parser.error("withdraw requires the full lowercase SHA-256")
        from ovb_rc003.chromecast_wetype_finish import _VERIFIED
        if args.withdraw not in active and args.withdraw not in _VERIFIED:
            parser.error("build was never accepted")
        active.discard(args.withdraw)
        withdrawn.add(args.withdraw)
    if not args.initialize and active == old.active and withdrawn == old.withdrawn:
        parser.error("no change")
    payload = json.dumps(dict(schema=1, revision=old.revision + 1, active=sorted(active),
                              withdrawn=sorted(withdrawn)), separators=(",", ":")).encode("ascii")
    encoded = base64.b64encode(payload).decode("ascii")
    sig = powershell("""
        $store=New-Object Security.Cryptography.X509Certificates.X509Store('My','CurrentUser')
        $store.Open('ReadOnly')
        try { $cert=$store.Certificates.Find('FindByThumbprint',$env:WETYPE_CATALOG_CERT,$false)[0] }
        finally { $store.Close() }
        $key=[Security.Cryptography.X509Certificates.ECDsaCertificateExtensions]::GetECDsaPrivateKey($cert)
        try {
            $inputBytes=[Convert]::FromBase64String([Console]::In.ReadToEnd())
            $hash=[Security.Cryptography.SHA256]::Create()
            try { [Convert]::ToBase64String($key.SignHash($hash.ComputeHash($inputBytes))) }
            finally { $hash.Dispose() }
        } finally { $key.Dispose() }
    """, WETYPE_CATALOG_CERT=CERTIFICATE, stdin=encoded.encode("ascii"))
    envelope = (json.dumps(dict(payload=encoded, signature=sig), indent=2) + "\n").encode("ascii")
    checked = catalog.decode(envelope)
    DEST.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=DEST.parent, delete=False) as output:
            temp = Path(output.name)
            output.write(envelope)
        # Avoid replacing another maintainer's changes while waiting for the key.
        if (DEST.read_bytes() if DEST.exists() else None) != original:
            raise RuntimeError("catalog changed during signing")
        os.replace(temp, DEST)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    print(f"Signed local revision {checked.revision}: {len(active)} active, {len(withdrawn)} withdrawn")


if __name__ == "__main__":
    main()
