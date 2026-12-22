"""Google receiver: selected HID input and same-device WinRT ATVV notifications.

Chromecast A uses verified Windows Bluetooth events and a per-device GATT session.
"""
from __future__ import annotations

import asyncio
from collections import deque
import os
import sys
import time

from . import config, doubao_voice_keyboard, hid_elevation_windows, remote_selection, voice_route
from .chromecast_buttons import HidButtonReceiver, empty_stop_details
from .chromecast_channel import (Channel, ParentLease, SessionIdentity, DIAGNOSTIC_REASONS,
                                RECOVERY_DELAYS, RECOVERABLE_RECEIVE_REASONS, VOICE_LOG_EVENTS)
from .chromecast_device_windows import SelectedDevice
from .chromecast_etw_windows import enable_sensitive_logging
if not getattr(sys, "frozen", False):
    from .chromecast_hid_tap_windows import HidTap
from .chromecast_observation import startup_record
from .google_tv_input_windows import GoogleTvInput
from .chromecast_observation import Observation
from .chromecast_cleanup import PendingCleanup, RetireWorker, finish_cleanup
from .chromecast_pipe_windows import PipeError, inspect_peer, verify_peer, write_optional
from .receiver_startup_errors import WORK_DIRECTORY_FAILED


_RECHECK_AFTER = 15.0
_RECHECK_TIMEOUT = 10.0


def _should_prepare_keyboard(settings):
    return (voice_route.uses_doubao_ime(settings)
            and doubao_voice_keyboard.installed_service() is not None)


def _selected(entity):
    settings = config.load_config(config.config_path())
    return (remote_selection.active_key(settings) == entity
            and remote_selection.active_profile(settings) == remote_selection.CHROMECAST_PROFILE)


def _use_private_work_directory():
    security = hid_elevation_windows
    sid = security.current_user_sid()
    directory = security.protected_runtime_owner_root(sid) / "receiver-temp"
    directory = security.ensure_protected_directory(
        directory, user_sid=sid, read_execute_sids=(security.LOCAL_SERVICE_SID,),
    )
    # This process owns all subsequent Frida sessions, including reconnects.
    # GLib caches the location, so choose it before any capture starts.
    for name in ("TEMP", "TMP", "TMPDIR"):
        os.environ[name] = str(directory)


async def receive(identity, parent, pipe):
    # Reuse the authenticated elevated process, never launch another UAC prompt.
    # Every iteration owns and releases a complete device/voice/tap session.
    attempt = 0
    require_neutral = True
    while attempt <= len(RECOVERY_DELAYS):
        recovery = dict(attempt=attempt, retry=False, require_neutral=require_neutral)
        result = await _receive_once(identity, parent, pipe, recovery)
        if not recovery["retry"]:
            return result
        commands = recovery["commands"]
        deadline = time.monotonic() + 30
        lease = ParentLease(time.monotonic())
        while time.monotonic() < deadline:
            now = time.monotonic()
            verify_peer(inspect_peer(parent.pid), parent)
            if not _selected(identity.entity) or not lease.alive(now):
                return 2
            raw = pipe.read()
            if raw is None:
                await asyncio.sleep(.05)
                continue
            command = commands.decode(raw)
            lease.renew(now)
            if command["type"] == "stop":
                return 0
            if command["type"] == "restart":
                identity = SessionIdentity(identity.entity, command["next_generation"], identity.token)
                attempt = recovery["attempt"] + 1
                require_neutral = recovery.get("require_neutral", True) if recovery.get("confirmed_classic_disconnect") else True
                break
            # Replies and cancellations already in flight belong to the closed
            # recording. Decode them for authentication/order, never replay them.
        else:
            return 2
    return 2


def _write_evidence(events, pipe, record):
    write_optional(pipe, events, "evidence", record=record)


