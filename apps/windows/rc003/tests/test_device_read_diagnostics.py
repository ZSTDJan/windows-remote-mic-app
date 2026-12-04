"""Windows integration checks for the standalone tool; never starts a client GUI."""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import struct
import socket
import shutil
import subprocess
import sys
import unittest
import uuid
import zipfile
import threading
import time

from tests.fakes.legacy_attach import requires_legacy_attach

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
PS = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"


def read_dump(path: Path) -> dict:
    with path.open("rb") as stream:
        header = stream.read(32)
        signature, _, count, directory = struct.unpack_from("<4sIII", header)
        assert signature == b"MDMP"
        assert 0 < count <= 128
        size = path.stat().st_size
        assert directory + count * 12 <= size
        stream.seek(directory)
        entries = [struct.unpack("<III", stream.read(12)) for _ in range(count)]
        for _, length, offset in entries:
            assert offset + length <= size
        by_kind = {kind: (length, offset) for kind, length, offset in entries}
        assert 3 in by_kind  # ThreadListStream: contexts and native stacks
        stream.seek(by_kind[3][1])
        threads = struct.unpack("<I", stream.read(4))[0]
        assert threads > 0
        for _ in range(threads):
            entry = stream.read(48)
            stack_length, stack_rva, context_length, context_rva = struct.unpack_from("<IIII", entry, 32)
            assert stack_rva + stack_length <= size
            assert context_rva + context_length <= size
        if 9 in by_kind:  # Memory64ListStream: verify every memory range fits
            stream.seek(by_kind[9][1])
            ranges, data_offset = struct.unpack("<QQ", stream.read(16))
            total = 0
            for _ in range(ranges):
                _, length = struct.unpack("<QQ", stream.read(16))
                total += length
            assert data_offset + total <= size
        return {"threads": threads, "heap": 9 in by_kind, "streams": sorted(by_kind), "bytes": size}


