"""Short-lived device-page microphone check. Only request metadata and a boolean cross processes."""

from dataclasses import dataclass
import json
from pathlib import Path
import time
from uuid import uuid4


WAIT_SECONDS = 15
_RESULT_GRACE_SECONDS = 2
_REQUEST_STALE_GRACE_SECONDS = 1
_REQUEST_FILE = "device-mic-test-request.json"
_RESULT_FILE = "device-mic-test-result.json"


@dataclass(frozen=True)
class Request:
    token: str
    device: str
    started: float

    def accepting_audio(self) -> bool:
        return time.monotonic() < self.started + WAIT_SECONDS

    def result_due(self) -> bool:
        return time.monotonic() >= self.started + WAIT_SECONDS + _RESULT_GRACE_SECONDS


def _read(root: Path, name: str) -> dict:
    try:
        with (root / name).open("rb") as stream:
            payload = json.loads(stream.read(512))
        return payload if isinstance(payload, dict) else {}
    except (OSError, UnicodeError, ValueError):
        return {}


def _write(root: Path, name: str, value: dict) -> None:
    target = root / name
    temporary = root / ("." + name + "." + uuid4().hex)
    try:
        temporary.write_text(json.dumps(value), encoding="utf-8")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def begin(root: Path, device: str) -> Request:
    request = Request(uuid4().hex, device, time.monotonic())
    root.mkdir(parents=True, exist_ok=True)
    _write(root, _REQUEST_FILE, vars(request))
    return request


def pending(root: Path, device: str, connected_at: float) -> Request | None:
    """Keep the press with the test until the UI consumes the result or times out."""
    payload = _read(root, _REQUEST_FILE)
    token, started = payload.get("token"), payload.get("started")
    if (payload.get("device") != device or not isinstance(token, str) or len(token) != 32
            or type(started) not in (int, float)
            or not connected_at <= started <= time.monotonic()
            < started + WAIT_SECONDS + _RESULT_GRACE_SECONDS + _REQUEST_STALE_GRACE_SECONDS):
        return None
    return Request(token, device, started)


def poll(root: Path, request: Request) -> bool | None:
    result = _read(root, _RESULT_FILE)
    if result.get("token") != request.token:
        return None
    passed = result.get("passed")
    return passed if type(passed) is bool else None


def finish(root: Path, request: Request, passed: bool) -> None:
    if _read(root, _REQUEST_FILE).get("token") != request.token or poll(root, request) is not None:
        return
    try:
        _write(root, _RESULT_FILE, {"token": request.token, "passed": passed})
    except OSError:
        pass


def cancel(root: Path, request: Request) -> None:
    for name in (_REQUEST_FILE, _RESULT_FILE):
        if _read(root, name).get("token") == request.token:
            try:
                (root / name).unlink(missing_ok=True)
            except OSError:
                pass
