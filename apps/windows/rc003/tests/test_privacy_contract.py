"""Static contract scans over apps/windows/rc003 source, mirroring (in Python,
so it runs cross-platform in CI) the checks build/check-public-boundary.ps1
performs at build time.

These are intentionally redundant with the PowerShell script: this file
proves the contract holds on every machine that can run Python, while the
PowerShell script is what actually gates a real Windows build.
"""

import ast
import os
import re
import subprocess
import unittest
from pathlib import Path

_PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "ovb_rc003"
_SOURCE_ROOT = _PACKAGE_ROOT.parent

_PY_FILES = sorted(_PACKAGE_ROOT.glob("*.py"))
_DIAGNOSTIC_SCRIPT_FILES = (
    _SOURCE_ROOT / "rc003_broad_raw_probe.py",
    _SOURCE_ROOT / "rc003_key_test.py",
)

# A real MAC address literal, e.g. AA:BB:CC:DD:EE:FF. This project must never
# contain one anywhere (not even as a documented example), since a documented
# example living in source is one accidental copy-paste away from becoming a
# real persisted value.
_MAC_ADDRESS_RE = re.compile(r"\b([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")

_FORBIDDEN_BRANDING_TERMS = (
    "T1RemoteBridge", "V60PenBridge", "PV60",
    "汉王", "customer_license", "customer_entry",
)

_NON_ATTRIBUTION_REFERENCE_TERMS = (
    chr(0x8A00) + chr(0x7075),
    "vibe" + "-flow",
    "Vibe " + "Flow",
    "richlearntodo" + "-debug",
    "Vibe" + "Pad",
    "Key" + "Hop",
    "Say" + "All",
)

# Matched separately (case-insensitive, word-boundary-ish) so it doesn't
# false-positive on the unrelated upstream GitHub org name
# "xxb26553663-star", which legitimately appears in provenance citations.
_FORBIDDEN_BRANDING_PATTERNS = (
    re.compile(r"2655\s*AI", re.IGNORECASE),
    re.compile(r"2655ai\.com", re.IGNORECASE),
)

_ELEVATION_MARKERS = (
    "runas", "ShellExecute", "IsUserAnAdmin", "RequireAdministrator",
    "PrivilegesRequired=admin",
)

_FORBIDDEN_BINARY_SUFFIXES = (".exe", ".dll", ".pyd", ".zip", ".xz")

# Reviewed elevation boundaries. Two modules launch third-party programs only;
# hid_elevation_windows.py owns the one narrow project helper that installs and
# runs a fixed, on-demand HID task.
# hid_source_injector.py is the source-only, one-shot equivalent; it accepts no
# executable, script or command from the pipe and installs no persistent task.
_ELEVATION_MARKER_EXEMPT_FILENAMES = frozenset(
    {
        "hid_elevation_windows.py",
        "hid_source_injector.py",
        "chromecast_pipe_windows.py",
        "vb_cable_bundle.py",
        "voice_program_manager.py",
    }
)

# vb_cable_bundle.py/windows_diagnostics.py/qt_settings_app.py are the three
# SANCTIONED, reviewed modules for the explicit vendor-launch/read-only-
# diagnostics flow (XRBM-031) - qt_settings_app.py's DiagnosticsController
# only exposes a thin QML-facing wrapper (``launchVbCableSetup``) around
# vb_cable_bundle.py's own function, with no business logic of its own. A
# function name referencing VB-CABLE anywhere else would suggest a second,
# unreviewed install path.
_VBCABLE_FUNCTION_NAME_SCAN_EXEMPT_FILENAMES = frozenset(
    {"vb_cable_bundle.py", "windows_diagnostics.py", "qt_settings_app.py"}
)

# The log export reads only the state of the two Windows audio endpoints.
# Permit these queries in audio_output.py while still checking what they call.
_VBCABLE_ENDPOINT_QUERY_CALLS = {
    "_query_vb_cable_endpoints": {
        "DeviceInformation.find_all_async_aqs_filter",
        "asyncio.gather",
        "asyncio.wait_for",
        "check",
        "matches",
    },
    "vb_cable_endpoint_presence": {
        "_query_vb_cable_endpoints",
        "asyncio.run",
        "closing",
    },
}


class NoRealMacAddressLiteralsTests(unittest.TestCase):
    def test_source_files_contain_no_mac_address_literal(self):
        offenders = []
        for path in _PY_FILES:
            text = path.read_text(encoding="utf-8")
            if _MAC_ADDRESS_RE.search(text):
                offenders.append(str(path))
        self.assertEqual(offenders, [], f"MAC-address-shaped literal found in: {offenders}")