async def _receive_once(identity, parent, pipe, recovery):
    commands, events = Channel(identity, commands=True), Channel(identity, commands=False)
    recovery["commands"] = commands
    lease = ParentLease(time.monotonic())
    device = tap = receiver = voice = voice_open = initialize = tap_start = None
    announced = False
    source_ready = asyncio.Event()
    cleanup_ok = True
    reason, stage = "stopped", "start"
    voice_enabled = False
    input_epoch = 0
    voice_evidence = deque(maxlen=16)
    voice_logs = deque(maxlen=16)
    check_rebound = False
    recheck_at = recheck = None

    def send_evidence(row):
        # Native keyboard faults may arrive from the stdout reader. Only
        # append here; the worker loop remains the sole channel writer.
        if row["kind"] not in ("voice_round", "keyboard_failure"):
            _write_evidence(events, pipe, row)
            return
        if len(voice_evidence) == voice_evidence.maxlen:
            observation.count("send_failed")
        voice_evidence.append(row)

    def send_voice(kind, attempt, data, stamp):
        nonlocal recheck_at
        if kind == "host_start":
            recheck_at = None
        fields = dict(event=kind, attempt=attempt, data=data, time=stamp)
        if kind in VOICE_LOG_EVENTS:
            if len(voice_logs) == voice_logs.maxlen:
                observation.count("send_failed")
            voice_logs.append(fields)
        else:
            pipe.write(events.encode("voice", **fields))

    def flush_voice_diagnostics():
        for records, kind in ((voice_evidence, "evidence"), (voice_logs, "voice")):
            while records:
                row = records.popleft()
                try:
                    write_optional(pipe, events, kind, **(dict(record=row) if kind == "evidence" else row))
                except Exception:
                    observation.count("send_failed")

    observation = Observation(send_evidence)
    windows_voice_summary = None
    step_started = {}
    fallback_extended = False
    rearming = recovery["attempt"] > 0
    classic_input = False
    ordinary_input_blocked = False
    keyboard_host = doubao_voice_keyboard.KeyboardHost(report=observation.keyboard_failure)
    prepare_doubao_keyboard = False
    next_wait_notice = 0.0
    link_notice = None
    native_pending = False
    unsettled_tasks = []

    def retain_native(error):
        nonlocal native_pending, cleanup_ok
        native_pending = True
        unsettled_tasks.append(error.task)
        cleanup_ok = False

    def prepare_keyboard():
        try:
            keyboard_host.warm_up()
            state = keyboard_host.preparation_status()
        except (OSError, RuntimeError) as error:
            doubao_voice_keyboard.report_failure(observation.keyboard_failure, "prepare", error=error)
            state = "failed"
        # Two connection milestones only; no additional polling or key action.
        state, _, code = state.partition("/")
        observation.keyboard_preparation(state, int(code) & 0xffffffff if code else -1)

    def start_voice(*, prepare_early=False):
        nonlocal voice, voice_open
        from .chromecast_voice_receiver import VoiceReceiver
        voice = VoiceReceiver(device, send_voice,
            detect_only=start["mode"] == "detect", observation=observation,
            direct_notifications=True, input_epoch=input_epoch,
            selected_key=identity.entity)
        voice.keyboard_host = keyboard_host
        if start["mode"] == "run":
            from .chromecast_voice_trace import ReceiverVoiceSummary
            voice.voice_summary = ReceiverVoiceSummary(observation, windows_voice_summary)
        opening = voice.open(source_ready=source_ready) if prepare_early else voice.open()
        voice_open = asyncio.create_task(opening)

    def startup_evidence():
        nonlocal deadline, fallback_extended
        # The tap runs in a thread; only this event loop owns pipe sequencing.
        poll = getattr(tap, "poll_startup", None)
        if poll is not None:
            for row in poll():
                if (not fallback_extended and row is not None and row.get("step") == "gadget_fallback"
                        and row.get("state") == "begin"):
                    deadline = max(deadline, time.monotonic() + 35)
                    fallback_extended = True
                observation.hid_startup(row)

    def diagnostic(phase, cause, details=None, *, step=None):
        try:
            current = stage if step is None else step
            now = time.monotonic()
            if phase == "begin":
                step_started[current] = now
            started = step_started.get(current)
            elapsed = min(2**31 - 1, max(0, int((now - started) * 1000))) if started is not None else -1
            pipe.write(events.encode("diagnostic", stage=current, phase=phase, reason=cause,
                                     elapsed_ms=elapsed,
                                     **(details if details is not None else empty_stop_details())))
        except Exception:
            pass

    try:
        while True:
            if not lease.alive(time.monotonic()):
                raise PipeError("peer_lost")
            raw = pipe.read()
            if raw is not None:
                start = commands.decode(raw)
                if start["type"] != "start":
                    raise PipeError("invalid_message")
                voice_enabled = start.get("voice", False)
                break
            await asyncio.sleep(.02)
        stage = "selection"
        observation.stage(start["mode"])
        if not _selected(identity.entity):
            raise PipeError("source_unconfirmed")
        if start["mode"] == "setup":
            reason = "configured"
            cleanup_ok = True
            return 0

        if start.get("private_work_directory") and recovery["attempt"] == 0:
            stage = "working_directory"
            diagnostic("begin", WORK_DIRECTORY_FAILED)
            try:
                _use_private_work_directory()
            except (OSError, hid_elevation_windows.HidElevationError):
                raise PipeError(WORK_DIRECTORY_FAILED) from None
            diagnostic("done", WORK_DIRECTORY_FAILED)

        stage = "device_open"
        device = SelectedDevice(identity.entity)
        device.cleanup_observer = observation.voice_cleanup
        device.open_observer = observation.hid_startup
        initialize = asyncio.create_task(device.open(require_input=False))
        deadline = time.monotonic() + 20
        last_peer = 0.0
        while True:
            now = time.monotonic()
            if not lease.alive(now):
                raise PipeError("peer_lost")
            if now - last_peer >= 1:
                verify_peer(inspect_peer(parent.pid), parent)
                if not _selected(identity.entity):
                    raise PipeError("source_unconfirmed")
                if tap is not None and tap_start is None and not tap.source_alive():
                    raise PipeError("capture_lost" if classic_input else "hid_source_unconfirmed")
                last_peer = now
            stop = False
            for _ in range(32):
                raw = pipe.read()
                if raw is None:
                    break
                command = commands.decode(raw)
                lease.renew(now)
                if command["type"] == "stop":
                    stop = True
                    break
                if command["type"] == "recover":
                    raise PipeError("capture_lost")
                if command["type"] == "restart":
                    raise PipeError("invalid_message")  # Only after confirmed cleanup.
                if command["type"] == "voice_host" and voice:
                    voice.host(command)
                elif command["type"] == "voice_cancel":
                    input_epoch = max(input_epoch, command["input_epoch"])
                    if voice:
                        voice.cancel_input(input_epoch)
            if stop:
                break
            if device.changed.is_set():
                raise PipeError("radio_ambiguous")
            if initialize is not None:
                if not initialize.done():
                    if now > deadline:
                        observation.hid_startup(startup_record("wait_device", "failed", started=deadline - 20,
                                                              reason="device_open_timeout"))
                        raise PipeError("source_unconfirmed")
                    await asyncio.sleep(.02)
                    continue
                await initialize
                initialize = None
                stage = "capture"
                receiver = HidButtonReceiver(identity.entity, identity.generation)
                classic_input = isinstance(getattr(device, "classic_input_model", None), tuple)
                if classic_input:
                    options = {}
                    from .xiaomi_input_recovery_windows import chromecast_keyboard_binding

                    try:
                        binding = chromecast_keyboard_binding(identity.entity)
                    except (OSError, ValueError):
                        binding = None
                    # A sleeping remote retains its verified driver binding.
                    # ClassicInput waits for the selected live link before
                    # opening this endpoint, so do not pick ETW just for sleep.
                    if binding and binding.enhanced:
                        options["bound_keyboard"] = binding.instance
                    check_rebound = not options and start["mode"] == "run" and recovery["attempt"] > 0
                    if not options and start["mode"] == "run" and recovery["attempt"] == 0:
                        # Restore the capture prerequisite for the verified classic route.
                        # Passive detection and reconnect do not change Windows settings.
                        try:
                            enable_sensitive_logging()
                        except OSError:
                            raise PipeError("sensitive_logging_enable_failed") from None
                    rearming = rearming and recovery.get("require_neutral", True)
                    from .chromecast_classic_input import ChromecastClassicInput
                    tap = ChromecastClassicInput(device, identity, observation=observation, **options)
                    if voice_enabled and start["mode"] == "run":
                        from .chromecast_voice_trace import WindowsVoiceSummary
                        windows_voice_summary = tap.voice_summary = WindowsVoiceSummary(observation)
                    tap_start = asyncio.create_task(tap.start())
                    if voice_enabled and start["mode"] == "run":
                        settings = config.load_config(config.config_path())
                        prepare_doubao_keyboard = _should_prepare_keyboard(settings)
                        if prepare_doubao_keyboard:
                            prepare_keyboard()
                else:
                    if getattr(device, "google_tv_input", False) is True:
                        tap = GoogleTvInput(identity.entity, collect_key_samples=start["mode"] == "run")
                    elif not getattr(sys, "frozen", False):
                        tap = HidTap(identity.entity)
                    else:
                        raise PipeError("unsupported_layout")
                    tap_start = asyncio.create_task(asyncio.to_thread(tap.start))
                tap_started = time.monotonic()
                deadline = tap_started + 25
                observation.stage("hid_primary_start")
                if voice_enabled and not classic_input and start["mode"] == "run" and not getattr(device, "google_tv_input", False):
                    # Start the Windows connection for the paired device while the
                    # input source starts. Device discovery still waits for ready.
                    start_voice(prepare_early=True)
            if tap_start is not None:
                startup_evidence()
                if not tap_start.done():
                    if classic_input and start["mode"] == "run":
                        notice = ("waiting_classic_wake" if tap.waiting_for_link else
                                  "checking_classic_link" if getattr(tap, "preparing_link", False) is True else None)
                        if notice is not None and (notice != link_notice or now >= next_wait_notice):
                            # Preserve the heartbeat for sleep and bounded link checks.
                            observation.stage(notice)
                            deadline = now + 25
                            next_wait_notice = now + 5
                        link_notice = notice
                    if now > deadline:
                        observation.hid_startup(startup_record("wait_start", "failed",
                                                              started=tap_started,
                                                              reason="startup_timeout"))
                        raise PipeError("hid_capture_failed")
                    await asyncio.sleep(.02)
                    continue
                completed_start, tap_start = tap_start, None
                try:
                    await completed_start
                except PendingCleanup as error:
                    retain_native(error)
                    if str(error) == "classic_link_query_timeout":
                        diagnostic("failed", "cleanup_unconfirmed", step="tap_start_wait")
                    raise
                except Exception as error:
                    code = str(error)
                    if classic_input and code in DIAGNOSTIC_REASONS:
                        raise PipeError(code) from None
                    raise PipeError(code if code in {"hid_source_unconfirmed", "hid_symbol_unavailable",
                                                     WORK_DIRECTORY_FAILED}
                                    else "hid_capture_failed") from None
                finally:
                    startup_evidence()
                deadline = time.monotonic() + 5
            stage = "receive"
            startup_evidence()
            for kind, payload, stamp in tap.poll():
                if kind == "hid_flow":
                    observation.hid_flow(payload)
                    continue
                if kind == "error":
                    startup_evidence()
                    raise PipeError("hid_capture_failed")
                if kind == "hook_ready":
                    if not receiver.ready:
                        if not tap.source_alive():
                            raise PipeError("hid_source_unconfirmed")
                        receiver.confirm_source()
                        if prepare_doubao_keyboard:
                            prepare_keyboard()
                        pipe.write(events.encode("ready"))
                        announced = True
                        if check_rebound:
                            recheck_at = time.monotonic() + _RECHECK_AFTER
                        source_ready.set()
                        observation.stage("hid_primary_ready")
                        observation.stage("source_ready")
                    continue
                if classic_input and receiver.ready and kind == "input_payload_unavailable":
                    ordinary_input_blocked = True
                    edges = receiver.cancel_held(stamp)
                    if not rearming:
                        for edge in edges:
                            pipe.write(events.encode_edge(edge))
                            observation.count("hid_edges")
                    diagnostic("failed", kind, payload, step="ordinary_input")
                    continue
                if kind != "report" or not receiver.ready:
                    continue
                try:
                    value = bytes.fromhex(payload)
                except (TypeError, ValueError):
                    raise PipeError("hid_capture_failed") from None
                if not 0 <= time.monotonic() - stamp <= 1:
                    raise PipeError("capture_lost")
                if ordinary_input_blocked:
                    if value != bytes(8):
                        continue
                    ordinary_input_blocked = False
                    diagnostic("done", "input_payload_unavailable", step="ordinary_input")
                observation.count("ordinary")
                recheck_at = None
                edges = receiver.feed(value, stamp)
                if receiver.stopped:
                    diagnostic("failed", receiver.reason, receiver.stop_details)
                    raise PipeError(receiver.reason)
                if rearming:
                    # A held key observed again after reattachment is not a new
                    # press. Require a neutral report before accepting a down.
                    if value == bytes(8):
                        rearming = False
                    continue
                for edge in edges:
                    pipe.write(events.encode_edge(edge))
                    observation.count("hid_edges")
                if voice is not None and value[0] and not receiver.stopped:
                    voice.note_activity(stamp)
            if not announced and now > deadline:
                observation.hid_startup(startup_record("wait_ready", "failed", started=deadline - 5,
                                                      reason="ready_timeout"))
                raise PipeError("hid_capture_failed")
            if announced and voice_enabled and voice is None:
                start_voice()
            if voice is not None:
                for attribute, value, stamp in device.poll_voice():
                    voice.notification(attribute, value, stamp)
                    if recheck_at is not None and voice.gate.state != "idle":
                        # A microphone test consumes notifications without a host_start.
                        recheck_at = None
                if voice_open.done():
                    await voice_open
                    if voice.retry_ready():
                        voice_open = asyncio.create_task(voice.open())
                    else:
                        await voice.tick()
            # Check only a silent rebound, once. Keep processing the pipe and
            # capture while the uncached read is pending. Real input wins races.
            if recheck is not None:
                if recheck.done():
                    if recheck_at is not None:
                        stage = "source_probe"
                        if recheck.cancelled():
                            raise PipeError("source_timeout")
                        recheck.result()
                    elif not recheck.cancelled():
                        recheck.exception()
                    recheck = recheck_at = None
                elif now >= recheck_deadline and recheck_at is not None:
                    stage = "source_probe"
                    raise PipeError("source_timeout")
                elif recheck_at is None and not recheck.cancelling():
                    recheck.cancel()
            elif (recheck_at is not None and now >= recheck_at
                  and (voice_open is None or voice_open.done())):
                recheck = asyncio.create_task(tap.confirm_reception())
                recheck_deadline = now + _RECHECK_TIMEOUT
            # Audio, host stop, actual state and key edges take precedence.
            flush_voice_diagnostics()
            observation.flush()
            await asyncio.sleep(.05)
        cleanup_ok = True
    except Exception as error:
        if classic_input and announced and str(error) == "capture_lost":
            recovery["confirmed_classic_disconnect"] = (
                device._connection_status() == 0 or getattr(tap.source, "reason", None) == "connection_changed")
            # Never replay a held control. An idle, proven previous connection
            # has no release to wait for on the newly verified handle.
            recovery["require_neutral"] = receiver.button is not None or rearming
        observation.hid_startup(startup_record("worker_failure", "failed", error=error,
                                              details={"worker_stage": stage}))
        reason = str(error) if str(error) in DIAGNOSTIC_REASONS else "capture_failed"
        if classic_input and reason in ("invalid_acl_length", "stale_source_packet"):
            source = tap.source if tap is not None else None
            diagnostic("failed", reason, source.stop_details if source is not None else None)
        elif receiver is None or not receiver.stopped:
            diagnostic("failed", reason)
        if classic_input and ((announced and reason in (
                "stale_source_packet", "replaced_fragment", "orphan_fragment", "fragment_timeout"))
                or (recovery["attempt"] and reason == "source_timeout")):
            # Keep the precise failure above. A gap in the captured stream does
            # not prove a disconnect: stop the old mic before a bounded retry.
            reason = "capture_lost"
    finally:
        observation.stage("stop")
        disconnected_link = recovery.get("confirmed_classic_disconnect", False)
        if voice is not None and (getattr(voice, "_stop_repair", None) is not None
                                  or getattr(voice, "_restore_stop", None) is not None):
            voice.stop()  # Prevent reopening while asynchronous teardown is in progress.
        if windows_voice_summary is not None:
            windows_voice_summary.finish("service_stopped" if reason == "stopped" else "capture_lost")
        voice_summary = getattr(voice, "voice_summary", None)
        if voice_summary is not None:
            voice_summary.finish("service_stopped" if reason == "stopped" else "receiver_failed",
                                 time.monotonic(), reason="receiver_stop")
        voice_idle_confirmed = False
        capture_released = tap is None
        if recheck is not None:
            try:
                await finish_cleanup(recheck, cancel=True)
            except PendingCleanup as error:
                retain_native(error)
                diagnostic("failed", "cleanup_unconfirmed", step="source_probe")
        if tap is not None:
            tap.abort_start()
        if not announced and voice_open is not None and not voice_open.done():
            # Do not keep preparing voice while the aborted input startup settles.
            voice_open.cancel()
        if initialize is not None:
            stage = "initialize_cancel"
            diagnostic("begin", reason)
            try:
                await finish_cleanup(initialize, cancel=True)
                diagnostic("done", reason)
            except PendingCleanup as error:
                retain_native(error)
                diagnostic("failed", "cleanup_unconfirmed")
        link_start_pending = False
        if tap_start is not None:
            stage = "tap_start_wait"
            diagnostic("begin", reason)
            try:
                if classic_input and getattr(tap, "preparing_link", False) is True:
                    # No driver or capture has been installed in this phase.
                    await finish_cleanup(tap_start, cancel=True)
                    start_error = None if tap_start.cancelled() else tap_start.exception()
                    if isinstance(start_error, PendingCleanup):
                        raise start_error
                else:
                    await tap_start
            except PendingCleanup as error:
                link_start_pending = True
                capture_released = True
                retain_native(error)
                diagnostic("failed", "cleanup_unconfirmed")
            except (Exception, asyncio.CancelledError):
                # Awaiting a failed startup is not a second cleanup failure.
                diagnostic("done", reason)
            else:
                diagnostic("done", reason)
            finally:
                startup_evidence()
        if tap is not None and not link_start_pending:
            stage = "capture_stop"
            diagnostic("begin", reason)
            loop = asyncio.get_running_loop()
            def tap_diagnostic(step, phase):
                # Channel sequencing belongs to the event loop, including
                # voice notifications that may still arrive during detach.
                loop.call_soon_threadsafe(lambda: diagnostic(
                    phase, "cleanup_failed" if phase == "failed" else reason, step=step))
            try:
                tap_clean = await asyncio.to_thread(tap.close, diagnostic=tap_diagnostic)
            except Exception:
                cleanup_ok = False
                diagnostic("failed", "cleanup_failed")
            else:
                cleanup_ok = cleanup_ok and tap_clean is not False
                capture_released = tap_clean is True
                diagnostic("done" if tap_clean is not False else "failed",
                           reason if tap_clean is not False else "cleanup_failed")
            finally:
                startup_evidence()
                if classic_input:
                    try:
                        tap.report_capture_flow()
                    except Exception:
                        pass  # Capture counts never affect cleanup.
        if voice is not None:
            stage = "voice_stop"
            if not disconnected_link:
                diagnostic("begin", reason)
            try:
                if voice_open is not None and not voice_open.done():
                    await finish_cleanup(voice_open, cancel=True)
                voice.stop()
                # After the selected connection is lost, stop() cancels the
                # host recording. close() settles pending work without sending
                # a queued stop command or consuming a late physical release.
                if not disconnected_link:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not voice.hardware_stopped:
                        if device is not None:
                            for attribute, value, stamp in device.poll_voice():
                                voice.notification(attribute, value, stamp)
                        await voice.tick()
                        await asyncio.sleep(.02)
                    cleanup_ok = cleanup_ok and voice.hardware_stopped
                    voice_idle_confirmed = (getattr(voice, "available", False) is True
                        and getattr(voice, "detect_only", True) is False and voice.hardware_stopped)
                    diagnostic("done" if voice.hardware_stopped else "failed",
                               reason if voice.hardware_stopped else "cleanup_unconfirmed")
            except PendingCleanup as error:
                native_pending = True
                unsettled_tasks.append(error.task)
                cleanup_ok = False
                diagnostic("failed", "cleanup_unconfirmed")
            except Exception:
                cleanup_ok = False
                diagnostic("failed", "cleanup_failed")
            finally:
                stage = "voice_close"
                diagnostic("begin", reason)
                try:
                    await finish_cleanup(asyncio.create_task(voice.close()))
                    diagnostic("done", reason)
                except PendingCleanup as error:
                    native_pending = True
                    unsettled_tasks.append(error.task)
                    cleanup_ok = False
                    diagnostic("failed", "cleanup_unconfirmed")
                except Exception:
                    cleanup_ok = False
                    diagnostic("failed", "cleanup_failed")
        try:
            await asyncio.to_thread(keyboard_host.close)
        except (OSError, RuntimeError, TimeoutError):
            cleanup_ok = False
            diagnostic("failed", "cleanup_failed", step="input_release")
        if receiver is not None:
            stage = "input_release"
            diagnostic("begin", reason)
            for edge in receiver.stop(time.monotonic()):
                try:
                    if announced and not events.closed:
                        pipe.write(events.encode_edge(edge))
                except Exception:
                    pass
            diagnostic("done", reason)
        if device is not None and not native_pending:
            stage = "device_voice_close"
            diagnostic("begin", reason)
            try:
                if disconnected_link:
                    await device.close_voice(disconnected_link=True)
                elif voice_idle_confirmed and (classic_input or getattr(device, "google_tv_input", False) is True):
                    await device.close_voice(disconnected_idle=True)
                else:
                    await device.close_voice()
            except Exception:
                cleanup_ok = False
                diagnostic("failed", "cleanup_failed")
            else:
                diagnostic("done", reason)
            native_pending = getattr(device, "cleanup_pending", False) is True
        if device is not None and not native_pending:
            stage = "device_close"
            diagnostic("begin", reason)
            try:
                device.close()
            except Exception:
                cleanup_ok = False
                diagnostic("failed", "cleanup_failed")
            else:
                diagnostic("done", reason)
        stage = "observation_flush"
        diagnostic("begin", reason)
        flush_voice_diagnostics()
        observation.flush(final=True)
        diagnostic("done", reason)
        if native_pending:
            if capture_released:
                # Do not close native owners under an in-flight operation or
                # enter asyncio.run's unbounded cancellation/finalizer path.
                # The authenticated entry retires ONLY this receiver process;
                # the parent still requires an OS-confirmed process exit.
                raise RetireWorker("cleanup_unconfirmed")
            # A hook that did not detach is not permission to force an exit.
            # Preserve its owner and the original completion wait in this
            # separate failure branch, rather than guessing it is safe.
            if device is not None and getattr(device, "cleanup_pending", False) is True:
                unsettled_tasks.append(device._voice_cleanup_pending)
            if unsettled_tasks:
                await asyncio.wait(unsettled_tasks)
        if cleanup_ok and not events.closed:
            try:
                if events.input_completed or recovery.get("confirmed_classic_disconnect"):
                    recovery["attempt"] = 0
                retry = (commands.recovery_enabled and (announced or recovery["attempt"] > 0)
                         and recovery["attempt"] < len(RECOVERY_DELAYS)
                         and reason in RECOVERABLE_RECEIVE_REASONS and not commands.closed)
                pipe.write(events.encode("retry" if retry else
                    "stopped" if reason in ("stopped", "configured") else "error", reason=reason))
                recovery["retry"] = retry
            except Exception:
                pass
    return 0 if cleanup_ok else 2
