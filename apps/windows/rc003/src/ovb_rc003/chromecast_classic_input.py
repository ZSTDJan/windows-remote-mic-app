"""Windows input for verified Chromecast A and B, bound anew on every connection."""
from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import struct
import sys
import time
import uuid

from . import chromecast_models, remote_layout
from .chromecast_buttons import ButtonReceiver, PROBE_RESPONSE
from .chromecast_cleanup import PendingCleanup, finish_cleanup
from .chromecast_etw_windows import Capture, sensitive_logging_enabled
from .chromecast_pipe_windows import PipeError
from .chromecast_worker import _probe_source

_CLOCK_TICK = time.get_clock_info("monotonic").resolution
_LINK_OPERATION_TIMEOUT = 10
_LINK_PROBE_INTERVAL = 2
_LINK_REOPEN_INTERVAL = 15
_LINK_MAX_REOPENS = 2
_REPLY_GRACE = 2.0
# Existing receiver fixtures use these tuples as the paired identity.
_A_MODEL = chromecast_models.A.pnp
_B_MODEL = chromecast_models.B.pnp
_CONSUMER_CODES = {
    usage: remote_layout.CHROMECAST_REPORT_CODES[button]
    for button, usage in remote_layout.CHROMECAST_CONSUMER_USAGES.items()
}


def _private_report(value):
    # The selected A report may omit padding, with or without HID report ID 1.
    # Keep the existing key whitelist and neutral checks after normalization.
    if len(value) == 2 and value[0] == 1:
        value = value[1:]
    return value + bytes(7) if len(value) == 1 else value


def _consumer_report(value):
    if len(value) != 2:
        return b""
    usage = int.from_bytes(value, "little")
    code = _CONSUMER_CODES.get(usage) if usage else 0
    return b"" if code is None else bytes([code]) + bytes(7)


async def paired_input_model(info):
    # Non-present device nodes keep the pairing identity when Windows removes
    # the active HID collection. This selects a transport, never authorizes input.
    from winrt.system import unbox_guid
    from winrt.windows.devices.enumeration import DeviceInformation, DeviceInformationKind
    container = unbox_guid(info.properties["System.Devices.Aep.ContainerId"])
    selector = 'System.Devices.ContainerId:="{' + str(container) + '}"'
    nodes = await DeviceInformation.find_all_async_with_kind_aqs_filter_and_additional_properties(
        selector, [], DeviceInformationKind.DEVICE)
    models = {tuple(int(part, 16) for part in match.groups())
              for node in nodes if (match := chromecast_models.PNP.search(node.id))}
    if not models:
        raise PipeError("input_interface_unavailable")
    if len(models) != 1:
        raise PipeError("input_identity_unconfirmed")
    model = models.pop()
    return model if model in chromecast_models.CLASSIC_MODELS else None


async def live_input_attribute(device, paired_model, observe):
    """None means the selected endpoint is temporarily unreachable."""
    from winrt.windows.devices.bluetooth import BluetoothCacheMode
    from winrt.windows.devices.bluetooth.genericattributeprofile import GattCommunicationStatus
    from winrt.windows.storage.streams import DataReader
    uncached = BluetoothCacheMode.UNCACHED
    service_id = uuid.UUID("0000180a-0000-1000-8000-00805f9b34fb")
    pnp_id = uuid.UUID("00002a50-0000-1000-8000-00805f9b34fb")
    observe("service")
    result = await device.get_gatt_services_for_uuid_with_cache_mode_async(service_id, uncached)
    observe("service", int(result.status))
    services = list(result.services)
    try:
        if result.status == GattCommunicationStatus.UNREACHABLE:
            return None
        if result.status != GattCommunicationStatus.SUCCESS or len(services) != 1:
            raise PipeError("classic_device_info_unavailable")
        observe("characteristic")
        result = await services[0].get_characteristics_for_uuid_with_cache_mode_async(pnp_id, uncached)
        observe("characteristic", int(result.status))
        if result.status == GattCommunicationStatus.UNREACHABLE:
            return None
        if result.status != GattCommunicationStatus.SUCCESS or len(result.characteristics) != 1:
            raise PipeError("classic_device_info_unavailable")
        observe("identity_value")
        result = await result.characteristics[0].read_value_with_cache_mode_async(uncached)
        observe("identity_value", int(result.status))
        if result.status == GattCommunicationStatus.UNREACHABLE:
            return None
        if result.status != GattCommunicationStatus.SUCCESS or result.value.length != 7:
            raise PipeError("classic_device_info_unavailable")
        reader = DataReader.from_buffer(result.value)
        raw = bytes(reader.read_byte() for _ in range(7))
        reported_model = tuple(int.from_bytes(raw[i:i+2], "little") for i in (1, 3, 5))
        layout = chromecast_models.CLASSIC_MODELS.get(reported_model)
        if reported_model != paired_model or layout is None:
            observe("identity_mismatch", 0)
            raise PipeError("input_identity_unconfirmed")
        if raw[0] != layout.vendor_id_source:
            observe("identity_mismatch", 0)
            raise PipeError("input_identity_unconfirmed")
        return layout.input_attribute
    finally:
        for service in services:
            service.close()