def prepare_tools(folder):
    cache = Path(os.environ.get("REMOTE_MIC_DIAGNOSTIC_TOOL_CACHE", ROOT / ".build/device-read-tool-20261105"))
    metadata = json.loads((SCRIPTS / "device_read_capture_tools.json").read_text(encoding="utf-8"))
    wheel = cache / metadata["url"].rsplit("/", 1)[-1]
    if not wheel.is_file():
        raise unittest.SkipTest("Pinned diagnostic dependency must be prepared explicitly")
    spec = importlib.util.spec_from_file_location("diagnostic_packager", SCRIPTS / "package_device_read_diagnostics.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    folder.mkdir(parents=True, exist_ok=True)
    package = folder / "tool.zip"
    module.build(package, cache)
    with zipfile.ZipFile(package) as archive:
        archive.extractall(folder)
    return folder / "无线麦设备读取诊断工具/诊断组件"


def run_case(work: Path, tools: Path, **options):
    work.mkdir(parents=True, exist_ok=True)
    config = {"source": str(SCRIPTS / "collect-device-read-report.cmd"), "tools": str(tools), "work": str(work), **options}
    path = work / "case.private.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    result = subprocess.run([str(PS), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "tests/fixtures/device_read_capture_driver.ps1"), "-Config", str(path)], capture_output=True, timeout=65)
    assert result.returncode == 0, result.stdout.decode(errors="replace") + result.stderr.decode(errors="replace")
    return json.loads((work / "result.json").read_text(encoding="utf-8-sig"))


def deny_vm_read(pid: int):
    """Restrict only an owned fixture process, causing a genuine Win32 error 5."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    advapi.SetKernelObjectSecurity.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p]
    handle = kernel.OpenProcess(0x40000, False, pid)
    assert handle
    descriptor = ctypes.c_void_p()
    try:
        assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:(D;;0x0010;;;WD)(A;;GA;;;WD)", 1, ctypes.byref(descriptor), None)
        assert advapi.SetKernelObjectSecurity(handle, 4, descriptor)
    finally:
        if descriptor: kernel.LocalFree(descriptor)
        kernel.CloseHandle(handle)


def process_running(pid: int) -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle: return False
    try:
        code = ctypes.c_uint()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def blocked_socket(tmp_path):
    # The venv redirector starts another Python process: record the true PID.
    source = tmp_path / "native_socket_wait.py"
    source.write_text("import socket,os,sys,json\ns=socket.socket();s.bind(('127.0.0.1',0));s.listen()\nprint(json.dumps({'pid':os.getpid(),'exe':sys.executable}),flush=True)\ns.accept()\n", encoding="utf-8")
    child = subprocess.Popen([sys.executable, "-u", str(source)], stdout=subprocess.PIPE, text=True)
    identity = json.loads(child.stdout.readline())
    # QueryFullProcessImageName is the authority for the venv's actual image.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint)]
    handle = kernel.OpenProcess(0x1001, False, identity["pid"])
    assert handle
    text = ctypes.create_unicode_buffer(32768)
    length = ctypes.c_uint(len(text))
    assert kernel.QueryFullProcessImageNameW(handle, 0, text, ctypes.byref(length))
    identity["exe"] = text.value
    try:
        yield identity
    finally:
        kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        kernel.TerminateProcess(handle, 91)
        kernel.CloseHandle(handle)
        child.wait(timeout=5)
        child.stdout.close()


@contextmanager
def frozen_socketpair_wait(exe: Path, work: Path):
    """Fault only an owned scan: redirect its self-connect to a closed listener.

    The actual CPython socketpair then blocks in native accept, rather than a
    monkeypatched sleep. No firewall, driver, application file or global setting.
    """
    import frida
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]

    class Basic(ctypes.Structure):
        _fields_ = [("user", ctypes.c_int64), ("job", ctypes.c_int64), ("flags", ctypes.c_uint32), ("minimum", ctypes.c_size_t), ("maximum", ctypes.c_size_t), ("active", ctypes.c_uint32), ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint32), ("scheduling", ctypes.c_uint32)]
    class Limits(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]
    job = kernel.CreateJobObjectW(None, None)
    assert job
    limits = Limits(); limits.basic.flags = 0x2000
    assert kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    device = frida.get_local_device()
    pid = None; session = script = None
    injected = threading.Event()
    with socket.socket() as no_listener:
        no_listener.bind(("127.0.0.1", 0))
        port = no_listener.getsockname()[1]
        try:
            pid = device.spawn([str(exe), "--list-remote-devices", str(work / "rows.private.json"), str(work / "diagnostic.private.json")], stdio="pipe", cwd=str(exe.parent))
            handle = kernel.OpenProcess(0x101, False, pid)
            assert handle
            try:
                assert kernel.AssignProcessToJobObject(job, handle)
            finally:
                kernel.CloseHandle(handle)
            session = device.attach(pid)
            script = session.create_script(r'''
const port=PORT_PLACEHOLDER; let redirected=false;
Process.attachModuleObserver({onAdded(module){
 if(module.name.toLowerCase()!=='ws2_32.dll')return;
 Interceptor.attach(module.getExportByName('connect'),{onEnter(args){
  const caller=Process.findModuleByAddress(this.returnAddress);
  if(redirected || caller===null || caller.name.toLowerCase()!=='_socket.pyd')return;
  const address=args[1];if(address.readU16()!==2 || address.add(4).readU8()!==127)return;
  const copy=Memory.alloc(16);copy.writeByteArray(address.readByteArray(16));
  copy.add(2).writeU8(port>>>8);copy.add(3).writeU8(port&255);this.address=copy;args[1]=copy;
  redirected=true;send({fault:'owned_loopback_redirect'});
 }});
}});
'''.replace("PORT_PLACEHOLDER", str(port)))
            script.on("message", lambda message, data: injected.set() if message.get("payload", {}).get("fault") == "owned_loopback_redirect" else None)
            script.load(); device.resume(pid)
            assert injected.wait(10), "Owned native fault was not reached"
            yield pid
        finally:
            if pid is not None:
                try: device.kill(pid)
                except frida.ProcessNotFoundError: pass
            if script is not None:
                try: script.unload()
                except frida.InvalidOperationError: pass
            if session is not None:
                try: session.detach()
                except frida.InvalidOperationError: pass
            kernel.CloseHandle(job)


@unittest.skipUnless(sys.platform == "win32", "Windows diagnostic collector")
class DeviceReadDiagnosticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.evidence = ROOT / ".build/device-read-tool-20261105" / ("tests-" + uuid.uuid4().hex[:8])
        cls.tools = prepare_tools(cls.evidence / "tool 中文 & !")

    def setUp(self):
        self.work = self.evidence / self._testMethodName
        self.work.mkdir(parents=True, exist_ok=True)

    def test_real_native_wait_and_parseable_heap_snapshot(self):
        with blocked_socket(self.work) as identity:
            result = run_case(self.work / "capture", self.tools, mode="sample", target_pid=identity["pid"], exe=identity["exe"], samples=[2000, 6500])
        self.assertEqual(len(result), 2)
        self.assertTrue(all(row["state"] == "captured" for row in result), result)
        capture = self.work / "capture/capture"
        stacks = list(capture.glob("*-stack.json"))
        self.assertEqual(len(stacks), 2)
        for stack in stacks:
            frames = [frame for thread in json.loads(stack.read_text(encoding="utf-8")) for frame in thread["frames"]]
            self.assertTrue(any("accept" in frame["name"].lower() for frame in frames))
            self.assertTrue(all(frame.get("locals") is None for frame in frames))
        dumps = {path.name: read_dump(path) for path in capture.glob("*.dmp")}
        self.assertEqual(len(dumps), 2)
        self.assertTrue(any(row["heap"] for row in dumps.values()))
        self.assertTrue(all(row["dump"]["state"] == "success" for row in result))
        manifest = [json.loads(line) for line in (capture.parent / "capture-manifest.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(manifest), 6)
        for native in capture.glob("*-native.json"):
            data = json.loads(native.read_text(encoding="utf-8"))
            self.assertEqual(data["loopback_tcp"]["state"], "success")
            self.assertTrue(any(row["state"] == 2 for row in data["loopback_tcp"]["connections"]))
        exported = run_case(self.work / "capture", self.tools, mode="export")
        with zipfile.ZipFile(exported["zip"]) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(len(archive.namelist()), len(manifest) + 2)
            report = json.loads(archive.read("report.json").decode("utf-8-sig"))
            self.assertEqual(report["capture_state"], "stacks_captured")
            self.assertEqual(len(report["capture_artifacts"]), 6)
            self.assertNotIn("case.private.json", archive.namelist())
            for row in report["capture_artifacts"]:
                data = archive.read("capture/" + row["file"])
                self.assertEqual(len(data), row["bytes"])
                self.assertEqual(__import__("hashlib").sha256(data).hexdigest(), row["sha256"].lower())

    def test_pid_identity_mismatch_is_rejected(self):
        with blocked_socket(self.work) as identity:
            result = run_case(self.work / "identity", self.tools, mode="mismatch", target_pid=identity["pid"], exe=identity["exe"])
        self.assertEqual(result, {"wrong_exe": False, "wrong_time": False})

    def test_original_frozen_scan_still_exits_normally(self):
        exe = Path(os.environ.get("REMOTE_MIC_DIAGNOSTIC_TEST_EXE", ROOT.parents[2] / ".build/p103/apps/windows/rc003/dist/RemoteMicRC003/无线麦 win版 1.0.103-candidate.103.exe"))
        if not exe.is_file():
            self.skipTest("Original immutable candidate is unavailable")
        result = run_case(self.work / "normal", self.tools, mode="run", exe=str(exe), timeout_ms=30000)
        self.assertEqual(result["state"], "exited")
        self.assertEqual(result["exitCode"], 0)
        self.assertTrue(result["exitConfirmed"])
        self.assertEqual(result["observerErrors"], [])
        self.assertEqual(json.loads((self.work / "normal/diagnostic.private.json").read_text(encoding="utf-8"))["state"], "success")

    def test_full_application_worker_keeps_dependency_and_environment_evidence(self):
        exe = ROOT.parents[2] / ".build/p103/apps/windows/rc003/dist/RemoteMicRC003/无线麦 win版 1.0.103-candidate.103.exe"
        if not exe.is_file():
            self.skipTest("Original immutable candidate is unavailable")
        result = run_case(self.work / "application", self.tools, mode="application", exe=str(exe))
        self.assertEqual(result["state"], "success", result)
        self.assertEqual(result["dependencies"]["missing"], [])
        self.assertGreater(len(result["dependencies"]["files"]), 30)
        self.assertEqual(result["environment"]["checks"][0]["success"], True)
        self.assertIn(result["live_capture"]["state"], ["no_matching_main_window", "finished", "no_scan_observed"])

    @requires_legacy_attach
    def test_actual_frozen_runtime_stuck_before_query_is_captured(self):
        exe = ROOT.parents[2] / ".build/p103/apps/windows/rc003/dist/RemoteMicRC003/无线麦 win版 1.0.103-candidate.103.exe"
        if not exe.is_file(): self.skipTest("Original immutable candidate is unavailable")
        before = __import__("hashlib").sha256(exe.read_bytes()).hexdigest()
        with frozen_socketpair_wait(exe, self.work) as pid:
            result = run_case(self.work / "capture", self.tools, mode="sample", target_pid=pid, exe=str(exe), samples=[2000, 6500])
        self.assertTrue(all(row["state"] == "captured" for row in result), result)
        stacks = list((self.work / "capture/capture").glob("*-stack.json"))
        self.assertEqual(len(stacks), 2)
        frames = [frame for thread in json.loads(stacks[0].read_text(encoding="utf-8")) for frame in thread["frames"]]
        self.assertTrue(any(frame["name"] == "_fallback_socketpair" for frame in frames), frames)
        self.assertTrue(any("accept" in frame["name"].lower() for frame in frames))
        self.assertFalse((self.work / "diagnostic.private.json").exists())
        self.assertEqual(__import__("hashlib").sha256(exe.read_bytes()).hexdigest(), before)

    def test_native_permission_denied_is_recorded(self):
        with blocked_socket(self.work) as identity:
            deny_vm_read(identity["pid"])
            result = run_case(self.work / "denied", self.tools, mode="sample", target_pid=identity["pid"], exe=identity["exe"], samples=[2000, 6500])
        self.assertTrue(all(row["state"] != "captured" for row in result))
        self.assertTrue(any(row.get("dump", {}).get("winerror") == 5 or '"winerror": 5' in json.dumps(row) for row in result), result)

    def test_corrupt_profiler_is_rejected_before_execution(self):
        bad = self.work / "bad tools"
        shutil.copytree(self.tools, bad)
        with (bad / "py-spy.exe").open("ab") as stream: stream.write(b"corrupt")
        with self.assertRaisesRegex(AssertionError, "hash mismatch"):
            run_case(self.work / "bad", bad, mode="mismatch", target_pid=0, exe="unused")

    def test_timeout_preserves_native_snapshot_and_kills_owned_child(self):
        exe = self.work / "event_wait.exe"
        result = run_case(self.work / "timeout", self.tools, mode="run", exe=str(exe), event_fixture=True, timeout_ms=8000)
        self.assertEqual(result["state"], "timeout")
        self.assertTrue(result["exitConfirmed"])
        self.assertEqual(result["observerErrors"], [])
        self.assertFalse(process_running(result["pid"]))
        dumps = list((self.work / "timeout/capture").glob("*.dmp"))
        self.assertGreaterEqual(len(dumps), 1)
        for dump in dumps: read_dump(dump)

    def test_killing_collector_closes_its_child_job(self):
        work = self.work / "interrupted"; work.mkdir()
        config = {"source": str(SCRIPTS / "collect-device-read-report.cmd"), "tools": str(self.tools), "work": str(work), "mode": "run", "exe": str(self.work / "interrupt_wait.exe"), "event_fixture": True, "timeout_ms": 30000}
        path = work / "case.private.json"; path.write_text(json.dumps(config), encoding="utf-8")
        child = subprocess.Popen([str(PS), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "tests/fixtures/device_read_capture_driver.ps1"), "-Config", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        target = None
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not (work / "target.pid").exists(): time.sleep(0.05)
            target = int((work / "target.pid").read_text())
            child.terminate(); child.wait(timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and process_running(target): time.sleep(0.05)
            self.assertFalse(process_running(target))
        finally:
            if child.poll() is None: child.terminate(); child.wait(timeout=5)

    def test_killing_main_tool_also_closes_worker_and_scan(self):
        work = self.work / "master"; work.mkdir()
        nested = work / "nested"; nested.mkdir()
        common = {"source": str(SCRIPTS / "collect-device-read-report.cmd"), "tools": str(self.tools)}
        child_config = nested / "case.private.json"
        child_config.write_text(json.dumps({**common, "work": str(nested), "mode": "run", "exe": str(self.work / "nested_wait.exe"), "event_fixture": True, "timeout_ms": 30000}), encoding="utf-8")
        config = work / "parent.private.json"
        config.write_text(json.dumps({**common, "work": str(work), "mode": "parent", "child_config": str(child_config)}), encoding="utf-8")
        parent = subprocess.Popen([str(PS), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "tests/fixtures/device_read_capture_driver.ps1"), "-Config", str(config)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not (nested / "target.pid").exists(): time.sleep(0.05)
            target = int((nested / "target.pid").read_text())
            parent.terminate(); parent.wait(timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and process_running(target): time.sleep(0.05)
            self.assertFalse(process_running(target))
        finally:
            if parent.poll() is None: parent.terminate(); parent.wait(timeout=5)

    def test_real_early_frozen_exception_is_not_reported_as_success(self):
        exe = ROOT.parents[2] / ".build/p103/apps/windows/rc003/dist/RemoteMicRC003/无线麦 win版 1.0.103-candidate.103.exe"
        if not exe.is_file(): self.skipTest("Original immutable candidate is unavailable")
        result = run_case(self.work / "early", self.tools, mode="run", exe=str(exe), isolated_error=True, timeout_ms=8000)
        self.assertEqual(result["state"], "timeout")  # old windowed bootloader waits on its error dialog
        self.assertTrue(result["errorDialog"])
        self.assertIn("ValueError", result["dialogBody"])
        self.assertEqual(result["observerErrors"], [])
        self.assertTrue(result["exitConfirmed"])
        for path in (self.work / "early/capture").glob("*.dmp"): read_dump(path)

    def test_real_cmd_refuses_non_admin_before_collection(self):
        admin = subprocess.run([str(PS), "-NoProfile", "-NonInteractive", "-Command", "([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)"], capture_output=True, check=True)
        if b"True" in admin.stdout: self.skipTest("Non-admin entry requires a non-admin token")
        command = self.tools.parent / "无线麦设备读取诊断.cmd"
        shell = os.environ.get("COMSPEC", "C:/Windows/System32/cmd.exe")
        result = subprocess.run(f'"{shell}" /d /s /c ""{command}""', input=b"\r\n", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2, (result.stdout + result.stderr).decode(errors="replace"))

    def test_distributed_master_pipeline_exports_all_sections(self):
        import _winapi
        original = ROOT.parents[2] / ".build/p103/apps/windows/rc003/dist/RemoteMicRC003/无线麦 win版 1.0.103-candidate.103.exe"
        if not original.is_file(): self.skipTest("Original immutable candidate is unavailable")
        tool_root = self.tools.parent
        staged_exe = tool_root / original.name
        runtime = tool_root / "程序文件"
        shutil.copy2(original, staged_exe)
        _winapi.CreateJunction(str(original.parent / "程序文件"), str(runtime))
        self.assertEqual(runtime.resolve(), (original.parent / "程序文件").resolve())
        try:
            result = run_case(self.work / "pipeline", self.tools, mode="pipeline", source=str(tool_root / "无线麦设备读取诊断.cmd"))
            with zipfile.ZipFile(result["zip"]) as archive:
                self.assertIsNone(archive.testzip())
                report = json.loads(archive.read("report.json").decode("utf-8-sig"))
                self.assertEqual(report["schema"], "remote_mic_device_read_report_3")
                self.assertEqual(set(report["sections"]), {"system", "context", "winrt", "application"})
                self.assertEqual(report["sections"]["winrt"]["state"], "success", report["sections"]["winrt"])
                self.assertEqual(report["sections"]["application"]["state"], "success", report["sections"]["application"])
                self.assertIn("logs_after_capture", report["sections"]["context"])
                self.assertEqual(report["sections"]["application"]["child"]["exit_code"], 0)
        finally:
            # Remove only the fixture junction itself, never traverse its target.
            runtime.rmdir()
            staged_exe.unlink()

    def test_live_scan_watcher_captures_only_child_and_preserves_parent(self):
        result = run_case(self.work / "live", self.tools, mode="live", exe=str(self.work / "live_scan_fixture.exe"))
        self.assertTrue(result["parent_untouched"])
        self.assertEqual(result["live"]["state"], "finished", result)
        children = result["live"]["scan_processes"]
        self.assertEqual(len(children), 1)
        self.assertNotEqual(children[0]["pid"], children[0]["parent_pid"])
        self.assertGreaterEqual(len(result["live"]["samples"]), 2)
        for sample in result["live"]["samples"]:
            self.assertEqual(sample["pid"], children[0]["pid"])
            self.assertEqual(sample["scope"], "original_gui_child")
            self.assertFalse(sample["owned"])
            self.assertFalse(sample["stack"]["native"])
        dumps = list((self.work / "live/capture").glob("*.dmp"))
        self.assertEqual(len(dumps), 1)
        self.assertFalse(read_dump(dumps[0])["heap"])


if __name__ == "__main__":
    unittest.main()
