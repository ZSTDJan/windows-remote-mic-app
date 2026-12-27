"""Read the identity of a writable edit control without reading its contents."""

from __future__ import annotations

import os
import threading
import time

# A slow/hung accessibility provider must never stall audio, shutdown or later jobs.
_probe_available = threading.BoundedSemaphore(1)
_PROBE_SECONDS = .75


def _identity(auto, target):
    control = auto.GetFocusedControl()
    if (not control or control.ProcessId != target.focus_pid
            or control.ControlType not in (auto.ControlType.EditControl, auto.ControlType.DocumentControl)
            or not control.IsEnabled or not control.HasKeyboardFocus or control.IsPassword):
        return None
    value = control.GetPattern(auto.PatternId.ValuePattern)
    if value:
        if value.IsReadOnly:
            return None
    else:
        pattern = control.GetPattern(auto.PatternId.TextPattern)
        ranges = pattern.GetSelection() if pattern else ()
        if (len(ranges) != 1 or ranges[0].GetAttributeValue(
                auto.TextAttributeId.IsReadOnlyAttribute) is not False):
            return None
    runtime_id = control.GetRuntimeId()
    return tuple(runtime_id) if runtime_id else None


class Probe:
    """Bound the wait for UIA. This thread can only inspect, never type."""

    def __init__(self, target):
        self.identity = None
        self._done = threading.Event()
        self._deadline = time.monotonic() + _PROBE_SECONDS
        if (target is None or os.environ.get("RC003_DISABLE_LIVE_INPUT") == "1"
                or not _probe_available.acquire(blocking=False)):
            self._done.set()
            return
        try:
            threading.Thread(target=self._read, args=(target,), daemon=True,
                             name="LocalVoiceFocus").start()
        except RuntimeError:
            _probe_available.release()
            self._done.set()

    def _read(self, target):
        try:
            import uiautomation as auto
            with auto.UIAutomationInitializerInThread():
                identity = _identity(auto, target)
                if time.monotonic() <= self._deadline:
                    self.identity = identity
        except Exception:
            # Custom editors can refuse UIA or disappear. Never infer editability.
            pass
        finally:
            _probe_available.release()
            self._done.set()

    def result(self):
        if self._done.wait(max(0, self._deadline - time.monotonic())):
            return self.identity
        return None