class ChromecastClassicInput:
    def __init__(self, device, identity, *, observation=None, bound_keyboard=None):
        self.device = device
        self.identity = identity
        self.observation = observation
        self.capture = self.source = self.starting = None
        self.capture_owner = None
        self.pending = deque()
        self.reports = []
        self.waiting_for_link = False
        self.preparing_link = True
        self.voice_summary = None
        self.bound_keyboard = bound_keyboard
        self.driver = None
        self._pending_reply = None

    async def confirm_reception(self):
        """Check the rebound capture with a fresh uncached query, without taking over poll()."""
        reply = asyncio.Event()
        self._pending_reply = (time.monotonic(), reply)
        try:
            marker = uuid.uuid4()
            if self.observation is None:
                success, services = await self.device.probe(marker)
            else:
                success, services = await _probe_source(self.device, marker, self.observation)
            if not success:
                # Only Unreachable is a link failure. Do not retry denied or
                # ambiguous queries as if the capture had simply gone silent.
                if getattr(self.device, "probe_status", None) == 1:
                    raise PipeError("source_timeout")
                raise PipeError("source_query_failed")
            if services != 0:
                raise PipeError("source_query_failed")
            # WinRT completion alone does not prove that the capture still sees RX.
            await asyncio.wait_for(reply.wait(), _REPLY_GRACE)
        except TimeoutError:
            raise PipeError("source_timeout") from None
        except PermissionError:
            raise PipeError("permission_required") from None
        finally:
            self._pending_reply = None

    async def _wait_for_link(self):
        last_record = None
        connected = session = -1
        reopens = 0

        def evidence(state, *, phase="none", status=-1, outcome="none"):
            nonlocal last_record
            row = dict(state=state, connected=connected, session=session, phase=phase,
                       status=status, outcome=outcome, reopens=reopens)
            if self.observation is not None and row != last_record:
                self.observation.classic_link(**row)
                last_record = row

        async def operation(call, phase):
            try:
                return await finish_cleanup(asyncio.create_task(call), timeout=_LINK_OPERATION_TIMEOUT)
            except PendingCleanup:
                evidence("failed", phase=phase, outcome="cleanup_pending")
                raise
            except TimeoutError:
                evidence("failed", phase=phase, outcome="timeout")
                raise PipeError("classic_link_unconfirmed") from None
            except asyncio.CancelledError:
                evidence("cancelled", phase=phase)
                raise
            except Exception:
                evidence("failed", phase=phase, outcome="error")
                raise

        self.device._voice_session_for_input = True
        if self.device.voice_session is None:
            await operation(self.device._start_voice_session(), "session")
        refresh_at = None
        offline_since = None
        next_probe = 0.0
        request_connection = True
        link_snapshot = None
        phase, status = "none", -1

        def observe(step, value=-1):
            nonlocal phase, status
            phase, status = step, value

        while True:
            if self.device.changed.is_set():
                raise PipeError("radio_ambiguous")
            connected = self.device._connection_status()
            try:
                session = int(self.device.voice_session.session_status)
            except (AttributeError, OSError, RuntimeError):
                session = -1
            now = time.monotonic()
            self.waiting_for_link = connected == 0 and session == 0
            if (connected, session) != link_snapshot:
                link_snapshot = connected, session
                evidence("waiting" if self.waiting_for_link else "checking")
            if self.waiting_for_link:
                if offline_since is None:
                    offline_since = now
            else:
                if offline_since is not None:
                    if refresh_at is not None:
                        refresh_at += now - offline_since
                    offline_since = None
                if refresh_at is None:
                    refresh_at = now + _LINK_REOPEN_INTERVAL
                elif now >= refresh_at:
                    if reopens >= _LINK_MAX_REOPENS:
                        evidence("failed", phase=phase, status=status, outcome="retries_exhausted")
                        raise PipeError("classic_device_info_unavailable" if connected == 1
                                        else "classic_link_unconfirmed")
                    reopens += 1
                    evidence("reopening", phase="reopen")
                    connected = session = -1
                    link_snapshot = None
                    await operation(self.device.reopen_classic_connection(), "reopen")
                    evidence("checking", phase="reopen", outcome="success")
                    refresh_at = time.monotonic() + _LINK_REOPEN_INTERVAL
                    request_connection = True
                    continue  # Re-read Windows link state on the new session.
            if request_connection or ((connected == 1 or session == 1) and now >= next_probe):
                # The first uncached request can initiate I/O before Windows
                # reports a wake. A sleeping link then waits on MaintainConnection.
                request_connection = False
                observe("service")
                try:
                    attribute = await finish_cleanup(asyncio.create_task(live_input_attribute(
                        self.device.device, self.device.classic_input_model, observe)),
                        timeout=_LINK_OPERATION_TIMEOUT)
                except PendingCleanup as error:
                    evidence("failed", phase=phase, status=status, outcome="cleanup_pending")
                    if asyncio.current_task().cancelling():
                        raise
                    raise PendingCleanup(error.task, reason="classic_link_query_timeout") from None
                except TimeoutError:
                    evidence("probe", phase=phase, status=status, outcome="timeout")
                except asyncio.CancelledError:
                    evidence("cancelled", phase=phase, status=status)
                    raise
                except Exception as error:
                    evidence("failed", phase=phase, status=status, outcome="error")
                    if (connected != 1 and isinstance(error, PipeError)
                            and str(error) == "classic_device_info_unavailable"):
                        raise PipeError("classic_link_unconfirmed") from None
                    raise
                else:
                    if attribute is not None:
                        connected = self.device._connection_status()
                        if connected == 1:
                            evidence("ready", phase=phase, status=status, outcome="success")
                            return attribute
                        evidence("probe", phase=phase, status=status, outcome="link_changed")
                    else:
                        evidence("probe", phase=phase, status=status, outcome="unreachable")
                next_probe = time.monotonic() + _LINK_PROBE_INTERVAL
            await asyncio.sleep(.5)

    async def start(self):
        self.starting = asyncio.current_task()
        if self.bound_keyboard is None and not sensitive_logging_enabled():
            raise PipeError("sensitive_logging_disabled")
        attribute = await self._wait_for_link()
        self.waiting_for_link = False
        self.preparing_link = False
        if self.observation is not None:
            self.observation.stage("classic_link_ready")
        layout = chromecast_models.CLASSIC_MODELS[self.device.classic_input_model]
        if self.bound_keyboard is not None:
            from .chromecast_quarbor_input import ChromecastQuarborInput, decode_bound_report

            self.driver = ChromecastQuarborInput(self.bound_keyboard, lambda raw: decode_bound_report(layout.tag, raw))
            await asyncio.to_thread(self.driver.start)
            if not self.source_alive():
                raise PipeError("source_unconfirmed")
            # The paired WinRT link carries voice even if the installed keyboard
            # endpoint did not open. Do not tear down voice for missing ordinary input.
            self.reports.append(("hook_ready", "", time.monotonic()))
            return
        consumer_input = layout.consumer_input
        normalize = _consumer_report if consumer_input else _private_report
        self.source = ButtonReceiver(self.identity.entity, self.identity.generation, self.device.radio,
                                     time.monotonic(), observation=self.observation, on_input_report=self._report,
                                     normalize_input_report=normalize,
                                     recover_in_place_report_sizes=(2,) if consumer_input else (1, 2, 8),
                                     on_diagnostic=self._input_diagnostic)
        # Some Win10 builds and Win11 22000 can omit outgoing ACL from 402.
        # Keep 402 active and supplement only this startup request with 263.
        acl_write_probe = None
        if sys.platform == "win32":
            windows_build = sys.getwindowsversion().build
            if windows_build in (17763, 22000) or 19041 <= windows_build <= 19045:
                acl_write_probe = self.source.probe_request
        self.capture = Capture(self.identity.generation, acl_write_probe=acl_write_probe)
        loop = asyncio.get_running_loop()
        if self.observation is not None:
            # The receive loop assigns the sequence of all worker messages.
            self.capture.observe = lambda row: loop.call_soon_threadsafe(self.observation._send, row)
        # The Windows mutex acquired by start must be released on its owning
        # thread, including when a pending start is cancelled by the UI.
        self.capture_owner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chromecast-classic-capture")
        await loop.run_in_executor(self.capture_owner, self.capture.start)
        # The request and reply can reach the capture queue before WinRT
        # returns. Keep reading them within the normal packet age bound.
        drain = asyncio.create_task(self._wait_for_source())
        try:
            if self.observation is not None:
                success, services = await _probe_source(self.device, self.source.marker, self.observation)
            else:
                success, services = await self.device.probe(self.source.marker)
            self.source.api_result(self.identity.entity, self.identity.generation, success=success,
                                   services=services, input_attribute=attribute, now=time.monotonic())
            await drain
        finally:
            if not drain.done():
                drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)
        if acl_write_probe is not None:
            await loop.run_in_executor(self.capture_owner, self.capture.finish_source_probe)
        self.source.observe_source("ready")
        self.reports.insert(0, ("hook_ready", "", time.monotonic()))

    async def _wait_for_source(self):
        while not self.source.ready:
            self._drain()
            if not self.source.ready:
                await asyncio.sleep(.025)

    def _report(self, value, stamp):
        self.reports.append(("report", value.hex(), stamp))

    def _input_diagnostic(self, reason, details):
        self.reports.append((reason, details, self.source.last_source_time))

    def _other_rx_message(self, kind, data):
        # Voice is delivered by the selected WinRT subscription. An unrelated
        # complete ATT response/notification must not set the input clock.
        source = self.source
        if kind != 3 or not source.ready or len(data) < 9:
            return False
        flags, acl_size, att_size, cid = struct.unpack_from("<HHHH", data)
        if (flags not in (source.handle, source.handle | 0x2000)
                or (kind, source.handle) in source.assembler.fragments or cid != 4
                or acl_size != len(data) - 4 or att_size != len(data) - 8):
            return False
        if data[8] in (0x1b, 0x1d):
            return att_size >= 3 and int.from_bytes(data[9:11], "little") != source.attribute
        return True

    def _drain(self):
        if not self.pending and not self.source.stopped:
            self.pending.extend(self.capture.poll())
        voice_summary = self.voice_summary
        if voice_summary is not None:
            voice_summary.accept_layout()
        while self.pending and not self.source.stopped:
            row = self.pending[0]
            kind, data, stamp = row[:3]
            if self._other_rx_message(kind, data):
                self.pending.popleft()
                # _other_rx_message already verified direction, handle and lengths.
                if self._pending_reply is not None and data[8:] == PROBE_RESPONSE:
                    started, reply = self._pending_reply
                    if stamp >= started - _CLOCK_TICK:
                        reply.set()
                if voice_summary is not None:
                    voice_summary.feed(self.source.handle, kind, data, stamp)
                continue
            received = time.monotonic()
            # ETW wall time and the Python 3.12 Windows tick clock are sampled
            # separately. Wait for the next tick without rewriting an event's time.
            if 0 < stamp - received <= _CLOCK_TICK:
                break
            self.pending.popleft()
            if voice_summary is not None and self.source.ready:
                voice_summary.feed(self.source.handle, kind, data, stamp)
            self.source.feed(self.device.radio, self.identity.generation, kind, data, stamp,
                             received_at=received, capture_details=row[3] if len(row) == 4 else None)
        self.source.advance(time.monotonic())
        if self.source.stopped:
            reason = self.source.reason
            raise PipeError("capture_lost" if reason == "connection_changed" else reason)

    def report_capture_flow(self):
        if self.driver is not None and self.observation is not None:
            self.driver.report_flow(self.observation, final=True)
        if self.capture is not None and self.observation is not None:
            # Called on the worker event loop after native capture has closed.
            self.capture.report_flow(emit=self.observation._send)

    def poll(self):
        if self.driver is None:
            self._drain()
        else:
            if not self.source_alive():
                raise PipeError("capture_lost")
            self.reports.extend(self.driver.poll())
            if self.observation is not None:
                self.driver.report_flow(self.observation)
        reports, self.reports = self.reports, []
        return reports

    def source_alive(self):
        return self.device._connection_status() == 1 and not self.device.changed.is_set()

    def abort_start(self):
        if self.driver is not None:
            self.driver.abort_start()
        if self.starting is not None and not self.starting.done():
            self.starting.cancel()

    def close(self, *, diagnostic=None):
        if self.driver is not None and not self.driver.close():
            return False
        if self.capture_owner is not None:
            try:
                self.capture_owner.submit(self.capture.stop).result()
            finally:
                self.capture_owner.shutdown()
                self.capture_owner = None
        self.pending.clear()
        self.reports.clear()
        return True
