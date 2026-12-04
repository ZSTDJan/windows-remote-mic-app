from importlib.util import find_spec
import os
import sys
import unittest


legacy_attach_enabled = (
    sys.platform == "win32"
    and os.environ.get("RC003_TEST_LEGACY_NATIVE_ATTACH") == "1"
    and find_spec("frida") is not None
)
requires_legacy_attach = unittest.skipUnless(
    legacy_attach_enabled, "requires an explicit legacy Windows attachment test run"
)


class PermissionDeniedError(Exception):
    # Historical diagnostic classification uses the exception's provenance.
    __module__ = "frida"
