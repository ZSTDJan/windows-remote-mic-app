"""Elevated voice adapter: discovered same-device handles and fixed commands.

The worker is the only owner; no thread races the recording policy or writes a
GATT characteristic. Failed voice discovery does not disable ordinary buttons.
"""
from __future__ import annotations
import asyncio
from collections import deque
import time
from .chromecast_cleanup import finish_cleanup
from . import chromecast_models, config, device_mic_test
from .atvv_session import ATVVProtocolError
from .chromecast_voice_audio import ChromecastAudioSession
from . import doubao_voice_keyboard
from .diagnostic_errors import error_detail
from .atvv_protocol import FrameAccumulator
from . import voice_route
from .chromecast_voice import (Recording, capabilities_request, CAPABILITIES_TIMEOUT, CAPABILITIES_MAX_ATTEMPTS, STOP_TIMEOUT,
                              READY_LIMITED_HOLD,
                              VOICE_OPEN_RETRY_DELAYS, VOICE_OPEN_MAX_ATTEMPTS, supported_capabilities,
                              valid_physical_stream_id)


_READ_TARGET_ON_START = object()


def _doubao_target_at_press():
    settings = config.load_config(config.config_path())
    if (voice_route.uses_doubao_ime(settings)
            and doubao_voice_keyboard.installed_service()):
        try:
            return doubao_voice_keyboard.focus.current_target(allow_unfocused=True)
        except OSError:
            pass
    return None


