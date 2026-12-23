"""Resolve the selected entity/radio and its narrowly scoped voice commands."""
from __future__ import annotations
import asyncio
from contextlib import contextmanager
import hashlib
import queue
import re
import threading
import time
import uuid

from . import chromecast_models as models
from . import raw_input_windows, remote_selection
from .chromecast_models import PNP as _PNP
from .chromecast_pipe_windows import PipeError
from .receiver_startup_errors import DeviceOpenLog
from .chromecast_cleanup import PendingCleanup, finish_cleanup
from .chromecast_voice import capabilities_request, valid_physical_stream_id

# Raw ATT capture is restricted to the verified A layout. Direct WinRT callbacks
# are bound to the discovered characteristic object, so their routing keys can
# use its actual declaration handle without guessing an ATT value handle.
_VERIFIED_VOICE_DECLARATIONS = (0x39, 0x3B, 0x3E)  # TX, audio, control
_VERIFIED_VOICE_VALUES = {0x3C: "audio", 0x3F: "control"}
_VOICE_SERVICE_ID = uuid.UUID("ab5e0001-5a21-4f05-bc7d-af01f617b664")
# Windows may spend seven seconds establishing an unreachable GATT connection.
# The worker keeps processing input/stop while this bounded query is pending.
_VOICE_SERVICE_TIMEOUT = 10
_VOICE_SESSION_TIMEOUT = 5
_PAIRED_BLE_ENDPOINT = re.compile(
    r"BluetoothLE#BluetoothLE([0-9a-f]{2}(?::[0-9a-f]{2}){5})-"
    r"([0-9a-f]{2}(?::[0-9a-f]{2}){5})", re.I,
)


async def _paired_endpoint_on_radio(candidates, radio_id, adapter_from_id):
    # After an adapter swap Windows can retain two AEPs for the selected
    # container. Only interpret the observed local-address/peer-address form.
    endpoints = []
    for candidate in candidates:
        match = _PAIRED_BLE_ENDPOINT.fullmatch(candidate.id)
        if match is None:
            raise PipeError("source_unconfirmed")
        local, peer = (int(address.replace(":", ""), 16) for address in match.groups())
        endpoints.append((candidate, local, peer))
    if len({peer for _, _, peer in endpoints}) != 1:
        raise PipeError("source_unconfirmed")

    try:
        adapter = await asyncio.wait_for(adapter_from_id(radio_id), timeout=5)
        if adapter is None or adapter.device_id != radio_id:
            raise PipeError("source_unconfirmed")
        address = adapter.bluetooth_address
    except (OSError, TimeoutError) as error:
        raise PipeError("source_unconfirmed") from error
    if not 0 < address < 0xFFFFFFFFFFFF:
        raise PipeError("source_unconfirmed")
    matches = [candidate for candidate, local, _ in endpoints if local == address]
    if len(matches) != 1:
        raise PipeError("source_unconfirmed")
    return matches[0]


def supported_path(path):
    match = _PNP.search(path)
    return bool(match and tuple(int(part, 16) for part in match.groups()[:2]) == models.CLASSIC_FAMILY)


def input_handle(entity, *, enumerate_paths=None, resolve=None):
    enumerate_paths = enumerate_paths or raw_input_windows.enumerate_matching_device_paths
    resolve = resolve or remote_selection.raw_path_key
    matches = set()
    paths = enumerate_paths(matches=supported_path)
    if not paths:
        raise PipeError("input_interface_unavailable")
    for path in paths:
        try:
            selected = resolve(path) == entity
        except (remote_selection.SelectionError, OSError):
            continue
        if selected:
            match = _PNP.search(path)
            if match:
                matches.add(tuple(int(part, 16) for part in match.groups()))
    if not matches:
        raise PipeError("input_identity_unconfirmed")
    if len(matches) != 1 or not matches <= models.RAW_ATT_HANDLES.keys():
        raise PipeError("unsupported_layout")
    return models.RAW_ATT_HANDLES[matches.pop()]


