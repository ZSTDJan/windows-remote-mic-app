"""Virtual cable setup and buffering for application dictation."""
from __future__ import annotations

from dataclasses import dataclass, field
import time

from . import audio_output
from .audio_playback import SOURCE_SAMPLE_RATE_HZ
from .chromecast_host_activity import CaptureWatch


PROVIDER = "workbuddy"
ENABLED_SETTING = "workbuddy_native_voice_enabled"
START_TIMEOUT_SECONDS = 3.0
_CAPTURE_TAIL_SECONDS = 0.65


@dataclass
class PendingStart:
    watch: CaptureWatch
    samples: list[int] = field(default_factory=list)

    def buffer(self, samples):
        remaining = int(START_TIMEOUT_SECONDS * SOURCE_SAMPLE_RATE_HZ) - len(self.samples)
        self.samples.extend(samples[:remaining])


def cable_selected(settings):
    return audio_output.is_cable_input_endpoint(settings.get("output_endpoint_name") or "")


def wait_for_capture_tail():
    """Let the application consume the final CABLE buffers before ending."""
    time.sleep(_CAPTURE_TAIL_SECONDS)


def _is_cable_capture(endpoint_id):
    # Match both the device description and driver. The display name can be
    # renamed by Windows or by the user and is not present on every endpoint.
    import winreg

    guid = endpoint_id[endpoint_id.rfind("{"):]
    path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{path}\\{guid}\\Properties") as key:
        try:
            description = winreg.QueryValueEx(key, "{a45c254e-df1c-4efd-8020-67d146a850e0},2")[0]
            driver = winreg.QueryValueEx(key, "{b3f8fa53-0004-438e-9003-51a46e139bfc},6")[0]
        except FileNotFoundError:
            return False
    return description == "CABLE Output" and driver == "VB-Audio Virtual Cable"