class VoiceReceiver:
    def __init__(self, device, send, *, detect_only=False, observation=None, direct_notifications=False,
                 input_epoch=0, selected_key=None):
        self.device, self.send = device, send
        self.input_epoch = input_epoch
        self._test_device = selected_key
        self._test_connected_at = time.monotonic()
        self._test_request = None
        self._test_decoder = None
        self._test_received = False
        self.keyboard = None
        self.keyboard_host = None
        self.voice_summary = None
        self.keyboard_attempt = 0
        self._keyboard_stop_notice = None
        self.keyboard_target = None
        self.observation = observation
        self.codec = 1 if getattr(device, "voice_codec", 2) == 1 else 2
        self._physical_only = False
        self._audio_frames = FrameAccumulator()
        self._audio_attempt = None
        self.gate = self._recording_from_settings()
        self.queue = deque()
        self.pending = None
        self._pending_started = 0.0
        self._pending_reported = False
        self._stop_repair = None
        self._stop_repair_attempt = None
        self._restore_stop = None
        self.available = False
        self.stopping = False
        self.pipe_failed = False
        self.detect_only = detect_only
        self.direct_notifications = direct_notifications
        self.mic_down = False
        self._mic_restart_after = None
        self.seen_attributes = set()
        self.seen_decisions = set()
        self.recording_elapsed_ms = 0
        self.capabilities = None
        self._caps_event = asyncio.Event()
        self._caps_waiting = False
        self._caps_requested_at = 0.0
        self._startup = deque()
        self._startup_bytes = 0
        self._startup_overflow = False
        self._open_attempts = 0
        self._open_started = 0.0
        self._open_finished = 0.0
        self._open_retryable = False
        self._caps_reopen_available = True
        self._caps_retry_pending = False
        self._last_activity = -1.0

    def _stage(self, name):
        if self.observation:
            self.observation.stage(name)

    def _recording_from_settings(self):
        settings = config.load_config(config.config_path())
        layout = chromecast_models.CLASSIC_MODELS.get(getattr(self.device, "classic_input_model", None))
        stop_on_audio_stall = (layout is not None and layout.stop_on_doubao_stall
                               and voice_route.uses_doubao_ime(settings))
        return Recording(settings.get("remote_recording_mode", "hold"),
                         settings.get("remote_recording_limit_seconds", 120), codec=self.codec,
                         physical_only=self._physical_only,
                         stop_on_audio_stall=stop_on_audio_stall)

    def _observe_command(self, value, attempt, state, started, error=None):
        try:
            if self.observation is None or not hasattr(self.observation, 'voice_command'):
                return
            detail = error_detail(error) if error is not None else {}
            kind = detail.get('error_type', 'none')
            from .chromecast_observation import HID_ERROR_TYPES
            self.observation.voice_command(dict(
                attempt=attempt, opcode=value[0], stream=value[1] if len(value) > 1 else -1,
                state=state, duration_ms=max(0, round((time.monotonic() - started) * 1000)),
                error_type=kind if kind in HID_ERROR_TYPES else 'other',
                error_family=detail.get('error_family', 'unclassified'),
                native_code=detail.get('hresult', detail.get('winerror', detail.get('reported_code', -1))) & 0xffffffff
                if any(k in detail for k in ('hresult', 'winerror', 'reported_code')) else -1,
                status=detail.get('gatt_status', -1), protocol_error=detail.get('protocol_error', -1)))
        except Exception:
            pass

    def _supported_reply(self, value):
        if self._physical_only:
            return isinstance(value, bytes) and value == chromecast_models.D_VOICE_CAPABILITIES
        return supported_capabilities(value, codec=self.codec)

    async def _negotiate(self):
        self._physical_only = False
        self._caps_waiting = True
        self._caps_requested_at = time.monotonic()
        try:
            # Keep the proven connection/subscriptions while retrying only a
            # missing CAPS reply. A late reply to an earlier identical request
            # is still valid on this connection; never replay pre-CAPS audio.
            select_variant = getattr(self.device, "select_d_voice", None)
            for attempt in range(CAPABILITIES_MAX_ATTEMPTS):
                if (attempt == 1 and self.direct_notifications and select_variant is not None
                        and not self._caps_event.is_set() and await select_variant(self._caps_event)):
                    self._physical_only = True
                    self._caps_requested_at = time.monotonic()
                if self._caps_event.is_set():
                    break
                self._stage("voice_caps_request")
                command = capabilities_request(self.codec, physical_only=self._physical_only)
                started = time.monotonic()
                self._observe_command(command, 0, 'begin', started)
                try:
                    await self.device.write_voice(command)
                    self._observe_command(command, 0, 'written', started)
                except Exception as error:
                    self._observe_command(command, 0, 'failed', started, error)
                    self._stage("voice_caps_write_failed")
                    raise
                try:
                    await asyncio.wait_for(self._caps_event.wait(), CAPABILITIES_TIMEOUT)
                except TimeoutError:
                    self._observe_command(command, 0, 'caps_reply_timeout', started)
                    self._stage("voice_caps_timeout")
                    if attempt + 1 == CAPABILITIES_MAX_ATTEMPTS:
                        raise
                else:
                    break
            if not self._supported_reply(self.capabilities):
                self._stage("voice_caps_unsupported")
                raise ValueError("unsupported_voice_capabilities")
            if self._startup_overflow:
                self._stage("voice_caps_overflow")
                raise ValueError("voice_startup_overflow")
            self._stage("voice_caps_ready")
        finally:
            self._caps_waiting = False

    def emit(self, kind, attempt, data, stamp):
        summary = self.voice_summary if kind == "audio" else None
        try:
            if self.codec == 1:
                if (kind in ("host_start", "host_stop") or
                        (kind == "control" and data[:2] in ("04", "00"))):
                    self._audio_frames.reset()
                    self._audio_attempt = attempt
                if kind == "audio":
                    if self._audio_attempt != attempt:
                        self._audio_frames.reset()
                        self._audio_attempt = attempt
                    # Keep partial notifications in at most 133 bytes of RAM.
                    # Complete frames keep the existing 256-message host queue
                    # usable during slow input-method startup.
                    for frame in self._audio_frames.append(bytes.fromhex(data), 134):
                        self.send(kind, attempt, frame.hex(), stamp)
                        if summary is not None:
                            summary.forwarded(attempt)
                    return
                if kind == "control" and data[:2] == "0a" and len(data) == 6:
                    return  # The frame carries its own sequence and ADPCM state.
            self.send(kind, attempt, data, stamp)
            if summary is not None:
                summary.forwarded(attempt)
        except Exception:
            self.pipe_failed = True  # Metadata delivery must not interrupt closing a stream.

    async def open(self, *, source_ready=None):
        self._mic_restart_after = None
        restoring = self._restore_stop
        if restoring is not None and self.stopping:
            return
        self._open_attempts += 1
        self._open_started = time.monotonic()
        self._open_retryable = False
        self._caps_retry_pending = False
        self._caps_event.clear()
        if restoring is None:
            self.capabilities = None
        self._startup_overflow = False
        if self._open_attempts > 1:
            self._stage("voice_wake_retry")
        if self.observation:
            self.observation.stage("voice_open_begin")
        opened = False
        caps_timeout = None
        try:
            if source_ready is not None:
                await self.device.open_voice(direct=True, source_ready=source_ready)
            elif self.direct_notifications:
                await self.device.open_voice(direct=True)
            else:
                await self.device.open_voice()
            opened = True
            if not self.detect_only and restoring is None:
                await self._negotiate()
            self.available = True
        except Exception as error:
            self.available = False
            if restoring is not None:
                self._open_retryable = self.device.can_retry_voice_reopen(error)
                self._stage("voice_stop_reopen_failed")
            else:
                self._open_retryable = (not opened and getattr(self.device, "voice_retryable", False) is True)
                if opened and isinstance(error, TimeoutError) and self._caps_reopen_available:
                    caps_timeout = error
        finally:
            # Discovery succeeded but negotiation may have failed or been
            # cancelled. Release our maintained link and subscriptions as well.
            if opened and not self.available:
                try:
                    await self.device.close_voice()
                    if caps_timeout is not None and self.device.can_retry_voice_reopen(caps_timeout):
                        self._caps_reopen_available = False
                        self._caps_retry_pending = True
                        self._open_retryable = True
                except Exception:
                    pass  # The device retains cleanup failure for final shutdown.
            if self.observation:
                for row in getattr(self.device, "voice_queries", ()):
                    if row.get("kind") == "voice_link":
                        self.observation.voice_link(row, self._open_attempts)
                    else:
                        self.observation.voice_query(row, self._open_attempts)
            self._open_finished = time.monotonic()
        if source_ready is not None:
            # An early discovery failure must not announce voice before input ready.
            await source_ready.wait()
        if restoring is not None and self.available:
            self._restore_stop = None
            if self.stopping:
                return
            self.effects(self.gate.retry_stop(*restoring, time.monotonic()))
            self._stage("voice_stop_reopened")
        if self.observation:
            details = getattr(self.device, "voice_evidence", None)
            if details:
                self.observation.gatt(details)
            self.observation.stage("voice_ready" if self.available else "voice_unavailable")
        ready = READY_LIMITED_HOLD if self._physical_only else "ready"
        self.emit("available", 0, ready if self.available else "unavailable", time.monotonic())
        if self.available:
            windows = self.voice_summary.windows if self.voice_summary is not None else None
            if windows is not None:
                try:
                    windows.configure(self.device)
                except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                    windows.state = "layout_failed"
            handles = {kind: handle for handle, kind in self.device.voice_attributes.items()}
            self.emit("probe", 0, f"layout/{handles['audio']:04x}/{handles['control']:04x}", time.monotonic())
            # CAPS and START may arrive in the same capture batch, before the
            # asynchronous write completes. Replay only selected-device packets
            # received AFTER valid CAPS; bounded RAM only, never a disk recording.
            for attribute, value, stamp, target in self._startup:
                self.notification(attribute, value, stamp, replay=True, keyboard_target=target)
        self._startup.clear()
        self._startup_bytes = 0

    def note_activity(self, stamp):
        # Called only for a selected-device known HID press, never host-wide
        # copy counters or a timer. Activity during discovery also counts.
        self._last_activity = max(self._last_activity, stamp)

    def retry_ready(self):
        # Called only after open() and its cleanup have settled. Keep all attempts
        # on the existing worker loop, so input/stop/peer checks remain responsive.
        if (not self.direct_notifications or self.stopping or self.pipe_failed or self.available
                or self._stop_repair is not None
                or not self._open_retryable or self._open_attempts < 1
                or (self._restore_stop is None and not self._caps_retry_pending
                    and getattr(self.device, "voice_retryable", False) is not True)):
            return False
        fresh_activity = self._last_activity >= self._open_started
        if self._open_attempts <= len(VOICE_OPEN_RETRY_DELAYS):
            delay = VOICE_OPEN_RETRY_DELAYS[self._open_attempts - 1]
            return fresh_activity or time.monotonic() >= self._open_finished + delay
        if fresh_activity and self._open_attempts < VOICE_OPEN_MAX_ATTEMPTS:
            return True
        # A sleeping classic remote has no voice notifications yet. Once its
        # selected input link is back, discovery can recover without any HID key.
        if (self.detect_only or self._restore_stop is not None
                or not isinstance(getattr(self.device, "classic_input_model", None), tuple)):
            return False
        delay = 30.0
        if fresh_activity or self._open_attempts < VOICE_OPEN_MAX_ATTEMPTS:
            delay = VOICE_OPEN_RETRY_DELAYS[-1]
        return (time.monotonic() >= self._open_finished + delay
                and self.device._connection_status() == 1 and not self.device.changed.is_set())

    def _pending_mic_test(self):
        if self._test_device is None:
            return None
        return device_mic_test.pending(config.config_root(), self._test_device, self._test_connected_at)

    def _start_mic_test(self, value):
        if (self._test_device is None or self.gate.state != "idle" or self.stopping
                or len(value) != 4 or value[:3] != bytes((4, 3, self.codec))
                or not valid_physical_stream_id(value[3], codec=self.codec)):
            return False
        request = self._pending_mic_test()
        if request is None:
            return False
        self._test_request = request
        self._test_received = False
        if self.capabilities and request.accepting_audio() and device_mic_test.poll(config.config_root(), request) is None:
            self._test_decoder = ChromecastAudioSession(gain_db=0.0)
            try:
                self._test_decoder.handle_control(self.capabilities)
            except ATVVProtocolError:
                self._test_decoder = None
        # A second press during test cleanup must not be handed to the normal host.
        gate = Recording("hold", codec=self.codec, allow_hold_handoff=False, physical_only=self._physical_only)
        gate.attempt = self.gate.attempt
        self.gate = gate
        return True

    def _test_effect(self, effect):
        if effect.kind == "host_start":
            self.effects(self.gate.host_result(effect.attempt, True, time.monotonic()))
        elif effect.kind == "host_stop":
            self.effects(self.gate.host_stopped(effect.attempt, True, time.monotonic()))
        elif self._test_decoder is not None and effect.kind in ("audio", "control"):
            try:
                if effect.kind == "control":
                    self._test_decoder.handle_control(effect.value)
                elif (self._test_request.accepting_audio()
                      and self._test_decoder.handle_audio(effect.value)):
                    self._test_received = True
            except ATVVProtocolError:
                pass
        elif effect.kind == "state" and effect.value == "idle":
            device_mic_test.finish(config.config_root(), self._test_request, self._test_received)
            self._test_request = None
            self._test_decoder = None

    def _can_restart_on_mic(self, stamp, now):
        # Only a fresh button notification on the same live connection. The
        # device-page audio test owns its press and needs a physical START.
        return (self._mic_restart_after is not None and self._mic_restart_after <= stamp <= now
                and now - stamp <= 1 and not self.pipe_failed and not self._physical_only
                and self.pending is None and not self.queue and self._stop_repair is None
                and self._test_request is None and self._pending_mic_test() is None)

    def effects(self, effects, *, start_stamp=None, keyboard_target=_READ_TARGET_ON_START):
        for effect in effects:
            if effect.kind == "device":
                if len(self.queue) >= 8:
                    raise RuntimeError("voice_command_overflow")
                self.queue.append(effect)
            elif self._test_request is not None:
                self._test_effect(effect)
            else:
                data = effect.value.hex() if isinstance(effect.value, bytes) else effect.value or ""
                if effect.kind == "host_start":
                    self.keyboard_target = (_doubao_target_at_press() if keyboard_target is _READ_TARGET_ON_START
                                            else keyboard_target)
                    data = f"epoch/{self.input_epoch}"
                if effect.replayed_audio and self.voice_summary is not None:
                    self.voice_summary.replayed_packet(len(effect.value))
                self.emit(effect.kind, effect.attempt, data, time.monotonic())
                if effect.kind == "host_start" and self.capabilities:
                    # Each host attempt creates a new decoder; apply negotiated
                    # frame size before its START/audio, including toggle mode.
                    self.emit("control", effect.attempt, self.capabilities.hex(), time.monotonic())
                if effect.kind == "state" and effect.attempt > 0:
                    gate = self.gate
                    summary = self.voice_summary
                    if data == "starting":
                        self.recording_elapsed_ms = 0
                        if summary is not None:
                            summary.start(effect.attempt, gate.phase_at if start_stamp is None else start_stamp,
                                          mode=gate.mode)
                    elif data == "stopping":
                        if summary is not None:
                            summary.finish("attempt_finished", gate.phase_at,
                                           reason=effect.reason or gate.reason or "none")
                        # Freeze at stop request, excluding host startup and
                        # cleanup delays. This is not speech-only duration.
                        self.recording_elapsed_ms = (
                            max(0, round((gate.phase_at - gate.started) * 1000))
                            if gate.started else 0)
                    if data == "idle":
                        # Some classic A remotes change to button-only requests
                        # after closing stream 0. Keep that evidence on this link
                        # across a consumed key test, never across a reconnect.
                        if self._mic_restart_after is not None or (
                                gate.mode == "toggle" and gate.reason == "second_press"
                                and 0 in gate.closed_streams and self.direct_notifications
                                and getattr(self.device, "classic_input_model", None) == chromecast_models.A.pnp
                                and self.codec == 2 and not self._physical_only):
                            self._mic_restart_after = time.monotonic()
                        if summary is not None:
                            summary.settle(effect.attempt)
                    self.emit("lifecycle", effect.attempt,
                              f"{data}/{gate.mode}/{gate.limit}/{self.recording_elapsed_ms}/"
                              f"{(gate.reason if effect.reason is None else effect.reason) or 'none'}",
                              time.monotonic())

    def notification(self, attribute, value, stamp, *, replay=False, keyboard_target=_READ_TARGET_ON_START):
        kind = self.device.voice_attributes.get(attribute)
        if self.direct_notifications and self.observation and not replay:
            self.observation.voice_notification(kind, value)
        if self._caps_waiting and kind == "control" and value[:1] == b"\x0b":
            fresh = stamp >= self._caps_requested_at and not self._caps_event.is_set()
            if fresh:
                self.capabilities = value
                self._caps_event.set()
            if self.observation:
                result = ("accepted_caps" if self._supported_reply(value) else "unsupported_caps") if fresh else "unexpected_caps"
                self.observation.control(value, stamp, "unavailable", result)
            return
        if (self._caps_waiting and self._supported_reply(self.capabilities)
                and kind in ("control", "audio")):
            if (kind == "control" and value in (b"\x00\x00", b"\x00\x02") and self._restore_stop is None
                    and isinstance(getattr(self.device, "classic_input_model", None), tuple)):
                # The gesture finished before the link became ready. A later
                # press in this same batch can still start its own recording.
                self._startup.clear()
                self._startup_bytes = 0
                return
            if len(self._startup) < 256 and self._startup_bytes + len(value) <= 32768:
                # A press that survives negotiation still belongs to the window
                # where it arrived. Never recapture a later window on replay.
                if kind == "control" and len(value) == 4 and value[:2] == b"\x04\x03":
                    keyboard_target = _doubao_target_at_press()
                self._startup.append((attribute, value, stamp, keyboard_target))
                self._startup_bytes += len(value)
            else:
                self._startup_overflow = True
            return
        if not self.available:
            # Subscriptions can deliver the old stream's STOP before open_voice returns.
            if self._restore_stop is not None and self.gate.state in ("blocked", "stopping"):
                if kind == "control" and value[:1] in (b"\x00", b"\x04"):
                    previous = self.gate.state
                    self.effects(self.gate.control(value, time.monotonic()))
                    if self.observation:
                        self.observation.control(value, stamp, previous, self.gate.control_result)
                    return
                elif kind == "audio":
                    self.gate.audio(value, time.monotonic())
            if self.observation and kind in ("audio", "control"):
                self.observation.count("not_available")
                if kind == "control":
                    self.observation.control(value, stamp, "unavailable", "not_available")
            return
        now = time.monotonic()
        # Bounded metadata only; never audio bytes, addresses or arbitrary text.
        if attribute not in self.seen_attributes and len(self.seen_attributes) < 8:
            self.seen_attributes.add(attribute)
            self.emit("probe", 0, f"notify/{attribute:04x}/{len(value)}", now)
        if kind == "control" and value[:1] == b"\x04":
            # Only the fixed AUDIO_START header fields, never payload/audio.
            fields = [value[i] if i < len(value) else 256 for i in (1, 2, 3)]
            self._probe_decision(f"start_fields/{fields[0]}/{fields[1]}/{fields[2]}", now)
        if self.detect_only:
            decision = "detect_ignored"
            if kind == "control" and not self.stopping:
                if value == b"\x08" or (len(value) == 4 and value[:3] == bytes((4, 3, self.codec))
                                        and valid_physical_stream_id(value[3], codec=self.codec)):
                    if not self.mic_down:
                        self.emit("mic", 0, "pressed", now)
                    self.mic_down = True
                    decision = "detect_pressed"
                elif len(value) in (1, 2) and value[0] == 0:
                    self.mic_down = False
                    decision = "detect_release"
            if kind == "control":
                if self.observation:
                    self.observation.control(value, stamp, "idle", decision)
                self._probe_decision(f"control/{value[0] if value else 256}/{len(value)}/idle/{decision}", now)
            elif kind == "audio":
                if self.observation:
                    self.observation.count("ignored_audio")
                self._probe_decision(f"audio/{len(value)}/idle/no_stream/detect", now)
            return  # Detection never decodes, opens, extends or closes a mic.
        if kind == "control":
            restart = False
            if self.gate.state == "idle" and not self.stopping:
                restart = value == b"\x08" and not replay and self._can_restart_on_mic(stamp, now)
                if restart or (value[:1] == b"\x04" and not self._start_mic_test(value)):
                    gate = self._recording_from_settings()
                    gate.attempt = self.gate.attempt
                    self.gate = gate
            previous = self.gate.state
            effects = self.gate.control(value, now, restart_on_mic=restart)
            if value[:2] == b"\x04\x03" and self.gate.control_result == "accepted_start":
                self._mic_restart_after = None
            if self.voice_summary is not None:
                self.voice_summary.control(value, stamp)
            if self.observation:
                self.observation.control(value, stamp, previous, self.gate.control_result)
            self._probe_decision(f"control/{value[0] if value else 256}/{len(value)}/{previous}/{self.gate.control_result}", now)
            self.effects(effects, start_stamp=stamp, keyboard_target=keyboard_target)
        elif kind == "audio":
            if self.voice_summary is not None:
                self.voice_summary.packet(len(value))
            effects = self.gate.audio(value, now)
            if self.observation:
                self.observation.count("accepted_audio" if self.gate.audio_accepted else "ignored_audio")
            stream = "stream" if self.gate.stream is not None else "no_stream"
            decision = "accepted" if self.gate.audio_accepted else "ignored"
            self._probe_decision(f"audio/{len(value)}/{self.gate.state}/{stream}/{decision}", now)
            self.effects(effects)

    def _probe_decision(self, data, now):
        # Log distinct decisions/lengths, not just the first packet per handle.
        # A hard per-receiver bound prevents audio-rate logging and IPC flooding.
        if data not in self.seen_decisions and len(self.seen_decisions) < 48:
            self.seen_decisions.add(data)
            self.emit("probe", 0, data, now)

    def cancel_input(self, epoch):
        if epoch <= self.input_epoch:
            return
        self.input_epoch = epoch
        if self._mic_restart_after is not None:
            self._mic_restart_after = time.monotonic()
        # Cancellation also applies while capabilities negotiation is pending.
        self._startup.clear()
        self._startup_bytes = 0
        if not self.detect_only:
            self.effects(self.gate.finish(time.monotonic(), "host_stop"))

    def _keyboard_failure(self, step, *, error=None, reason=None, session=None):
        report = getattr(getattr(self, "observation", None), "keyboard_failure", None)
        doubao_voice_keyboard.report_failure(
            report, step, reason=reason, error=error, attempt=getattr(self, "keyboard_attempt", 0),
            owner=getattr(session, "prepared", None) or session)

    def host(self, message):
        if not self.available or self.detect_only:
            return
        attempt, result, now = message["attempt"], message["result"], time.monotonic()
        if result == "voice_keyboard_start":
            if (self.keyboard or self.stopping or self.gate.state != "starting" or self.gate.attempt != attempt
                    or self.keyboard_attempt == attempt):
                return
            self.keyboard_attempt = attempt
            self._keyboard_stop_notice = None
            try:
                host = getattr(self, "keyboard_host", None)
                if host is None:
                    self.keyboard = doubao_voice_keyboard.Session(self.keyboard_target, self.gate.mode)
                else:
                    self.keyboard = doubao_voice_keyboard.Session(self.keyboard_target, self.gate.mode, host=host)
            except doubao_voice_keyboard.KeyboardStartError as error:
                self._keyboard_failure("start", error=error)
                self.emit("voice_keyboard_error", attempt, error.code, now)
                self.effects(self.gate.host_result(attempt, False, now))
            except (OSError, RuntimeError) as error:
                self._keyboard_failure("start", error=error)
                self.emit("voice_keyboard_error", attempt, "start", now)
                self.effects(self.gate.host_result(attempt, False, now))
            else:
                session = self.keyboard
                if isinstance(getattr(session, "shortcut", None), str):
                    source = "read" if session.shortcut_read else "manual"
                    self.emit("voice_keyboard_shortcut", attempt, f"{source}/{session.shortcut}", now)
            return
        if self.keyboard and self.keyboard_attempt == attempt:
            if result == "ready":
                failure = None
                try:
                    confirmed = self.keyboard.confirm()
                except (OSError, RuntimeError) as error:
                    failure = error
                    confirmed = False
                if not confirmed:
                    self._keyboard_failure("confirm", reason="capture_unconfirmed",
                                           error=failure, session=self.keyboard)
                    result = "failed"
                    self.emit("voice_keyboard_error", attempt, "start", now)
            if result in ("released", "release_failed"):
                if self.gate.state not in ("stopping", "blocked"):
                    return
                self.keyboard.stop_ok = result == "released"
                self._poll_keyboard(finish=True)
                return
        if result in ("ready", "failed"):
            self.effects(self.gate.host_result(attempt, result == "ready", now))
        elif result in ("released", "release_failed"):
            self.effects(self.gate.host_stopped(attempt, result == "released", now))
        elif result == "stop" and attempt == self.gate.attempt:
            self.effects(self.gate.finish(now, "host_stop"))

    def stop(self):
        self.stopping = True
        if not self.detect_only:
            self.effects(self.gate.finish(time.monotonic(), "receiver_stop", shutdown=True))

    @property
    def hardware_stopped(self):
        gate = self.gate
        if self._stop_repair is not None:
            return False
        return (self.detect_only or (self.pending is None and not self.queue and gate.stream is None
                and not gate.possible_open and (gate.stop_seen is None or time.monotonic()
                - max(gate.stop_seen, gate.last_audio) >= .3)))

    async def _reopen_for_stop(self, attempt, stream):
        # Keep the old recording and its STOP liability through the entire reopen.
        if (self.stopping or attempt != self.gate.attempt
                or stream != self.gate.pending_stop_stream(time.monotonic())):
            return
        await self.device.close_voice()
        if self.stopping:
            return
        self._restore_stop = (attempt, stream)
        self.available = False
        self._open_attempts = 0  # A new, bounded reconnect episode on this same receiver.
        await self.open()

    def _repair_blocked_stop(self, now):
        if self._stop_repair is not None:
            if not self._stop_repair.done():
                return True
            task, self._stop_repair = self._stop_repair, None
            try:
                task.result()
            except Exception:
                self.available = False
                self._open_retryable = False
                self._stage("voice_stop_reopen_failed")
                self.emit("available", 0, "unavailable", time.monotonic())
        if (not self.available or self.stopping or not self.direct_notifications or getattr(self.device, "google_tv_input", False) is True
                or self.pending is not None or self.queue
                or self.gate.state != "blocked" or self._stop_repair_attempt == self.gate.attempt):
            return False
        stream = self.gate.pending_stop_stream(now)
        if stream is None:
            return False
        self._stop_repair_attempt = self.gate.attempt
        self._stage("voice_stop_reopen_begin")
        self._stop_repair = asyncio.create_task(self._reopen_for_stop(self.gate.attempt, stream))
        return True

    def _poll_keyboard(self, *, finish=False):
        session = self.keyboard
        if session is None:
            return
        now = time.monotonic()
        if finish or session.ending:
            outcome = session.finish()
            if outcome is True:
                self.keyboard = None
                self.effects(self.gate.host_stopped(self.keyboard_attempt, True, now))
            else:
                waiting = getattr(session, "stop_waiting_for_field", False) is True
                notice = "stop_focus" if waiting and now >= session.stop_deadline else None
                if outcome is False:
                    notice = "stop"
                if notice and notice != self._keyboard_stop_notice:
                    self._keyboard_stop_notice = notice
                    self._keyboard_failure("stop", session=session,
                                           reason="stop_focus" if notice == "stop_focus" else "stop_failed")
                    self.emit("voice_keyboard_error", self.keyboard_attempt, notice, now)
                    self.effects(self.gate.host_stopped(self.keyboard_attempt, False, now))
            return
        if (self.gate.mode == "hold" and self.gate.state in ("stopping", "blocked")
                and now - self.gate.phase_at >= STOP_TIMEOUT):
            # The host may stall while draining audio. EOF releases the keys.
            # Keep this session until the host acknowledges its own cleanup.
            session.abandon()
            return
        try:
            session.poll_start(self.gate.state == "starting" and not self.stopping)
            if session.take_press_report() is True:
                self.emit("voice_keyboard_sent", self.keyboard_attempt, "", now)
        except (OSError, RuntimeError) as error:
            self._keyboard_failure("poll", error=error, session=session)
            if not session.sent:
                session.abandon()
                self.keyboard = None
            cause = "field_changed" if isinstance(error, doubao_voice_keyboard.KeyboardTargetChanged) else "start"
            if isinstance(error, doubao_voice_keyboard.KeyboardStartError):
                cause = error.code
            self.emit("voice_keyboard_error", self.keyboard_attempt, cause, now)
            self.effects(self.gate.finish(now, "host_start_failed"))
            if session.sent:
                self._poll_keyboard(finish=True)

    async def tick(self):
        self._poll_keyboard()
        if not self.available or self.detect_only:
            if self._stop_repair is not None:
                self._repair_blocked_stop(time.monotonic())
            return
        if self.pending is not None and self.pending[1].done():
            effect, task = self.pending
            self.pending = None
            try:
                await task
                success = True
                self._observe_command(effect.value, effect.attempt, 'written', self._pending_started)
            except Exception as error:
                success = False
                self._observe_command(effect.value, effect.attempt, 'failed', self._pending_started, error)
            self.effects(self.gate.command_result(effect, success, time.monotonic()))
        elif self.pending is not None and not self._pending_reported and time.monotonic() - self._pending_started >= 3:
            effect, _ = self.pending
            self._observe_command(effect.value, effect.attempt, 'native_pending', self._pending_started)
            self._pending_reported = True
        now = time.monotonic()
        if self._stop_repair is not None and not self._stop_repair.done():
            return  # Retain this attempt while its connection is being replaced.
        if (self._test_request is not None and self.gate.state in ("starting", "recording")
                and (not self._test_request.accepting_audio()
                     or self._pending_mic_test() != self._test_request)):
            self.effects(self.gate.finish(now, "time_limit"))
        self.effects(self.gate.tick(time.monotonic()))
        if self._repair_blocked_stop(now):
            return
        if not self.available:
            return
        if self.pending is None:
            while self.queue:
                effect = self.queue.popleft()
                if self.gate.command_submitted(effect):
                    self._pending_started = time.monotonic()
                    self._pending_reported = False
                    self._observe_command(effect.value, effect.attempt, 'begin', self._pending_started)
                    self.pending = effect, asyncio.create_task(self.device.write_voice(effect.value))
                    break

    async def close(self):
        confirmed = True
        if self.keyboard:
            keyboard = self.keyboard
            try:
                deadline = time.monotonic() + 2.0
                result = keyboard.finish()
                while result is None and time.monotonic() < deadline:
                    await asyncio.sleep(.025)
                    result = keyboard.finish()
                confirmed = result is True
                if not confirmed:
                    self._keyboard_failure("stop", session=keyboard,
                                           reason="timeout" if result is None else "stop_failed")
            except (OSError, RuntimeError) as error:
                self._keyboard_failure("stop", session=keyboard, error=error)
                confirmed = False
            finally:
                try:
                    keyboard.abandon()
                except (OSError, RuntimeError):
                    confirmed = False
            if confirmed:
                self.keyboard = None
        if self._stop_repair is not None:
            await finish_cleanup(self._stop_repair, cancel=True)
            self._stop_repair = None
        self._caps_waiting = False
        self._startup.clear()
        self._startup_bytes = 0
        if self.pending:
            effect, _ = self.pending
            self._observe_command(effect.value, effect.attempt, 'cancel_requested', self._pending_started)
            await finish_cleanup(self.pending[1], cancel=True)
            self._observe_command(effect.value, effect.attempt, 'cancel_settled', self._pending_started)
            self.pending = None
        if not confirmed:
            raise RuntimeError("voice_keyboard_cleanup_unconfirmed")