class NoForbiddenBrandingTests(unittest.TestCase):
    def test_python_package_contains_no_forbidden_branding(self):
        # Scoped to the actual application source (src/ovb_rc003), where a
        # forbidden term appearing at all would mean real branding leakage.
        # build/ and installer/ legitimately *reference* some of these terms
        # either as scanner patterns (check-public-boundary.ps1 has to name
        # what it scans for) or as "not included" documentation
        # (readme-rc003.txt explicitly states T1/V60 are NOT bundled); those
        # files are covered by the more targeted, comment-aware assertions in
        # tests/test_build_artifacts.py instead.
        offenders = []
        for path in _PY_FILES:
            text = path.read_text(encoding="utf-8")
            for term in _FORBIDDEN_BRANDING_TERMS:
                if term in text:
                    offenders.append((str(path), term))
            for term in _NON_ATTRIBUTION_REFERENCE_TERMS:
                if term.casefold() in text.casefold():
                    offenders.append((str(path), "non-attribution reference"))
            for pattern in _FORBIDDEN_BRANDING_PATTERNS:
                if pattern.search(text):
                    offenders.append((str(path), pattern.pattern))
        self.assertEqual(offenders, [], f"forbidden branding term found: {offenders}")


def _xiaomi_pnputil_offenders(path: Path, text: str) -> list[object]:
    """Allow pnputil in xiaomi_input_recovery_windows.py only in run_worker's exact fallback."""
    if text.lower().count("pnputil") != 1:
        return [str(path)]
    tree = ast.parse(text, filename=str(path))
    run_worker = next(
        (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "run_worker"),
        None,
    )
    if run_worker is None:
        return [str(path)]
    pnputil_calls = []
    for node in ast.walk(run_worker):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
            and "pnputil" in ast.unparse(node).lower()
        ):
            pnputil_calls.append(node)
    if len(pnputil_calls) != 1:
        return [str(path)]
    call = pnputil_calls[0]
    if not call.args or not isinstance(call.args[0], ast.List) or len(call.args[0].elts) != 3:
        return [(str(path), ast.unparse(call))]
    exe_arg, verb_arg, instance_arg = call.args[0].elts
    if (
        not isinstance(verb_arg, ast.Constant)
        or verb_arg.value != "/enable-device"
        or ast.unparse(instance_arg) != "target.instance"
        or '"pnputil.exe"' not in ast.unparse(exe_arg).replace("'", '"')
        or "directory.value" not in ast.unparse(exe_arg)
    ):
        return [(str(path), ast.unparse(call))]
    return []


def _backup_uninstall_pnputil_offenders(path: Path, text: str) -> list[str]:
    """Allow only the one package deletion after the selected-device checks."""
    tree = ast.parse(text, filename=str(path))
    uninstall = next((node for node in tree.body if isinstance(node, ast.FunctionDef)
                      and node.name == "uninstall_chromecast_backup"), None)
    if uninstall is None or text.lower().count("pnputil") != 1:
        return [str(path)]

    bindings = """
packages = installed_backup_packages()
published, = packages
utility = _windows_directory() / 'System32' / 'pnputil.exe'
"""
    actual_statements = {ast.dump(statement) for statement in uninstall.body}
    if not all(ast.dump(statement) in actual_statements for statement in ast.parse(bindings).body):
        return [str(path)]
    command_names = {"packages", "published", "utility"}
    stores = sorted(node.id for node in ast.walk(uninstall) if isinstance(node, ast.Name)
                    and isinstance(node.ctx, ast.Store) and node.id in command_names)
    if stores != sorted(command_names):
        return [str(path)]

    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "_run_elevated_and_wait"]
    expected = ast.parse(
        'hid_elevation_windows._run_elevated_and_wait(utility, f"/delete-driver {published}", 45)',
        mode="eval",
    ).body
    if len(calls) != 1 or calls[0] not in set(ast.walk(uninstall)) or ast.dump(calls[0]) != ast.dump(expected):
        return [str(path)]
    return []


def _is_valid_xiaomi_pnputil_command(
    cmd: list[str], *, system_dir: str, expected_instance: str
) -> bool:
    if len(cmd) != 3:
        return False
    expected_exe = str(Path(system_dir) / "pnputil.exe")
    return (
        cmd[0].casefold() == expected_exe.casefold()
        and cmd[1] == "/enable-device"
        and cmd[2] == expected_instance
    )


