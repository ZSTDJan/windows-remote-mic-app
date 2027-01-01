"""Google receiver: selected HID input and same-device WinRT ATVV notifications.

The legacy BTHPORT trace is never a readiness gate or an input source here.
"""
from __future__ import annotations

import asyncio
import os
import time

from . import config, hid_elevation_windows, remote_selection
from .chromecast_buttons import HidButtonReceiver, empty_stop_details
from .chromecast_channel import (Channel, ParentLease, SessionIdentity, DIAGNOSTIC_REASONS,
                                RECOVERY_DELAYS, RECOVERABLE_RECEIVE_REASONS, VOICE_SESSION_STALLED)
from .chromecast_device_windows import SelectedDevice
from .chromecast_hid_tap_windows import HidTap, startup_record
from .chromecast_observation import Observation
from .chromecast_cleanup import PendingCleanup, RetireWorker, finish_cleanup
from .chromecast_pipe_windows import PipeError, inspect_peer, verify_peer
from .receiver_startup_errors import WORK_DIRECTORY_FAILED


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
    for attempt in range(len(RECOVERY_DELAYS) + 1):
        recovery = dict(attempt=attempt, retry=False)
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
                break
            # Replies and cancellations already in flight belong to the closed
            # recording. Decode them for authentication/order, never replay them.
        else:
            return 2
    return 2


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
    observation = Observation(lambda row: pipe.write(events.encode("evidence", record=row)))
    step_started = {}
    fallback_extended = False
    rearming = recovery["attempt"] > 0

    def start_voice(*, prepare_early=False):
        nonlocal voice, voice_open
        from .chromecast_voice_receiver import VoiceReceiver
        voice = VoiceReceiver(device, lambda kind, attempt, data, stamp:
            pipe.write(events.encode("voice", event=kind, attempt=attempt, data=data, time=stamp)),
            detect_only=start["mode"] == "detect", observation=observation,
            direct_notifications=True, input_epoch=input_epoch)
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
                    raise PipeError("hid_source_unconfirmed")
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
                if tap is not None:
                    tap.abort_start()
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
                tap = HidTap(identity.entity)
                tap_start = asyncio.create_task(asyncio.to_thread(tap.start))
                tap_started = time.monotonic()
                deadline = tap_started + 25
                observation.stage("hid_primary_start")
                if voice_enabled and start["mode"] == "run" and not getattr(device, "google_tv_input", False):
                    # Start the Windows connection for the paired device while the
                    # input source starts. Device discovery still waits for ready.
                    start_voice(prepare_early=True)
            if tap_start is not None:
                startup_evidence()
                if not tap_start.done():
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
                except Exception as error:
                    code = str(error)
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
                        pipe.write(events.encode("ready"))
                        announced = True
                        source_ready.set()
                        observation.stage("hid_primary_ready")
                        observation.stage("source_ready")
                    continue
                if kind != "report" or not receiver.ready:
                    continue
                try:
                    value = bytes.fromhex(payload)
                except (TypeError, ValueError):
                    raise PipeError("hid_capture_failed") from None
                if not 0 <= time.monotonic() - stamp <= 1:
                    raise PipeError("capture_lost")
                observation.count("ordinary")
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
                if voice_open.done():
                    await voice_open
                    if voice.retry_ready():
                        voice_open = asyncio.create_task(voice.open())
                    else:
                        await voice.tick()
                    # A fail-closed 'blocked' cleanup can leave the remote
                    # firmware believing the ATVV session is still open, so it
                    # never sends AUDIO_START (mic LED off, no new audio). No
                    # in-session path can recover that safely. Rebuild the
                    # whole receiver session through the proven retry chain.
                    if getattr(voice, "session_stalled", lambda _now: False)(now):
                        diagnostic("failed", VOICE_SESSION_STALLED)
                        # The stalled remote never answers MIC_CLOSE; its GATT
                        # stream dies with this session anyway. Drop that
                        # liability so cleanup can confirm and the retry event
                        # is actually emitted. Gate state/host hotkey stay
                        # owned until the runtime rebuilds the whole session.
                        voice.abandon_for_session_rebuild()
                        raise PipeError(VOICE_SESSION_STALLED)
            observation.flush()
            await asyncio.sleep(.05)
        cleanup_ok = True
    except Exception as error:
        observation.hid_startup(startup_record("worker_failure", "failed", error=error,
                                              details={"worker_stage": stage}))
        reason = str(error) if str(error) in DIAGNOSTIC_REASONS else "capture_failed"
        if receiver is None or not receiver.stopped:
            diagnostic("failed", reason)
    finally:
        observation.stage("stop")
        native_pending = False
        unsettled_tasks = []
        capture_released = tap is None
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
                native_pending = True
                unsettled_tasks.append(error.task)
                cleanup_ok = False
                diagnostic("failed", "cleanup_unconfirmed")
        if tap_start is not None:
            stage = "tap_start_wait"
            diagnostic("begin", reason)
            try:
                await tap_start
            except Exception:
                # Awaiting a failed startup is not a second cleanup failure.
                diagnostic("done", reason)
            else:
                diagnostic("done", reason)
            finally:
                startup_evidence()
        if tap is not None:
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
        if voice is not None:
            stage = "voice_stop"
            diagnostic("begin", reason)
            try:
                if voice_open is not None and not voice_open.done():
                    await finish_cleanup(voice_open, cancel=True)
                voice.stop()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not voice.hardware_stopped:
                    if device is not None:
                        for attribute, value, stamp in device.poll_voice():
                            voice.notification(attribute, value, stamp)
                    await voice.tick()
                    await asyncio.sleep(.02)
                cleanup_ok = cleanup_ok and voice.hardware_stopped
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
                retry = (commands.recovery_enabled and (announced or recovery["attempt"] > 0)
                         and recovery["attempt"] < len(RECOVERY_DELAYS)
                         and reason in RECOVERABLE_RECEIVE_REASONS and not commands.closed)
                pipe.write(events.encode("retry" if retry else
                    "stopped" if reason in ("stopped", "configured") else "error", reason=reason))
                recovery["retry"] = retry
            except Exception:
                pass
    return 0 if cleanup_ok else 2
