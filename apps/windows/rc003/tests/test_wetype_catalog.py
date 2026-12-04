import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from ovb_rc003 import wetype_catalog as wc


@unittest.skipUnless(os.name == "nt", "Windows signature and file locking")
class CatalogTests(unittest.TestCase):
    old, new = "1" * 64, "2" * 64

    @classmethod
    def setUpClass(cls):
        # A transient Windows key, never the release signer's private key.
        docs = [
            (1, [cls.old], []), (2, [cls.old, cls.new], []), (3, [cls.new], []),
            (4, [cls.new], [cls.old]), (5, [cls.new], [cls.new]), (6, [cls.old, cls.old], []),
        ]
        bodies = [json.dumps(dict(schema=1, revision=r, active=a, withdrawn=x)).encode()
                  for r, a, x in docs]
        ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        cmd = """
        $ErrorActionPreference='Stop'
        $key=New-Object Security.Cryptography.ECDsaCng(256)
        try {
            [Convert]::ToBase64String($key.Key.Export([Security.Cryptography.CngKeyBlobFormat]::EccPublicBlob))
            $hash=[Security.Cryptography.SHA256]::Create()
            try {
                foreach ($b in ([Console]::In.ReadToEnd() -split '\\s+' | Where-Object {$_})) {
                    [Convert]::ToBase64String($key.SignHash($hash.ComputeHash([Convert]::FromBase64String($b))))
                }
            } finally { $hash.Dispose() }
        } finally { $key.Dispose() }
        """
        output = subprocess.check_output([str(ps), "-NonInteractive", "-NoProfile", "-Command", cmd],
                                         input=b"\n".join(map(base64.b64encode, bodies)), timeout=15).splitlines()
        cls.point = base64.b64decode(output[0])[8:]
        cls.envelopes = [json.dumps(dict(payload=base64.b64encode(b).decode(), signature=s.decode())).encode()
                         for b, s in zip(bodies, output[1:], strict=True)]

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.event = threading.Event()
        point = mock.patch.object(wc, "PUBLIC_POINT", self.point)
        point.start()
        self.addCleanup(point.stop)
        self.store = wc.Store(self.root)
        fetch = mock.patch.object(wc.application_update, "fetch_compatibility_catalog")
        self.download = fetch.start()
        self.addCleanup(fetch.stop)

    def sync(self, index, store=None):
        self.download.return_value = self.envelopes[index]
        (store or self.store).refresh(self.event)

    def test_old_user_keeps_support_across_updates_restart_and_an_omission(self):
        self.sync(0)
        attempt = self.store.current
        self.sync(1)
        self.assertEqual(self.store.current.active, {self.old, self.new})
        self.sync(2)  # An accidental omission must not remove support.
        self.assertEqual(wc.Store(self.root).current.revision, 2)
        self.sync(3)
        self.assertEqual(attempt.active, {self.old})
        self.assertEqual(wc.Store(self.root).current.withdrawn, {self.old})
        self.sync(1)
        self.assertEqual(self.store.current.revision, 4)

    def test_other_windows_session_cannot_overwrite_a_newer_disk_revision(self):
        other = wc.Store(self.root)
        self.sync(1)
        self.sync(0, other)
        self.assertEqual(other.current.revision, 2)
        self.assertEqual(wc.Store(self.root).current.revision, 2)

    def test_failed_download_cancellation_and_failed_replace_retain_old_copy(self):
        self.sync(0)
        good = self.store.path.read_bytes()
        self.download.side_effect = wc.application_update.ApplicationUpdateError("offline", "offline")
        self.store.refresh(self.event)
        self.download.side_effect = None
        with mock.patch.object(wc.os, "replace", side_effect=OSError("busy")):
            self.sync(1)
        self.event.set()
        self.download.reset_mock()
        self.sync(1)
        self.download.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), good)
        self.assertEqual(self.store.current.revision, 1)
        self.assertFalse(list(self.store.path.parent.glob(".wetype-*")))

    def test_exit_while_downloading_cannot_activate_a_new_catalog(self):
        self.sync(0)
        def finish_download(*_):
            self.event.set()
            return self.envelopes[1]
        self.download.side_effect = finish_download
        self.store.refresh(self.event)
        self.assertEqual(self.store.current.revision, 1)
        self.assertEqual(wc.Store(self.root).current.revision, 1)

    def test_rejects_untrusted_tampered_malformed_or_oversized_catalog(self):
        envelope = json.loads(self.envelopes[0])
        with mock.patch.object(wc, "PUBLIC_POINT", bytes(64)), self.assertRaises(ValueError):
            wc.decode(self.envelopes[0])
        envelope["payload"] = base64.b64encode(base64.b64decode(envelope["payload"])+b" ").decode()
        for wrong in (json.dumps(envelope).encode(), b'{"payload":1,"payload":2}', b"x"*(wc.MAX_BYTES+1),
                      self.envelopes[4], self.envelopes[5]):
            with self.assertRaises(ValueError):
                wc.decode(wrong)
        self.sync(0)
        self.store.path.write_bytes(b"truncated")
        self.assertEqual(wc.Store(self.root).current, wc.EMPTY)