class NoElevationOrAutoDriverTests(unittest.TestCase):
    def test_user_program_launcher_uses_only_ordinary_open_without_parameters(self):
        text = (_PACKAGE_ROOT / "action_executor.py").read_text(encoding="utf-8")
        tree = ast.parse(text)
        launch = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_shell_open_program")
        verbs = [node.value.value for node in ast.walk(launch)
                 if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                 and any(isinstance(target, ast.Attribute) and target.attr == "lpVerb" for target in node.targets)]
        self.assertEqual(verbs, ["open"])
        self.assertFalse(any(isinstance(node, ast.Assign)
                             and any(isinstance(target, ast.Attribute) and target.attr == "lpParameters" for target in node.targets)
                             for node in ast.walk(launch)))
        self.assertNotIn("runas", text)

    def test_source_hid_elevation_has_a_fixed_entry_and_no_command_channel(self):
        text = (_PACKAGE_ROOT / "hid_source_injector.py").read_text(encoding="utf-8")
        tree = ast.parse(text)
        launch = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_launch")
        self.assertEqual([arg.arg for arg in launch.args.args], ["parent", "identity", "pid"])
        self.assertIn('info.verb, info.file = "runas", executable', text)
        self.assertIn('return parent.image, dev_session.mark_command([', text)
        self.assertIn('str(launcher), FLAG, str(parent.pid), str(parent.born)', text)
        self.assertIn('transport.verify_same_user_image(actual, parent)', text)
        self.assertIn('transport.verify_peer(transport.inspect_peer(pipe.peer_pid()), parent)', text)
        for forbidden in ('RequireAdministrator', 'winreg.SetValueEx', 'schtasks', 'shell=True'):
            self.assertNotIn(forbidden, text)

    def test_chromecast_elevation_uses_only_this_distribution_and_fixed_worker(self):
        text = (_PACKAGE_ROOT / "chromecast_pipe_windows.py").read_text(encoding="utf-8")
        tree = ast.parse(text)
        launch = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "launch_worker")
        self.assertEqual([arg.arg for arg in launch.args.args], ["identity", "parent"])
        self.assertIn('info.verb, info.file = "runas", sys.executable', text)
        self.assertIn('command += [WORKER_FLAG, str(parent.pid), str(parent.born), identity.entity, identity.generation, identity.token]', text)
        self.assertNotIn("RequireAdministrator", text)
        for name in ("sogou_normal_submit_test.py", "sogou_stop_probe.py"):
            script = (_SOURCE_ROOT.parent / "scripts" / name).read_text(encoding="utf-8")
            self.assertIn("IsUserAnAdmin", script)
            for marker in ("runas", "ShellExecute", "RequireAdministrator", "winreg.SetValueEx"):
                self.assertNotIn(marker, script)

    def test_no_unreviewed_admin_elevation_requested_in_source(self):
        offenders = []
        for path in _PY_FILES:
            if path.name in _ELEVATION_MARKER_EXEMPT_FILENAMES:
                continue
            text = path.read_text(encoding="utf-8")
            if path == _PACKAGE_ROOT / "__main__.py":
                text = text.replace('os.startfile(sys.executable, "runas", arguments)', "", 1)
            for marker in _ELEVATION_MARKERS:
                if path.name in {"action_executor.py", "shell_targets.py"} and marker == "ShellExecute":
                    continue
                if marker in text:
                    offenders.append((str(path), marker))
        self.assertEqual(offenders, [], f"elevation marker found: {offenders}")

    def test_desktop_elevation_reopens_the_same_program_in_fixed_modes(self):
        text = (_PACKAGE_ROOT / "__main__.py").read_text(encoding="utf-8")
        main = next(node for node in ast.parse(text).body if isinstance(node, ast.FunctionDef) and node.name == "_run_settings")
        relaunch_arguments = [
            node.value for node in ast.walk(main)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "arguments" for target in node.targets)
        ]
        self.assertEqual(len(relaunch_arguments), 1)
        self.assertEqual(
            ast.unparse(relaunch_arguments[0]),
            "'--bridge' if start_bridge else '--background' if start_hidden else '--settings'",
        )
        self.assertEqual(text.count('os.startfile(sys.executable, "runas", arguments)'), 1)

    def test_elevation_exception_is_scoped_to_the_vendor_vb_cable_launch_only(self):
        # Proves the exemption above is not a blank check: the one exempted
        # file must actually contain the elevation verb (or this exemption
        # would be dead weight), must never reference the Inno Setup admin
        # marker or a self-elevation API, and must apply "runas" to the
        # vendor's own extracted setup path - not this application's own
        # executable.
        path = _PACKAGE_ROOT / "vb_cable_bundle.py"
        text = path.read_text(encoding="utf-8")
        self.assertIn("runas", text)
        self.assertNotIn("PrivilegesRequired=admin", text)
        self.assertNotIn("RequireAdministrator", text)
        self.assertIn('os.startfile(path, "runas"', text)

    def test_voice_program_elevation_is_scoped_to_the_selected_third_party_path(self):
        path = _PACKAGE_ROOT / "voice_program_manager.py"
        text = path.read_text(encoding="utf-8")
        self.assertIn('operation = "runas" if request_elevation else "open"', text)
        self.assertIn("os.startfile(path, operation", text)
        self.assertNotIn("sys.executable", text)
        self.assertIn("winreg.QueryValueEx", text)
        self.assertNotIn("winreg.SetValueEx", text)

    def test_hid_elevation_is_scoped_to_a_fixed_helper_and_task(self):
        path = _PACKAGE_ROOT / "hid_elevation_windows.py"
        text = path.read_text(encoding="utf-8")
        self.assertIn('TASK_NAME_PREFIX = r"\\RemoteMicRC003-HidTap-"', text)
        self.assertIn("def task_name_for_sid", text)
        self.assertIn("TASK_DONT_ADD_PRINCIPAL_ACE", text)
        self.assertIn('HELPER_EXE_NAME = "RemoteMicRC003HidHelper.exe"', text)
        self.assertIn('INJECT_FLAG = "--inject"', text)
        self.assertIn('lpVerb = "runas"', text)
        self.assertIn("SHGetKnownFolderPath", text)
        self.assertNotIn('add_argument("--pid"', text)
        self.assertNotIn("CurrentVersion\\Run", text)

    def test_no_vbcable_install_function_exists_outside_the_sanctioned_module(self):
        offenders = []
        for path in _PY_FILES:
            if path.name in _VBCABLE_FUNCTION_NAME_SCAN_EXEMPT_FILENAMES:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if "vbcable" in node.name.lower() or "vb_cable" in node.name.lower():
                        if path.name == "audio_output.py" and node in tree.body:
                            allowed_calls = _VBCABLE_ENDPOINT_QUERY_CALLS.get(node.name)
                            calls = {ast.unparse(item.func) for item in ast.walk(node)
                                     if isinstance(item, ast.Call)}
                            if allowed_calls is not None and calls <= allowed_calls:
                                continue
                        offenders.append((str(path), node.name))
        self.assertEqual(
            offenders, [], f"VB-CABLE-related function found outside the sanctioned module: {offenders}"
        )

    def test_vb_cable_bundle_module_never_defines_a_silent_or_auto_install_function(self):
        path = _PACKAGE_ROOT / "vb_cable_bundle.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders = [
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and (
                "silent" in node.name.lower()
                or "auto_install" in node.name.lower()
                or "autoinstall" in node.name.lower()
            )
        ]
        self.assertEqual(offenders, [])

    def test_vb_cable_bundle_module_never_uses_silent_install_flags(self):
        path = _PACKAGE_ROOT / "vb_cable_bundle.py"
        text = path.read_text(encoding="utf-8").lower()
        for flag in ("/verysilent", "/silent", "/qn", "/quiet", "-silent", "--silent"):
            self.assertNotIn(flag, text)

    def test_pnputil_is_limited_to_reviewed_device_operations(self):
        # HID migration has its own exact-device gate in test_hid_host_reload_windows.
        # VB-CABLE may document the exclusion without invoking the command.
        offenders = []
        for path in _PY_FILES:
            text = path.read_text(encoding="utf-8")
            if path.name == "hid_host_reload_windows.py":
                continue
            if path.name == "xiaomi_input_recovery_windows.py":
                offenders.extend(_xiaomi_pnputil_offenders(path, text))
                continue
            if path.name == "xiaomi_button_driver.py":
                offenders.extend(_backup_uninstall_pnputil_offenders(path, text))
                continue
            if path.name != "vb_cable_bundle.py":
                if "pnputil" in text.lower():
                    offenders.append(str(path))
                continue
            for line in text.splitlines():
                lower = line.lower()
                if "pnputil" not in lower:
                    continue
                for invocation_marker in ("subprocess", "os.system", "popen", "startfile"):
                    if invocation_marker in lower:
                        offenders.append((str(path), line.strip()))
        self.assertEqual(offenders, [], f"pnputil reference found: {offenders}")

        path = _PACKAGE_ROOT / "xiaomi_button_driver.py"
        source = path.read_text(encoding="utf-8")
        for original, altered in (
            ("/delete-driver {published}", "/delete-driver {published} /force"),
            ("/delete-driver {published}", "/delete-driver {published} /uninstall"),
            ("/delete-driver {published}", "/delete-driver {key}"),
            ("_windows_directory() / \"System32\"", "Path.cwd() / \"System32\""),
            ("published, = packages", 'published, = packages\n    published = "oem1.inf"'),
        ):
            with self.subTest(change=altered):
                self.assertIn(original, source)
                self.assertTrue(_backup_uninstall_pnputil_offenders(path, source.replace(original, altered, 1)))

    def test_vb_cable_bundle_documents_the_pnputil_exclusion(self):
        path = _PACKAGE_ROOT / "vb_cable_bundle.py"
        self.assertIn("pnputil", path.read_text(encoding="utf-8").lower())

    def test_xiaomi_recovery_pnputil_fallback_is_scoped_to_disabled_instance(self):
        from types import SimpleNamespace
        from unittest import mock
        from ovb_rc003 import xiaomi_input_recovery_windows as recovery

        selected = recovery.Target(instance="BTHLE\\DEV_AABBCCDDEEFF\\1", address=0xAABBCCDDEEFF)
        system_dir = r"C:\Windows\System32"

        def make_windll(enable_results):
            results = iter(enable_results)

            def get_system_dir(buf, size):
                buf.value = system_dir
                return len(system_dir)

            cm = SimpleNamespace(
                CM_Disable_DevNode=mock.Mock(return_value=0),
                CM_Enable_DevNode=mock.Mock(side_effect=lambda *_: next(results)),
            )
            kernel32 = SimpleNamespace(GetSystemDirectoryW=get_system_dir)
            return SimpleNamespace(cfgmgr32=cm, kernel32=kernel32)

        def run_with(enable_results):
            states = iter(["empty", "empty", "ready"])
            windll = make_windll(enable_results)
            with (
                mock.patch.object(recovery, "selected_target", return_value=selected),
                mock.patch.object(recovery.remote_selection, "saved_active_key", return_value="k1"),
                mock.patch.object(recovery, "service_state", side_effect=lambda *_: next(states)),
                mock.patch.object(recovery, "reachable", new=mock.AsyncMock(return_value=True)),
                mock.patch.object(recovery, "_locate", return_value=123),
                mock.patch.object(recovery.time, "sleep"),
                mock.patch.object(recovery.ctypes, "windll", windll, create=True),
                mock.patch.object(recovery.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as sub_run,
            ):
                rc = recovery.run_worker("k1")
            return rc, sub_run

        rc_normal, run_normal = run_with([0])
        self.assertEqual(rc_normal, 0)
        run_normal.assert_not_called()

        rc_fallback, run_fallback = run_with([1, 1, 1])
        self.assertEqual(rc_fallback, 0)
        run_fallback.assert_called_once()
        actual_cmd = run_fallback.call_args.args[0]
        self.assertTrue(
            _is_valid_xiaomi_pnputil_command(
                actual_cmd, system_dir=system_dir, expected_instance=selected.instance
            )
        )

        self.assertFalse(
            _is_valid_xiaomi_pnputil_command(
                [actual_cmd[0], "/enable-device", "BTHLE\\DEV_OTHER\\2"],
                system_dir=system_dir,
                expected_instance=selected.instance,
            )
        )
        self.assertFalse(
            _is_valid_xiaomi_pnputil_command(
                [actual_cmd[0], "/disable-device", selected.instance],
                system_dir=system_dir,
                expected_instance=selected.instance,
            )
        )
        self.assertFalse(
            _is_valid_xiaomi_pnputil_command(
                [actual_cmd[0], "/enable-device", selected.instance, "/force"],
                system_dir=system_dir,
                expected_instance=selected.instance,
            )
        )

        source_path = _PACKAGE_ROOT / "xiaomi_input_recovery_windows.py"
        source_text = source_path.read_text(encoding="utf-8")
        self.assertEqual(_xiaomi_pnputil_offenders(source_path, source_text), [])
        self.assertNotEqual(
            _xiaomi_pnputil_offenders(source_path, source_text.replace('"/enable-device"', '"/disable-device"', 1)),
            [],
        )
        self.assertNotEqual(
            _xiaomi_pnputil_offenders(source_path, source_text + "\n# extra pnputil\n"),
            [],
        )


class NoBinariesCommittedTests(unittest.TestCase):
    def test_no_forbidden_binary_extensions_under_rc003(self):
        rc003_root = _PACKAGE_ROOT.parents[1]
        repository_root = rc003_root.parents[2]
        tracked = subprocess.run(
            ["git", "ls-files", "--", "apps/windows/rc003"],
            cwd=repository_root,
            env=dict(os.environ),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        offenders = [
            path
            for path in tracked
            if Path(path).suffix.lower() in _FORBIDDEN_BINARY_SUFFIXES
        ]
        self.assertEqual(offenders, [], f"forbidden binary committed: {offenders}")


class ConfigPrivacyKeysNotHardcodedElsewhereTests(unittest.TestCase):
    def test_forbidden_config_keys_only_appear_in_config_module(self):
        # config.py is the one place allowed to reference these key names (to
        # define/guard against them). If any other module assigns a dict
        # literal key with one of these names, that's a real regression risk.
        offenders = []
        for path in _PY_FILES:
            if path.name == "config.py":
                continue
            text = path.read_text(encoding="utf-8")
            if path.name == "chromecast_gadget_windows.py":
                # Frida's loopback listen address is not a saved device identity.
                text = text.replace('"address": "127.0.0.1"', "", 1)
            for key in (
                "address",
                "device_match",
                "device_id",
                "device_path",
                "interface_id",
                "device_token",
            ):
                if re.search(rf'["\']{key}["\']\s*:', text):
                    offenders.append((str(path), key))
        self.assertEqual(offenders, [], f"forbidden identity key literal found: {offenders}")

    def test_diagnostic_writer_calls_never_persist_device_identity_fields(self):
        forbidden_fields = {
            "address",
            "device_id",
            "device_path",
            "interface_id",
            "path",
        }
        offenders = []
        for path in _DIAGNOSTIC_SCRIPT_FILES:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if not (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "write"
                ):
                    continue
                for keyword in node.keywords:
                    if keyword.arg in forbidden_fields:
                        offenders.append((str(path), keyword.arg))
                for argument in node.args:
                    if not isinstance(argument, ast.Dict):
                        continue
                    for key in argument.keys:
                        if (
                            isinstance(key, ast.Constant)
                            and isinstance(key.value, str)
                            and key.value in forbidden_fields
                        ):
                            offenders.append((str(path), key.value))
        self.assertEqual(
            offenders,
            [],
            f"diagnostic writer persists a device identity field: {offenders}",
        )


class UserControlledAutoStartTests(unittest.TestCase):
    def test_run_key_is_scoped_to_the_two_reviewed_modules(self):
        offenders = []
        markers = (
            "CurrentVersion\\Run",
            "userstartup",
            "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run",
        )
        allowed = {"startup_windows.py", "voice_program_manager.py"}
        for path in _PY_FILES:
            text = path.read_text(encoding="utf-8")
            for marker in markers:
                if marker in text and path.name not in allowed:
                    offenders.append((str(path), marker))
        self.assertEqual(offenders, [], f"autostart marker found: {offenders}")

    def test_only_startup_owner_writes_the_run_value(self):
        writers = []
        for path in _PY_FILES:
            text = path.read_text(encoding="utf-8")
            if "winreg.SetValueEx" in text or "winreg.DeleteValue" in text:
                writers.append(path.name)
        self.assertEqual(sorted(writers), ["chromecast_etw_windows.py", "startup_windows.py"])
        text = (_PACKAGE_ROOT / "chromecast_etw_windows.py").read_text(encoding="utf-8")
        self.assertIn('_PARAMETERS_KEY = r"SYSTEM\\CurrentControlSet\\Services\\BthPort\\Parameters"', text)
        self.assertIn('_SENSITIVE_VALUE = "EtwLogSensitiveData"', text)
        self.assertIn('winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, _PARAMETERS_KEY,', text)
        self.assertIn('_CAPTURE_SETTINGS = {_SENSITIVE_VALUE: 1, "MaxEtwBytes": 0x400, "EtwDropLargeEvents": 0}', text)
        self.assertIn('winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)', text)
        self.assertEqual(text.count("winreg.SetValueEx"), 1)
        self.assertNotIn("winreg.DeleteValue", text)
        self.assertNotIn("CurrentVersion\\Run", text)


if __name__ == "__main__":
    unittest.main()
