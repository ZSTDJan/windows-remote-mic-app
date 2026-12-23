"""Maintain a signed voice compatibility file after testing the target build."""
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
from ovb_rc003 import voice_compatibility as catalog

CATALOG_DIR = RC.parents[2] / "compat"
CERTIFICATE = "3D78E11879BADC462003565ABDCC21E381B78F4D"
POWERSHELL = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
COMPONENTS = {
    catalog.Scope.WETYPE_FINISH: ("wetype_update.exe", "Tencent Technology (Shenzhen) Company Limited"),
    catalog.Scope.DOUBAO_IME: ("imeservice.exe", "北京春田知韵科技有限公司"),
    catalog.Scope.SOGOU_SUBMIT: ("sogou_voice_assistant.exe", "Beijing Sogou Technology Development Co., Ltd."),
}


def powershell(command, *, stdin=b"", **env):
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop';$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules');" + command],
        env={**os.environ, **env}, input=stdin, capture_output=True, check=True, timeout=25,
    )
    return result.stdout.decode("ascii").strip()


def checked_build(path, scope):
    path = path.resolve(strict=True)
    filename, publisher = COMPONENTS[scope]
    if path.name.casefold() != filename:
        raise ValueError(f"expected the tested {filename}")
    identity = path.parent / "resources" / "app.asar" if scope is catalog.Scope.SOGOU_SUBMIT else path
    with identity.open("rb") as stream:
        before = hashlib.file_digest(stream, "sha256").hexdigest()
    signed_hash = powershell("""
        $s=Get-AuthenticodeSignature -LiteralPath $env:RC003_CATALOG_IMAGE
        if ($s.Status -ne 'Valid' -or $s.SignerCertificate.GetNameInfo('SimpleName',$false) -cne
            $env:RC003_CATALOG_PUBLISHER) { throw 'Publisher verification failed' }
        (Get-FileHash -Algorithm SHA256 -LiteralPath $env:RC003_CATALOG_IDENTITY).Hash
    """, RC003_CATALOG_IMAGE=str(path), RC003_CATALOG_PUBLISHER=publisher,
        RC003_CATALOG_IDENTITY=str(identity))
    if before != signed_hash.lower():
        raise ValueError("image changed while checking its identity")
    return before


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=[scope.value for scope in catalog.Scope],
                        default=catalog.Scope.WETYPE_FINISH.value)
    op = parser.add_mutually_exclusive_group(required=True)
    op.add_argument("--initialize", action="store_true", help="create an empty revision 1 once")
    op.add_argument("--add", type=Path, metavar="TESTED_COMPONENT_EXE")
    op.add_argument("--withdraw", metavar="SHA256")
    args = parser.parse_args()
    scope = catalog.Scope(args.scope)
    lock_dir = RC / ".build" / "voice-compatibility"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / f"{scope.value}.lock").open("a+b") as guard:
        guard.seek(0)
        msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        update(args, parser, scope)


def update(args, parser, scope):
    destination = CATALOG_DIR / scope.filename
    if args.initialize == destination.exists():
        parser.error("initialize requires a new file; changes require the existing signed catalog")
    original = None if args.initialize else destination.read_bytes()
    old = catalog.EMPTY if original is None else catalog.decode(original, scope)
    active, withdrawn = set(old.active), set(old.withdrawn)
    if args.add:
        digest = checked_build(args.add, scope)
        withdrawn.discard(digest)
        active.add(digest)
    if args.withdraw:
        if not re.fullmatch("[a-f0-9]{64}", args.withdraw):
            parser.error("withdraw requires the full lowercase SHA-256")
        if args.withdraw not in active and args.withdraw not in built_in(scope):
            parser.error("build was never accepted")
        active.discard(args.withdraw)
        withdrawn.add(args.withdraw)
    if not args.initialize and active == old.active and withdrawn == old.withdrawn:
        parser.error("no change")
    data = dict(schema=1, revision=old.revision + 1, active=sorted(active), withdrawn=sorted(withdrawn))
    if scope is not catalog.Scope.WETYPE_FINISH:
        data["scope"] = scope.value
    payload = json.dumps(data, separators=(",", ":")).encode("ascii")
    encoded = base64.b64encode(payload).decode("ascii")
    sig = powershell("""
        $store=New-Object Security.Cryptography.X509Certificates.X509Store('My','CurrentUser')
        $store.Open('ReadOnly')
        try { $cert=$store.Certificates.Find('FindByThumbprint',$env:RC003_CATALOG_CERT,$false)[0] }
        finally { $store.Close() }
        $key=[Security.Cryptography.X509Certificates.ECDsaCertificateExtensions]::GetECDsaPrivateKey($cert)
        try {
            $inputBytes=[Convert]::FromBase64String([Console]::In.ReadToEnd())
            $hash=[Security.Cryptography.SHA256]::Create()
            try { [Convert]::ToBase64String($key.SignHash($hash.ComputeHash($inputBytes))) }
            finally { $hash.Dispose() }
        } finally { $key.Dispose() }
    """, RC003_CATALOG_CERT=CERTIFICATE, stdin=encoded.encode("ascii"))
    envelope = (json.dumps(dict(payload=encoded, signature=sig), indent=2) + "\n").encode("ascii")
    checked = catalog.decode(envelope, scope)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
            temp = Path(output.name)
            output.write(envelope)
        # Avoid replacing another maintainer's changes while waiting for the key.
        if (destination.read_bytes() if destination.exists() else None) != original:
            raise RuntimeError("catalog changed during signing")
        os.replace(temp, destination)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    print(f"Signed local revision {checked.revision}: {len(active)} active, {len(withdrawn)} withdrawn")


def built_in(scope):
    if scope is catalog.Scope.WETYPE_FINISH:
        from ovb_rc003.chromecast_wetype_finish import _VERIFIED
        return _VERIFIED
    if scope is catalog.Scope.SOGOU_SUBMIT:
        from ovb_rc003.sogou_submit_windows import APP_ASAR_SHA256
        return {APP_ASAR_SHA256.lower()}
    from ovb_rc003.doubao_voice_keyboard import BUILT_IN_SERVICE_HASHES
    return BUILT_IN_SERVICE_HASHES


if __name__ == "__main__":
    main()
