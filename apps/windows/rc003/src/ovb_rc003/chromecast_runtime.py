"""Chromecast service lifecycle; receiver ownership stays in Client.

Application services provide shared input and status operations. This owner keeps
its receiver and voice host until both confirm cleanup, preserving switch safety.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Any
from . import bridge_runtime_status, dev_session, diagnostic_trace
from .chromecast_buttons import HidButtonReceiver
from .chromecast_channel import RECOVERY_DELAYS

_RAW_RETURN_GRACE = .2


@dataclass(frozen=True)
class RuntimeServices:
    selected_key: Callable[[], str]
    logger: Any
    create_voice_host: Callable
    set_input_state: Callable
    publish_status: Callable
    start_input: Callable
    stop_input: Callable
    disable_input: Callable
    cancel_mappings: Callable
    release_inputs: Callable
    route_edge: Callable
    resume_input: Callable[[str], None] = lambda run: None
    observe_input_fault: Callable[..., None] = lambda run, **kwargs: None
    observe_voice_round: Callable[[Any, dict], None] = lambda identity, record: None


class ChromecastRuntime:
    def __init__(self, services: RuntimeServices):
        self.services = services
        self.client = None
        self.voice_host = None
        self.stopping = threading.Event()
        self._input_lock = threading.RLock()
        self._allow_raw = False
        self._raw_receiver = None
        self._raw_neutral = True
        self._last_primary_edge = -float("inf")
        self._raw_return_deadline = None

    async def stop(self):
        self.stopping.set()
        if self.voice_host is not None:
            await asyncio.to_thread(self.voice_host.stop)
        if self.client is not None:
            await asyncio.to_thread(self.client.stop)

    def cancel_input(self):
        self.services.disable_input()
        with self._input_lock:
            self._raw_receiver = None
            self._raw_neutral = False
            self._last_primary_edge = -float("inf")
            self._raw_return_deadline = None
        if self.client is not None and not self.stopping.is_set():
            self.services.observe_input_fault(self.client.identity.generation, end_connection=True)
            self.services.set_input_state(raw_input_state="chromecast_" + self.client.reason,
                                          hid_tap_state="failed")
            self.services.publish_status(bridge_runtime_status.BridgeConnectionState.WAITING_FOR_DEVICE)
        if self.voice_host is not None:
            self.voice_host.request_stop()
        self.services.cancel_mappings()

    def receiver_ready(self):
        if not self.stopping.is_set():
            self.services.resume_input(self.client.identity.generation)
            self.services.set_input_state(raw_input_state="chromecast_ready", hid_tap_state="ready")
            self.services.publish_status(bridge_runtime_status.BridgeConnectionState.CONNECTED)

    def receiver_wake_wait_changed(self, waiting):
        if self.stopping.is_set() or self.client.identity.entity != self.services.selected_key():
            return
        self.services.set_input_state(raw_input_state="chromecast_waiting_wake" if waiting else "starting",
                                      hid_tap_state="waiting_for_device" if waiting else "starting")
        self.services.publish_status(bridge_runtime_status.BridgeConnectionState.WAITING_FOR_DEVICE if waiting
                                     else bridge_runtime_status.BridgeConnectionState.CONNECTING)

    def ordinary_input_changed(self, available):
        if self.stopping.is_set():
            return
        if not available and self.client is not None:
            self.services.observe_input_fault(self.client.identity.generation)
        with self._input_lock:
            if self._allow_raw and self.client is not None:
                if available:
                    now = time.monotonic()
                    if self._raw_receiver is not None and self._raw_receiver.button is not None:
                        # The primary is neutral. Give the backup the first chance
                        # to deliver its own release before changing owners.
                        self._raw_return_deadline = now + _RAW_RETURN_GRACE
                    else:
                        self._finish_raw_handoff(now)
                else:
                    self._raw_return_deadline = None
                    if self._raw_receiver is None:
                        identity = self.client.identity
                        self._raw_receiver = HidButtonReceiver(identity.entity, identity.generation)
                        self._raw_receiver.confirm_source()
            self.services.set_input_state(
                raw_input_state="chromecast_ready" if available else "chromecast_input_payload_unavailable",
                hid_tap_state="ready" if available else "input_incomplete",
            )

    def on_edge(self, edge):
        with self._input_lock:
            if (self.stopping.is_set() or self.client is None or edge.entity != self.services.selected_key()
                    or edge.generation != self.client.identity.generation):
                return
            if self._raw_receiver is not None:
                if self._raw_return_deadline is None or edge.action != "down":
                    return
                self._finish_raw_handoff(edge.time)
            self._last_primary_edge = edge.time
            self._raw_neutral = edge.action == "up"
            self.services.route_edge(edge)

    def _finish_raw_handoff(self, now):
        receiver, self._raw_receiver = self._raw_receiver, None
        self._raw_return_deadline = None
        if receiver is not None:
            for edge in receiver.cancel_held(now):
                self.services.route_edge(edge)

    def raw_button_report(self, run, report, now):
        """Use only a private, selected-device HID collection after primary loss."""
        with self._input_lock:
            if not self._allow_raw or self.stopping.is_set() or self.client is None:
                return
            identity = self.client.identity
            if identity.generation != run or identity.entity != self.services.selected_key():
                return
            receiver = self._raw_receiver
            if report is not None and now <= self._last_primary_edge:
                return
            if receiver is None or receiver.stopped:
                self._raw_neutral = report == bytes(8)
                return
            if report is None:
                self._raw_neutral = False
                if self._raw_return_deadline is not None:
                    self._finish_raw_handoff(now)
                    return
                for edge in receiver.cancel_held(now):
                    self.services.route_edge(edge)
                self.services.set_input_state(raw_input_state="chromecast_input_payload_unavailable",
                                              hid_tap_state="input_incomplete")
                return
            if self._raw_return_deadline is not None and report != bytes(8):
                return
            if not self._raw_neutral:
                self._raw_neutral = report == bytes(8)
                return
            # Windows' message ticks have coarser resolution than the dispatch
            # clock. Keep the proven queue order if two estimates overlap.
            edges = receiver.feed(report, max(now, receiver.last_time))
            if self._raw_return_deadline is None and not receiver.stopped and edges and report[0]:
                # The transition clears the old source's incomplete presses.
                self.services.set_input_state(raw_input_state="chromecast_ready", hid_tap_state="ready")
            for edge in edges:
                self.services.route_edge(edge)
            if self._raw_return_deadline is not None:
                self._finish_raw_handoff(now)
                return
            if receiver.stopped:
                self.services.set_input_state(raw_input_state="chromecast_input_payload_unavailable",
                                              hid_tap_state="input_incomplete")

    async def run(self) -> None:
        from .chromecast_client import Client, message
        self.services.set_input_state(raw_input_state="starting", hid_tap_state="starting",
                                      voice_key_physicalizer_state="not_used")
        self.services.publish_status(bridge_runtime_status.BridgeConnectionState.CONNECTING)
        entity = self.services.selected_key()
        self._allow_raw = False
        if not getattr(sys, "frozen", False) and dev_session.is_active():
            from .xiaomi_input_recovery_windows import chromecast_keyboard_binding

            try:
                binding = chromecast_keyboard_binding(entity)
            except (OSError, ValueError):
                binding = None
            self._allow_raw = not (binding and binding.enhanced)

        def create_receiver(**options):
            self.voice_host = self.services.create_voice_host()
            self.client = Client(entity, mode="run", on_edge=self.on_edge,
                                 on_lost=self.cancel_input, on_voice=self.voice_host.enqueue, **options)
            self.client.on_ready = self.receiver_ready
            self.client.on_wake_wait_changed = self.receiver_wake_wait_changed
            self.client.on_ordinary_input = self.ordinary_input_changed
            self.client.on_voice_round = self.services.observe_voice_round
            self.voice_host.start(self.client)

        create_receiver()
        try:
            # Keyboard ownership is shared safety infrastructure, not the
            # Xiaomi remote decoder. Start it before accepting host shortcuts.
            self.services.start_input()
            try:
                await asyncio.to_thread(self.client.start, cancel_event=self.stopping)
            except RuntimeError:
                if (self.stopping.is_set() or self.services.selected_key() != entity
                        or not self.client.can_retry_work_directory()):
                    raise
                await asyncio.to_thread(self.voice_host.stop)
                if (self.stopping.is_set() or self.services.selected_key() != entity
                        or not self.services.release_inputs()):
                    raise
                self.services.set_input_state(raw_input_state="chromecast_recovering", hid_tap_state="starting")
                self.services.publish_status(bridge_runtime_status.BridgeConnectionState.CONNECTING)
                self.services.logger.info("Chromecast work directory recovery: retrying with a fresh process")
                create_receiver(private_work_directory=True)
                await asyncio.to_thread(self.client.start, cancel_event=self.stopping)
            restarted_generation = None
            recoveries = 0
            while not self.stopping.is_set() and not self.client.finished.is_set():
                if self._raw_return_deadline is not None:
                    with self._input_lock:
                        now = time.monotonic()
                        if self._raw_return_deadline is not None and now >= self._raw_return_deadline:
                            self._finish_raw_handoff(now)
                retry_ready = getattr(self.client, "retry_ready", None)
                if (retry_ready is not None and retry_ready.is_set()
                        and self.client.identity.generation != restarted_generation):
                    # Both sides must confirm cleanup. In particular, receiving
                    # a worker 'retry' does not prove the host released its keys.
                    try:
                        await asyncio.to_thread(self.voice_host.stop)
                        if not self.services.release_inputs():
                            raise RuntimeError("input release pending")
                    except RuntimeError:
                        self.services.set_input_state(raw_input_state="failed_stopping", hid_tap_state="failed")
                        await asyncio.sleep(.25)
                        continue
                    self.services.set_input_state(raw_input_state="chromecast_recovering", hid_tap_state="starting")
                    self.services.publish_status(bridge_runtime_status.BridgeConnectionState.CONNECTING)
                    if self.client.retry_after_input:
                        recoveries = 0
                    await asyncio.sleep(RECOVERY_DELAYS[min(recoveries, len(RECOVERY_DELAYS) - 1)])
                    if self.stopping.is_set() or self.client.finished.is_set():
                        break
                    self.voice_host = self.services.create_voice_host()
                    restarted_generation = self.client.identity.generation
                    if not self.client.restart(self.voice_host.enqueue, self.voice_host.start):
                        raise RuntimeError("receiver restart cancelled")
                    recoveries += 1
                    self.services.logger.info("Chromecast recovery requested: attempt=%s", recoveries)
                await asyncio.sleep(.05)
            if self.client.finished.is_set() and not self.stopping.is_set():
                raise RuntimeError(message(self.client.reason))
        except Exception:
            self.services.disable_input()
            self.services.set_input_state(raw_input_state="chromecast_" + self.client.reason,
                                          hid_tap_state="failed")
            self.services.publish_status(bridge_runtime_status.BridgeConnectionState.WAITING_FOR_DEVICE)
            self.services.logger.warning("Chromecast receiver: stage=%s code=%s; %s",
                                 self.client.failure_stage, self.client.failure_code,
                                 message(self.client.reason))
            # Preserve a visible reason until the user stops/restarts; do not
            # automatically repeat permission prompts after a failed start.
            while not self.stopping.is_set():
                await asyncio.sleep(.1)
        finally:
            # Keep ownership on teardown failure; the desktop must not switch
            # entities over a receiver whose exit has not been confirmed.
            progress = diagnostic_trace.CleanupProgress(
                self.services.logger, "chromecast_runtime",
                getattr(getattr(self.client, "identity", None), "generation", "none")[:12])
            progress.update("cancel_input", "begin")
            self.cancel_input()
            progress.update("cancel_input", "done")
            cleanup_last_log = {}
            while True:
                try:
                    for stage, cleanup in (("voice_host", self.voice_host.stop),
                                           ("receiver", self.client.stop),
                                           ("input_channels", self.services.stop_input)):
                        started = time.monotonic()
                        report = started - cleanup_last_log.get(stage, float("-inf")) >= 5
                        if report:
                            cleanup_last_log[stage] = started
                        progress.update(stage, "begin", report=report)
                        await asyncio.to_thread(cleanup)
                        progress.update(stage, "done", report=report)
                    break
                except RuntimeError as exc:
                    progress.update(stage, "retry", report=report)
                    if report:
                        self.services.logger.warning("Chromecast shutdown: stage=%s state=retry error_type=%s elapsed_ms=%.0f",
                                             stage, type(exc).__name__, (time.monotonic() - started) * 1000)
                    # Remain the live bridge owner, so stop/switch/exit cannot
                    # report success over an unconfirmed elevated receiver.
                    self.services.set_input_state(raw_input_state="failed_stopping")
                    await asyncio.sleep(.25)
                except Exception as exc:
                    progress.update(stage, "failed")
                    self.services.logger.error("Chromecast shutdown: stage=%s state=error error_type=%s",
                                       stage, type(exc).__name__)
                    raise
            self.client = None
            self.voice_host = None
            progress.update("release_inputs", "begin")
            while True:
                released = self.services.release_inputs()
                if released:
                    break
                self.services.set_input_state(raw_input_state="failed_stopping")
                await asyncio.sleep(.25)
            self.services.set_input_state(raw_input_state="stopped")
            progress.update("release_inputs", "done")