class SelectedDevice:
    def __init__(self, entity):
        self.entity = entity
        self.google_tv_input = False
        self.classic_input_model = None
        self.voice_codec = models.CLASSIC_VOICE_CODEC
        self.d_voice = False
        self.changed = threading.Event()
        self.enumerated = threading.Event()
        self.ids = set()
        self.watcher = self.device = None
        self._watcher_stop_requested = False
        self.tokens = []
        self.voice_service = self.voice_tx = None
        self.voice_session = None
        self._voice_session_for_input = False
        self._voice_services = []
        self._voice_cleanup_failed = False
        self._voice_cleanup_pending = None
        self.voice_attributes = {}
        self.input_pending = False
        self.probe_status = -1
        self._voice_events = queue.Queue(maxsize=512)
        self._voice_overflow = threading.Event()
        self._voice_tokens = []
        self._voice_subscribed = []
        self._voice_open = False
        self.voice_queries = []
        self.voice_retryable = False
        self._voice_cache_checked = False
        self.cleanup_observer = None
        self.open_observer = None
        self._cleanup_attempt = 0
        self._cleanup_cycle = 0
        self._cleanup_previous_failed = False
        self._cleanup_current_failed = False
        self._cleanup_first = None
        self._cleanup_emitted = self._cleanup_omitted = 0
        self._cleanup_fault_sent = False

    @staticmethod
    def _cleanup_handle(resource):
        try:
            value = int(resource.attribute_handle)
            return value if 0 <= value <= 65535 else -1
        except Exception:
            return -1

    def _cleanup_emit(self, step, state, *, started=None, error=None, status=-1, handle=-1,
                      outcome=None):
        try:
            self._cleanup_metadata(step, state, started=started, error=error, status=status,
                handle=handle, outcome=outcome)
        except Exception:
            pass  # Metadata construction must not skip the next native release.

    def _cleanup_metadata(self, step, state, *, started=None, error=None, status=-1, handle=-1,
                          outcome=None):
        """Fixed metadata only; never let evidence change native cleanup ownership."""
        from .chromecast_observation import HID_ERROR_TYPES
        if outcome is None:
            outcome = ("none" if state == "begin" else "cancelled" if isinstance(error, asyncio.CancelledError)
                else "timeout" if isinstance(error, TimeoutError) else "os_error" if isinstance(error, OSError)
                else "exception" if error is not None else "status_failed" if status > 0 else "success")
        code = getattr(error, "winerror", None)
        hresult = code & 0xffffffff if type(code) is int else -1
        error_type = type(error).__name__ if error is not None else "none"
        error_type = error_type if error_type in HID_ERROR_TYPES else "other"
        if state == "done" and outcome not in ("none", "success", "history_failed"):
            self._cleanup_current_failed = True
            if self._cleanup_first is None and step != "summary":
                self._cleanup_first = dict(first_step=step, first_outcome=outcome, first_hresult=hresult,
                    first_status=status, first_handle=handle, first_error_type=error_type)
        first = self._cleanup_first or dict(first_step="none", first_outcome="none", first_hresult=-1,
            first_status=-1, first_handle=-1, first_error_type="none")
        row = dict(kind="voice_cleanup", attempt=max(1, self._cleanup_attempt), cycle=self._cleanup_cycle,
            step=step, state=state, outcome=outcome, duration_ms=0 if started is None else
                max(0, min(2147483647, round((time.monotonic() - started) * 1000))),
            hresult=hresult, status=status, handle=handle, error_type=error_type,
            previous_failed=int(self._cleanup_previous_failed), current_failed=int(self._cleanup_current_failed),
            remaining_services=min(65535, len(self._voice_services)), session_owned=int(self.voice_session is not None),
            **first)
        failure = state == "done" and outcome not in ("none", "success", "history_failed") and step != "summary"
        # At most 64 ordinary rows, the first failing operation and two summary
        # rows per cleanup. Large inventories cannot flood the pipe/log writer.
        if step != "summary" and not (failure and not self._cleanup_fault_sent):
            if self._cleanup_emitted >= 64:
                self._cleanup_omitted = min(2147483647, self._cleanup_omitted + 1)
                return
            self._cleanup_emitted += 1
        if failure:
            self._cleanup_fault_sent = True
        row["omitted"] = self._cleanup_omitted
        try:
            if self.cleanup_observer is not None:
                self.cleanup_observer(row)
        except Exception:
            pass

    def _cleanup_begin(self):
        self._cleanup_cycle = min(65535, self._cleanup_cycle + 1)
        self._cleanup_previous_failed = self._voice_cleanup_failed
        self._cleanup_current_failed = False
        self._cleanup_emitted = self._cleanup_omitted = 0
        self._cleanup_fault_sent = False
        self._cleanup_emit("summary", "begin")

    def _cleanup_summary(self):
        self._cleanup_emit("summary", "done", outcome="exception" if self._cleanup_current_failed else
            "history_failed" if self._voice_cleanup_failed else "success")

    @contextmanager
    def _cleanup_operation(self, step, *, handle=-1):
        started = time.monotonic()
        result = {"status": -1}
        self._cleanup_emit(step, "begin", handle=handle)
        try:
            yield result
        except BaseException as error:
            self._cleanup_current_failed = True
            self._cleanup_emit(step, "done", started=started, error=error, handle=handle)
            raise
        else:
            self._cleanup_emit(step, "done", started=started, status=result["status"], handle=handle)

    async def _resolve_input(self):
        # The worker owns the existing 20-second startup deadline and continues
        # consuming stop/heartbeat/selection changes while this task waits.
        try:
            while True:
                if self.changed.is_set():
                    raise PipeError("radio_ambiguous")
                try:
                    return input_handle(self.entity)
                except PipeError as error:
                    if str(error) != "input_interface_unavailable":
                        raise
                    self.input_pending = True
                    await asyncio.sleep(.25)
        finally:
            self.input_pending = False

    async def _resolve_google_tv_input(self):
        from . import google_tv_remote
        # Match the existing startup ownership: the worker keeps servicing
        # stop/selection/parent checks and owns the 20-second deadline. A paired
        # sleeping device may expose its collections only after waking.
        try:
            while True:
                if self.changed.is_set():
                    raise PipeError("radio_ambiguous")
                try:
                    return google_tv_remote.selected_paths(self.entity)
                except (OSError, ValueError) as error:
                    if not (isinstance(error, ValueError)
                            and str(error) == "google_tv_input_unavailable"):
                        raise PipeError("input_identity_unconfirmed") from error
                    self.input_pending = True
                    await asyncio.sleep(.25)
        finally:
            self.input_pending = False

    async def _resolve_classic_input_model(self, info):
        from .chromecast_classic_input import paired_input_model

        try:
            return await paired_input_model(info)
        except PipeError as error:
            if str(error) != "input_interface_unavailable":
                raise
        # Fresh pairing can appear before Windows exposes this device's HID node.
        self._voice_session_for_input = True
        await self._start_voice_session()
        try:
            async with asyncio.timeout(8):
                while not self.changed.is_set():
                    try:
                        return await paired_input_model(info)
                    except PipeError as error:
                        if str(error) != "input_interface_unavailable":
                            raise
                    await asyncio.sleep(.25)
        except TimeoutError:
            raise PipeError("input_interface_unavailable") from None
        raise PipeError("radio_ambiguous")

    async def open(self, *, require_input=True):
        journal = DeviceOpenLog(self.open_observer)
        with journal.operation("open", summary=True):
            with journal.operation("winrt_import"):
                from winrt.windows.devices.bluetooth import BluetoothAdapter, BluetoothLEDevice
                from winrt.windows.devices.enumeration import DeviceInformation
            selector = journal.call("adapter_selector", BluetoothAdapter.get_device_selector)
            self.watcher = journal.call("watcher_create", DeviceInformation.create_watcher_aqs_filter, selector)
            self._watcher_stop_requested = False
            def added(sender, info):
                if self.enumerated.is_set():
                    self.changed.set()
                self.ids.add(info.id)
            self.tokens = [
                ("added", journal.call("watcher_add_added", self.watcher.add_added, added)),
                ("removed", journal.call("watcher_add_removed", self.watcher.add_removed, lambda *_: self.changed.set())),
                ("stopped", journal.call("watcher_add_stopped", self.watcher.add_stopped, lambda *_: self.changed.set())),
                ("enumeration_completed", journal.call("watcher_add_enumeration_completed", self.watcher.add_enumeration_completed, lambda *_: self.enumerated.set())),
            ]
            journal.call("watcher_start", self.watcher.start)
            with journal.operation("adapter_enumeration") as facts:
                for _ in range(160):
                    if self.enumerated.is_set():
                        break
                    await asyncio.sleep(.05)
                facts.update(enumeration_complete=int(self.enumerated.is_set()), adapter_count=len(self.ids),
                    radio_changed=int(self.changed.is_set()))
            with journal.operation("adapter_validate"):
                if not self.enumerated.is_set() or len(self.ids) != 1 or self.changed.is_set():
                    raise PipeError("radio_ambiguous")
                radio_id = next(iter(self.ids))
                self.radio = hashlib.sha256(b"RemoteMic radio v1\0" + radio_id.encode("utf-8")).hexdigest()
            selector = journal.call("paired_selector", BluetoothLEDevice.get_device_selector_from_pairing_state, True)
            with journal.operation("paired_enumerate"):
                infos = await DeviceInformation.find_all_async_aqs_filter_and_additional_properties(selector, ["System.Devices.Aep.ContainerId"])
            selected = []
            with journal.operation("paired_identity_scan", pair_count=0) as facts:
                for info in infos:
                    facts["pair_count"] += 1
                    try:
                        if journal.call("candidate_identity", remote_selection.candidate_key, info, expected=(remote_selection.SelectionError,)) == self.entity:
                            selected.append(info)
                    except remote_selection.SelectionError:
                        continue
                facts["selected_count"] = len(selected)
            if self.changed.is_set():
                raise PipeError("radio_ambiguous")
            if len(selected) > 1:
                with journal.operation("paired_endpoint_select", selected_count=len(selected)):
                    selected = [await _paired_endpoint_on_radio(selected, radio_id, BluetoothAdapter.from_id_async)]
                if self.changed.is_set():
                    raise PipeError("radio_ambiguous")
            if len(selected) != 1:
                raise PipeError("source_unconfirmed")
            from . import google_tv_remote
            name = journal.call("selected_name_read", lambda: selected[0].name).strip().casefold()
            google_tv = name == google_tv_remote.BLUETOOTH_NAME.casefold()
            wait_for_input = False
            if google_tv:
                try:
                    google_tv_remote.selected_paths(self.entity)
                except (OSError, ValueError) as error:
                    if not (isinstance(error, ValueError)
                            and str(error) == "google_tv_input_unavailable"):
                        raise PipeError("input_identity_unconfirmed") from error
                    wait_for_input = True
            elif name != models.CLASSIC_NAME.casefold():
                raise PipeError("source_unconfirmed")
            if require_input:
                if google_tv:
                    raise PipeError("unsupported_layout")  # No guessed raw ATT handle for this model.
                with journal.operation("input_resolve"):
                    self.attribute = await self._resolve_input()
            with journal.operation("ble_from_id"):
                self.device = await BluetoothLEDevice.from_id_async(journal.call("paired_id_read", lambda: selected[0].id))
            with journal.operation("ble_validate", returned_none=int(self.device is None)):
                if self.device is None or journal.call("ble_id_read", lambda: self.device.device_id) != journal.call("paired_id_read", lambda: selected[0].id):
                    raise PipeError("source_unconfirmed")
            if wait_for_input:
                # A missing HID collection cannot be the prerequisite for requesting
                # its Bluetooth connection. This only maintains the already selected
                # paired container: no subscriptions/commands/input until the exact
                # verified collections appear. The worker owns timeout/cancellation.
                self._voice_session_for_input = True
                await self._start_voice_session()
                await self._resolve_google_tv_input()
            if self.changed.is_set():
                raise PipeError("radio_ambiguous")
            if google_tv:
                self.google_tv_input = True
                self.voice_codec = models.GOOGLE_TV_VOICE_CODEC
            elif not require_input:
                with journal.operation("input_resolve"):
                    self.classic_input_model = await self._resolve_classic_input_model(selected[0])

    async def reopen_classic_connection(self):
        from winrt.windows.devices.bluetooth import BluetoothLEDevice
        if (self.classic_input_model is None or self.changed.is_set() or self._voice_open
                or self._voice_services or self._voice_tokens or self.cleanup_pending):
            raise PipeError("source_unconfirmed")
        endpoint = self.device.device_id
        async def release():
            # WinRT Close and MaintainConnection setters are synchronous. An
            # offline peer may keep them blocked beyond the control heartbeat.
            session = self.voice_session
            if session is not None:
                await asyncio.to_thread(setattr, session, "maintain_connection", False)
                await asyncio.to_thread(session.close)
                self.voice_session = None
                self._voice_session_for_input = False
            await asyncio.to_thread(self.device.close)
            self.device = None
        closing = asyncio.create_task(release())
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await closing  # never release a second time while the close is pending
            raise
        self.device = await BluetoothLEDevice.from_id_async(endpoint)
        if self.device is None or self.device.device_id != endpoint or self.changed.is_set():
            raise PipeError("source_unconfirmed")
        self._voice_session_for_input = True
        await self._start_voice_session()

    async def probe(self, marker):
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        result = await self.device.get_gatt_services_for_uuid_with_cache_mode_async(marker, BluetoothCacheMode.UNCACHED)
        self.probe_status = int(result.status)
        services = list(result.services)
        for service in services:
            service.close()
        return int(result.status) == 0, len(services)

    def _connection_status(self):
        try:
            return int(self.device.connection_status)
        except Exception:
            return -1

    def _voice_link(self, step, *, outcome="success", started=None, error=None):
        # Read-only status snapshots. Never request permissions or log device IDs.
        def read(call, maximum):
            if step == "closed":
                return -1  # Owners are released or quarantined during shutdown.
            try:
                value = int(call())
                return value if 0 <= value <= maximum else -1
            except Exception:
                return -1
        code = getattr(error, "winerror", None)
        row = dict(kind="voice_link", step=step, outcome=outcome,
            duration_ms=0 if started is None else max(0, min(2147483647,
                round((time.monotonic() - started) * 1000))),
            hresult=(code & 0xffffffff) if type(code) is int else -1,
            connected=read(self._connection_status, 1),
            device_access=read(lambda: self.device.device_access_information.current_status, 3),
            service_access=read(lambda: self.voice_service.device_access_information.current_status, 3),
            sharing=read(lambda: self.voice_service.sharing_mode, 1),
            service_handle=read(lambda: self.voice_service.attribute_handle, 65535),
            session_status=read(lambda: self.voice_session.session_status, 1),
            maintain=read(lambda: self.voice_session.maintain_connection, 1),
            can_maintain=read(lambda: self.voice_session.can_maintain_connection, 1))
        if len(self.voice_queries) < 16:
            self.voice_queries.append(row)

    async def _start_voice_session(self):
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattSession
        started, outcome, error = time.monotonic(), "success", None
        try:
            self.voice_session = await asyncio.wait_for(
                GattSession.from_device_id_async(self.device.bluetooth_device_id), _VOICE_SESSION_TIMEOUT)
            if self.voice_session is None or not self.voice_session.can_maintain_connection:
                raise PipeError("unsupported_layout")
            self.voice_session.maintain_connection = True
        except BaseException as exc:
            error = exc
            self.voice_retryable = isinstance(exc, TimeoutError)
            outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else (
                "timeout" if isinstance(exc, TimeoutError) else "exception")
            raise
        finally:
            self._voice_link("session_create", outcome=outcome, started=started, error=error)

    async def _wait_voice_session(self):
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattSessionStatus
        started, outcome, error = time.monotonic(), "success", None
        try:
            async with asyncio.timeout(_VOICE_SESSION_TIMEOUT):
                while self.voice_session.session_status != GattSessionStatus.ACTIVE:
                    if self.changed.is_set():
                        raise PipeError("radio_ambiguous")
                    await asyncio.sleep(.05)
        except BaseException as exc:
            error = exc
            self.voice_retryable = isinstance(exc, TimeoutError)
            outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else (
                "timeout" if isinstance(exc, TimeoutError) else "exception")
            raise
        finally:
            self._voice_link("session_active", outcome=outcome, started=started, error=error)

    async def _voice_query(self, step, call, *, cached=False, timeout=5):
        """Keep only bounded interface metadata, never values or exception text."""
        started = time.monotonic()
        row = dict(step=step, cache="cached" if cached else "live", duration_ms=0,
                   connected_before=self._connection_status(), connected_after=-1,
                   outcome="exception", status=-1, protocol_error=-1, hresult=-1, item_count=0, items=[])
        result = None
        try:
            result = await asyncio.wait_for(call(), timeout)
            row["status"] = int(result if isinstance(result, int) else result.status)
            try:
                protocol_error = getattr(result, "protocol_error", None)
                if type(protocol_error) is int and 0 <= protocol_error <= 255:
                    row["protocol_error"] = protocol_error
            except Exception:
                pass
            row["outcome"] = "success" if row["status"] == 0 else "status_failed"
            return result
        except asyncio.CancelledError:
            row["outcome"] = "cancelled"
            raise
        except Exception as error:
            row["outcome"] = "timeout" if isinstance(error, TimeoutError) else (
                "os_error" if isinstance(error, OSError) else "exception")
            code = getattr(error, "winerror", None)
            if type(code) is int:
                row["hresult"] = code & 0xffffffff
            raise
        finally:
            row["connected_after"] = self._connection_status()
            row["duration_ms"] = max(0, min(2147483647, round((time.monotonic() - started) * 1000)))
            try:
                items = list(getattr(result, step, ())) if step in {"services", "characteristics"} else []
                row["item_count"] = min(len(items), 65535)
                for item in items[:32]:
                    row["items"].append(dict(uuid=str(uuid.UUID(str(item.uuid))),
                        handle=int(item.attribute_handle),
                        properties=int(item.characteristic_properties) if step == "characteristics" else -1))
            except Exception:
                pass  # Metadata access cannot change a successful query.
            if len(self.voice_queries) < 16:
                self.voice_queries.append(row)
            if step == "characteristics" and not cached:
                self._voice_link("characteristics", outcome=row["outcome"])

    async def _cached_voice_inventory(self):
        """A once-per-run diagnostic fallback; cached data never enables voice."""
        if self._voice_cache_checked:
            return
        self._voice_cache_checked = True
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        services = []
        try:
            result = await self._voice_query("services", lambda:
                self.device.get_gatt_services_with_cache_mode_async(BluetoothCacheMode.CACHED),
                cached=True, timeout=3)
            services = list(result.services)
            if int(result.status) == 0:
                selected = [s for s in services if s.uuid == _VOICE_SERVICE_ID]
                if len(selected) == 1:
                    await self._voice_query("characteristics", lambda:
                        selected[0].get_characteristics_with_cache_mode_async(BluetoothCacheMode.CACHED),
                        cached=True, timeout=3)
        except Exception:
            pass  # Its failure is already recorded; preserve the live failure.
        finally:
            for service in services:
                try:
                    service.close()
                except Exception:
                    pass  # Cached diagnostic cleanup must not mask the live error.

    async def open_voice(self, *, direct=False, source_ready=None):
        self._cleanup_attempt += 1
        input_session = (direct and self._voice_session_for_input
                         and self.voice_session is not None)
        if not input_session:
            self.voice_queries = []
        self.voice_retryable = False
        self.voice_evidence = dict(step="service", status=-1, tx=-1, audio=-1, control=-1,
            tx_handle=-1, audio_handle=-1, control_handle=-1, service_count=-1, characteristic_count=-1, mtu=-1)
        try:
            if (self._voice_cleanup_failed or (self.voice_session is not None and not input_session)
                    or self._voice_services):
                raise PipeError("cleanup_failed")
            self._voice_session_for_input = False
            if direct and not input_session:
                await self._start_voice_session()
            if source_ready is not None:
                # MaintainConnection can start the Windows connection on its own.
                # Leave the potentially slow live query and subscriptions behind
                # the input gate, including when the capture directory is denied.
                await source_ready.wait()
            await self._discover_voice(direct=direct)
            self._voice_link("ready")
        except BaseException as error:
            self._voice_link("failed", outcome="cancelled" if isinstance(error, asyncio.CancelledError)
                             else "exception", error=error)
            try:
                await self.close_voice()
            except Exception:
                self.voice_retryable = False
            raise

    async def _discover_voice(self, *, direct):
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattCharacteristicProperties, GattWriteOption
        try:
            result = await self._voice_query("services", lambda:
                self.device.get_gatt_services_with_cache_mode_async(BluetoothCacheMode.UNCACHED),
                timeout=_VOICE_SERVICE_TIMEOUT)
        except (TimeoutError, OSError) as error:
            self.voice_retryable = isinstance(error, TimeoutError)
            await self._cached_voice_inventory()
            raise
        services = self._voice_services = list(result.services)
        selected = [service for service in services if service.uuid == _VOICE_SERVICE_ID]
        self.voice_evidence["status"] = int(result.status)
        self.voice_evidence["service_count"] = len(selected)
        if int(result.status) != 0 or len(selected) != 1:
            self.voice_retryable = int(result.status) == 1  # DeviceUnreachable only.
            if self.voice_retryable:
                await self._cached_voice_inventory()
            raise PipeError("unsupported_layout")
        self.voice_service = selected[0]
        if direct:
            await self._wait_voice_session()
        try:
            session = self.voice_session if direct else self.voice_service.session
            self.voice_evidence["mtu"] = int(session.max_pdu_size)
        except Exception:
            pass  # Read-only diagnostic; never create or configure a session.
        self.voice_evidence.update(step="characteristics", status=-1)
        result = await self._voice_query("characteristics", lambda:
            self.voice_service.get_characteristics_with_cache_mode_async(BluetoothCacheMode.UNCACHED))
        discovered = list(result.characteristics)
        characteristics = {str(c.uuid).lower(): c for c in discovered}
        self.voice_evidence["status"] = int(result.status)
        self.voice_evidence["characteristic_count"] = len(characteristics)
        keys = [f"ab5e000{part}-5a21-4f05-bc7d-af01f617b664" for part in (2, 3, 4)]
        if (int(result.status) != 0 or len(characteristics) != len(discovered)
                or not all(key in characteristics for key in keys)):
            raise PipeError("unsupported_layout")
        tx, audio, control = (characteristics[key] for key in keys)
        self.voice_evidence.update(tx=int(tx.characteristic_properties),
                                   audio=int(audio.characteristic_properties), control=int(control.characteristic_properties),
                                   tx_handle=int(tx.attribute_handle), audio_handle=int(audio.attribute_handle),
                                   control_handle=int(control.attribute_handle))
        handles = tuple(int(c.attribute_handle) for c in (tx, audio, control))
        if len(set(handles)) != 3 or not all(0 < h <= 65535 for h in handles):
            raise PipeError("unsupported_layout")
        if direct and not all(h > int(self.voice_service.attribute_handle) for h in handles):
            raise PipeError("unsupported_layout")
        if not direct and handles != _VERIFIED_VOICE_DECLARATIONS:
            raise PipeError("unsupported_layout")
        if direct and any(not (c.characteristic_properties &
                (GattCharacteristicProperties.NOTIFY | GattCharacteristicProperties.INDICATE))
                for c in (audio, control)):
            raise PipeError("unsupported_layout")
        self.voice_tx = tx
        properties = tx.characteristic_properties
        if properties & GattCharacteristicProperties.WRITE:
            self.voice_write_option = GattWriteOption.WRITE_WITH_RESPONSE
        elif properties & GattCharacteristicProperties.WRITE_WITHOUT_RESPONSE:
            self.voice_write_option = GattWriteOption.WRITE_WITHOUT_RESPONSE
        else:
            raise PipeError("unsupported_layout")
        self.voice_attributes = ({handles[1]: "audio", handles[2]: "control"} if direct
                                 else dict(_VERIFIED_VOICE_VALUES))
        if direct:
            from winrt.windows.devices.bluetooth.genericattributeprofile import (
                GattClientCharacteristicConfigurationDescriptorValue as CccdValue,
            )
            # A callback already executing during unsubscribe can finish after reopen.
            # Each subscription generation writes only to its own queue.
            self._voice_events = queue.Queue(maxsize=512)
            self._voice_overflow = threading.Event()
            self._voice_open = True
            for characteristic, attribute, kind in ((audio, handles[1], "audio"), (control, handles[2], "control")):
                self.voice_evidence["step"] = kind + "_subscription"
                self.voice_evidence["status"] = -1
                def notify(_sender, args, attribute=attribute, events=self._voice_events,
                           overflow=self._voice_overflow):
                    if not self._voice_open or events is not self._voice_events:
                        return
                    try:
                        value = bytes(args.characteristic_value)
                        if len(value) > 512:
                            raise ValueError("oversized voice notification")
                        events.put_nowait((attribute, value, time.monotonic()))
                    except Exception:
                        overflow.set()

                token = characteristic.add_value_changed(notify)
                self._voice_tokens.append((characteristic, token))
                properties = characteristic.characteristic_properties
                if properties & GattCharacteristicProperties.NOTIFY:
                    mode = CccdValue.NOTIFY
                elif properties & GattCharacteristicProperties.INDICATE:
                    mode = CccdValue.INDICATE
                else:
                    raise PipeError("unsupported_layout")
                # A timed-out write may already have enabled the remote CCCD.
                # Include every attempted subscription in bounded cleanup.
                self._voice_subscribed.append(characteristic)
                status = await self._voice_query(self.voice_evidence["step"], lambda:
                    characteristic.write_client_characteristic_configuration_descriptor_async(mode))
                self.voice_evidence["status"] = int(status)
                if int(status) != 0:
                    raise PipeError("voice_subscribe_failed")
        self.voice_evidence["step"] = "ready"

    def poll_voice(self):
        if self._voice_overflow.is_set():
            raise PipeError("capture_lost")
        events = []
        for _ in range(128):
            try:
                events.append(self._voice_events.get_nowait())
            except queue.Empty:
                break
        return events

    def _can_retire_disconnected_voice(self):
        # On either verified transport, both native owners must independently
        # report a closed connection. Unknown/stale-active state uses normal
        # remote unsubscribe. This does not prove a microphone has stopped;
        # that separate proof is required from the recording owner below.
        supported = (self.google_tv_input and self.voice_codec == 1) or self.classic_input_model is not None
        if not supported or self._voice_cleanup_failed:
            return False
        try:
            return self._connection_status() == 0 and int(self.voice_session.session_status) == 0
        except Exception:
            return False

    async def close_voice(self, *, disconnected_idle=False, disconnected_link=False):
        if self.cleanup_pending:
            raise PipeError("cleanup_failed")
        self._cleanup_begin()
        self._voice_open = False
        tokens, self._voice_tokens = self._voice_tokens, []
        subscribed, self._voice_subscribed = self._voice_subscribed, []
        failed = False
        for characteristic, token in tokens:
            try:
                with self._cleanup_operation("callback_remove", handle=self._cleanup_handle(characteristic)):
                    characteristic.remove_value_changed(token)
            except Exception:
                failed = True
        try:
            if subscribed and (
                (disconnected_link is True and isinstance(self.classic_input_model, tuple))
                or (disconnected_idle is True and self._can_retire_disconnected_voice())
            ):
                # The input receiver proved its old connection was lost, or
                # both native link owners are closed and the mic was idle.
                # Retire the local subscription. The next connection will
                # discover and subscribe again using fresh native owners.
                for characteristic in subscribed:
                    self._cleanup_emit("subscription_retire", "done",
                                       handle=self._cleanup_handle(characteristic))
            elif subscribed:
                with self._cleanup_operation("subscription_api"):
                    from winrt.windows.devices.bluetooth.genericattributeprofile import (
                        GattClientCharacteristicConfigurationDescriptorValue as CccdValue,
                    )
                for characteristic in subscribed:
                    try:
                        with self._cleanup_operation("subscription_disable", handle=self._cleanup_handle(characteristic)) as evidence:
                            task = asyncio.ensure_future(
                                characteristic.write_client_characteristic_configuration_descriptor_async(CccdValue.NONE))
                            try:
                                status = await finish_cleanup(task)
                            except PendingCleanup:
                                self._voice_cleanup_pending = task
                                raise
                            evidence["status"] = int(status)
                        if int(status) != 0:
                            failed = True
                    except Exception:
                        failed = True
                        if self.cleanup_pending:
                            break  # No more native calls under an unsettled write.
        except asyncio.CancelledError:
            failed = True
            raise
        finally:
            if self.cleanup_pending:
                failed = True  # Keep the task and native owners until process exit.
            else:
                failed = not self._release_voice_resources() or failed
            self._cleanup_current_failed = self._cleanup_current_failed or failed
            self._voice_cleanup_failed = failed or self._voice_cleanup_failed
            self._voice_link("closed", outcome="exception" if self._voice_cleanup_failed else "success")
            self._cleanup_summary()
        if self._voice_cleanup_failed:
            raise PipeError("cleanup_failed")

    @property
    def cleanup_pending(self):
        # Once the deadline is exceeded this owner is quarantined. A later Task
        # cancellation/result must not turn it into a reusable native session.
        return self._voice_cleanup_pending is not None

    def can_retry_voice_reopen(self, error):
        """Retry a transient link failure only after its native owners were released."""
        return (not self.cleanup_pending and not self._voice_cleanup_failed
                and self.voice_session is None and not self._voice_services
                and (self.voice_retryable or isinstance(error, (ConnectionError, TimeoutError))
                     or self.voice_evidence.get("status") == 1))  # GattCommunicationStatus.Unreachable

    def _release_voice_resources(self):
        if self.cleanup_pending:
            return False
        self.d_voice = False
        self._voice_open = False
        self.voice_tx = None
        self.voice_attributes = {}
        failed_services = []
        session = self.voice_session
        ok = True
        for service in self._voice_services:
            try:
                with self._cleanup_operation("service_close", handle=self._cleanup_handle(service)):
                    service.close()
            except Exception:
                ok = False
                failed_services.append(service)
        # Failed closes remain owned so final worker cleanup can try again.
        self._voice_services = failed_services
        if not any(service is self.voice_service for service in failed_services):
            self.voice_service = None
        if session is not None:
            try:
                with self._cleanup_operation("session_release"):
                    session.maintain_connection = False
            except Exception:
                ok = False
            try:
                with self._cleanup_operation("session_close"):
                    session.close()
            except Exception:
                ok = False
            else:
                self.voice_session = None
        if self.voice_session is None:
            self._voice_session_for_input = False
        while not self._voice_events.empty():
            try:
                self._voice_events.get_nowait()
            except queue.Empty:
                break
        self._voice_overflow.clear()
        return ok

    async def select_d_voice(self, classic_reply):
        """Check the live DIS on this open link only, after the first timeout."""
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        if (not self._voice_open or self.voice_codec != models.CLASSIC_VOICE_CODEC
                or not models.d_voice_candidate(self.classic_input_model, self.voice_evidence)):
            return False

        def bluetooth_uuid(value):
            return uuid.UUID(f"0000{value:04x}-0000-1000-8000-00805f9b34fb")

        services = [s for s in self._voice_services if s.uuid == bluetooth_uuid(0x180A)]
        if len(services) != 1:
            return False
        cache = BluetoothCacheMode.UNCACHED
        tx = self.voice_tx
        try:
            async with asyncio.timeout(5):
                result = await services[0].get_characteristics_with_cache_mode_async(cache)
                if int(result.status) != 0:
                    return False
                fields = list(result.characteristics)
                for field, expected in models.D_VOICE_INFO.items():
                    if classic_reply.is_set() or self.changed.is_set():
                        return False
                    matches = [c for c in fields if c.uuid == bluetooth_uuid(field)]
                    if len(matches) != 1:
                        return False
                    value = await matches[0].read_value_with_cache_mode_async(cache)
                    if int(value.status) != 0 or bytes(value.value).rstrip(b"\0") != expected:
                        return False
        except (OSError, RuntimeError, TypeError, ValueError):
            return False  # An optional identity read cannot disable classic retries.
        if (classic_reply.is_set() or self.changed.is_set() or not self._voice_open
                or tx is None or tx is not self.voice_tx or self._connection_status() != 1):
            return False
        self.d_voice = True
        return True

    async def write_voice(self, command):
        from winrt.windows.devices.bluetooth import BluetoothConnectionStatus
        from winrt.windows.storage.streams import DataWriter
        physical_only = getattr(self, "d_voice", False) is True
        if (self.changed.is_set() or self.voice_tx is None
                or self.device.connection_status != BluetoothConnectionStatus.CONNECTED
                or not isinstance(command, bytes)):
            raise PipeError("invalid_voice_command")
        if command != capabilities_request(self.voice_codec, physical_only=physical_only):
            if len(command) != 2:
                raise PipeError("invalid_voice_command")
            opcode, stream = command
            physical_stream = valid_physical_stream_id(stream, codec=self.voice_codec)
            if physical_only:
                allowed = opcode == 13 and physical_stream
            else:
                allowed = ((opcode == 12 and stream == 0)
                           or (opcode in (13, 14) and (stream == 0 or physical_stream)))
            if not allowed:
                raise PipeError("invalid_voice_command")
        writer = DataWriter()
        try:
            writer.write_bytes(command)
            result = await asyncio.wait_for(self.voice_tx.write_value_with_result_and_option_async(
                writer.detach_buffer(), self.voice_write_option), 3)
            if int(result.status) != 0:
                error = PipeError("voice_write_failed")
                error.gatt_status = int(result.status)
                try:
                    if result.protocol_error is not None:
                        error.protocol_error = int(result.protocol_error)
                except Exception:
                    pass
                raise error
        finally:
            writer.close()

    def close(self):
        if self.cleanup_pending:
            raise PipeError("cleanup_failed")
        self._cleanup_begin()
        first_error = None
        try:
            clean = self._release_voice_resources()
            self._cleanup_current_failed = self._cleanup_current_failed or not clean
            if self.watcher:
                watcher = self.watcher
                remaining_tokens = []
                for name, token in self.tokens:
                    try:
                        with self._cleanup_operation("watcher_remove"):
                            getattr(watcher, "remove_" + name)(token)
                    except Exception as error:
                        remaining_tokens.append((name, token))
                        if first_error is None:
                            first_error = error
                self.tokens = remaining_tokens
                if not self._watcher_stop_requested:
                    try:
                        with self._cleanup_operation("watcher_stop"):
                            watcher.stop()
                    except Exception as error:
                        if first_error is None:
                            first_error = error
                    else:
                        self._watcher_stop_requested = True
                if self._watcher_stop_requested and not self.tokens:
                    self.watcher = None
            if self.device:
                try:
                    with self._cleanup_operation("device_close"):
                        self.device.close()
                except Exception as error:
                    if first_error is None:
                        first_error = error
                else:
                    self.device = None
            # A failed native release must not skip independent resources or
            # lose their ownership. Preserve failure even if a later cleanup
            # succeeds, so the worker cannot falsely announce a clean restart.
            self._voice_cleanup_failed = self._voice_cleanup_failed or not clean or first_error is not None
            if first_error is not None:
                raise first_error
            if self._voice_cleanup_failed:
                raise PipeError("cleanup_failed")
        finally:
            self._cleanup_summary()
