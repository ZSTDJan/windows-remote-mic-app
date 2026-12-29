"""Main-process voice consumer; reuses the existing output and host shortcut.

Callbacks only enqueue bounded messages. A single host handles preparation,
decode and cleanup. No audio is logged or saved. WeType's existing microphone
confirmation is the first supported startup proof; it is not visual bubble OCR.
"""
from __future__ import annotations
from collections import deque
import hashlib
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable
from .voice_audio_session import VoiceAudioSession
from .logging_setup import log_diagnostic
from .voice_shortcut_session import (
    VoiceShortcutSession, _VOICE_HOTKEY_BACKEND_MARKED, _VOICE_HOTKEY_BACKEND_CHATTERFLY,
)

from .chromecast_voice_audio import ChromecastAudioSession, FRAMED_8K_ERRORS
from .atvv_session import ATVVProtocolError
from .chromecast_voice import READY_LIMITED_HOLD, parse_start_epoch
from .chromecast_host_activity import (
    CaptureWatch,
    read_doubao_capture,
    read_sogou_capture,
)
from .chromecast_wetype_toggle import ToggleShortcut
if not getattr(sys, "frozen", False):
    from . import chromecast_doubao_handsfree
from . import doubao_voice_keyboard
from . import chromecast_wetype_finish
from . import config
from . import hotkey
from .audio_playback import SOURCE_SAMPLE_RATE_HZ
from .audio_playback_worker import DEFAULT_FLUSH_TIMEOUT_SECONDS
from . import sogou_submit_windows
from . import voice_playback_session_windows as playback_sessions
from . import wetype_control_windows
from . import bridge_runtime_status as status, voice_controller, key_detection_bridge, win32_input, voice_program_manager
from . import app_voice_controls, workbuddy_voice
from . import chatterfly_control_windows, local_transcription, voice_route


_OUTPUT_BLOCK_SAMPLES = 1600
_LONG_BACKLOG_BLOCK_SAMPLES = 3200
_HOST_START_TIMEOUT_SECONDS = 9
_APP_HOLD_PROVIDERS = app_voice_controls.PRESETS.keys()
_MAX_STARTUP_SAMPLES = SOURCE_SAMPLE_RATE_HZ * _HOST_START_TIMEOUT_SECONDS
_DOUBAO_START_WAIT_SECONDS = 2.0
_DOUBAO_SERVICE_RECHECK_SECONDS = .1


@dataclass
class _DoubaoStartup:
    target: doubao_voice_keyboard.focus.InputTarget
    trigger: str
    input_epoch: int | None
    deadline: float
    activation: wetype_control_windows._StaOperation | None
    next_service_check: float = 0.0


@dataclass(frozen=True)
class VoiceHostServices:
    """Only the shared capabilities used by the Chromecast recording policy."""
    audio: VoiceAudioSession
    shortcut: VoiceShortcutSession
    settings: Callable
    config_root: object
    logger: object
    configured_backend: Callable
    voice_mapping_enabled: Callable
    ensure_key_tracking: Callable
    reload_settings: Callable
    apply_pending_settings: Callable
    begin_diagnostic: Callable
    finish_diagnostic: Callable
    set_active: Callable
    set_result: Callable
    wait_sogou: Callable
    disable_forwarding: Callable
    local_voice: local_transcription.LocalTranscription | None = None


class VoiceHost:
    def __init__(self, services: VoiceHostServices):
        self.services = services
        self.client = None
        self.limited_hold = False
        self.events = queue.Queue(maxsize=256)
        self.stopping = threading.Event()
        self.input_lost = threading.Event()
        self.input_epoch = 0
        self._input_lock = threading.Lock()
        self.thread = None
        self._cleanup_lock = threading.Lock()
        self.attempt = 0
        self._release_failure_reported_attempt = None
        self.state = "idle"
        self.confirmed = False
        self.ready_sent = False
        self.engaged = False
        self.diagnostic_started = False
        self.closed = True
        self.decoder = None
        self.pending_pcm = deque()
        self.pending_samples = 0
        self._output_pcm = []
        self._output_block_samples = _OUTPUT_BLOCK_SAMPLES
        self._playback_cleanup_pending = False
        self._waiting_chatterfly = False
        self.start_at = 0.0
        self.failure_result = None
        self.provider = "wetype"
        self.capture_watch = None
        self._capture_watch_status = None
        self._tracking_loss_seen = False
        self._tracking_loss_at = 0.0
        self._tracking_keys_released = False
        self._toggle = None
        self._toggle_stop_sent = False
        self._sogou_finish_attempted = False
        self._wetype_finish_binding = chromecast_wetype_finish.TargetBinding()
        self._wetype_finish_attempted = False
        self._toggle_playback_guard = None
        self._toggle_guard_deadline = self._toggle_guard_next = 0.0
        self._hold_backend = None
        self._hold_tokens = None
        self._doubao_physicalizer_generation = None
        self._doubao_handsfree = False
        self._doubao_keyboard = False
        self._doubao_startup: _DoubaoStartup | None = None
        self._doubao_keyboard_finish_result = None
        self._doubao_finish_attempted = False
        self._settings_claimed = False
        self._cancelled_attempts = set()
        self._diagnostic_operation_id = None
        self._diagnostic_counts = dict(received_frames=0, received_bytes=0, decoded_samples=0,
                                       ignored_frames=0, startup_discarded_samples=0)
        self._diagnostic_ignored_events = set()
        self._diagnostic_last_audio = 0.0
        self._capture_observation_signature = None

    def _observe(self, phase, *, failure=False, **fields):
        log_diagnostic(self.services.logger, 'voice_operation',
                       operation_id=getattr(self, '_diagnostic_operation_id', None),
                       failure=failure, phase=phase, attempt=self.attempt, provider=self.provider,
                       state=self.state, confirmed=self.confirmed, closed=self.closed,
                       last_audio_age_ms=round((time.monotonic() - self._diagnostic_last_audio) * 1000)
                       if self._diagnostic_last_audio else -1,
                       buffered_samples=self.pending_samples, output_buffer_samples=len(self._output_pcm),
                       **getattr(self, '_diagnostic_counts', {}), **fields)

    def start(self, client):
        with self._input_lock:
            self.client = client
            if self.input_epoch:
                client.cancel_voice(self.input_epoch)
        self.thread = threading.Thread(target=self._run, name="chromecast-voice-host", daemon=True)
        self.thread.start()

    def enqueue(self, event):
        if self.stopping.is_set():
            return
        try:
            with self._input_lock:
                epoch = (parse_start_epoch(event.get("data")) if event.get("event") == "host_start"
                         else self.input_epoch)
                # The stalled receiver has already stopped accepting packets.
                # Process its queued audio in order before starting normal cleanup.
                drain_local = (self.provider == local_transcription.PROVIDER
                               and event.get("data") in ("released", "second_press", "time_limit", "device_ended"))
                if event.get("event") == "host_stop" and event.get("data") != "audio_stalled" and not drain_local:
                    self._cancelled_attempts.add(int(event.get("attempt", 0)))
                    if len(self._cancelled_attempts) > 32:
                        self._cancelled_attempts.discard(min(self._cancelled_attempts))
                self.events.put_nowait(dict(event, _input_epoch=epoch,
                                            _received_at=time.monotonic()))
        except queue.Full:
            self.request_stop()
            if self.client:
                self.client.cancel.set()

    def request_stop(self):
        self.stopping.set()
        if self.services.local_voice is not None:
            self.services.local_voice.cancel()

    def cancel_recording(self):
        """Cancel on tracker loss without destroying the reusable voice services.

        The receiver cancels its pending press; its epoch on each start also
        rejects old starts still in transit when the tracker recovers.
        """
        if self.services.local_voice is not None:
            self.services.local_voice.cancel()
        with self._input_lock:
            self.input_epoch += 1
            self.input_lost.set()
            if self.client:
                self.client.cancel_voice(self.input_epoch)

    def cancel_recording_and_wait(self, timeout):
        """Give a failing right-Alt hook a bounded window to deliver owned UPs."""

        self.cancel_recording()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not self.closed and time.monotonic() < deadline:
            time.sleep(.01)
        return self.closed

    def stop(self):
        self.request_stop()
        if self.thread:
            self.thread.join(6)
        if self.thread and not self.thread.is_alive() and not self.closed:
            self._close_resources()
        if self.thread and self.thread.is_alive() or not self.closed:
            snapshot = (bool(self.thread and self.thread.is_alive()), self.closed,
                        self.services.audio.writer is not None, self.services.audio.sink is not None)
            if snapshot != getattr(self, "_last_stop_snapshot", None):
                self._last_stop_snapshot = snapshot
                self.services.logger.warning(
                    "Chromecast voice stop pending: thread_alive=%s closed=%s writer_present=%s playback_present=%s",
                    *snapshot)
            raise RuntimeError("语音清理尚未确认，暂时不能切换设备。")

    def reply(self, result):
        if self.client and self.attempt:
            if result == "release_failed":
                if self.attempt == self._release_failure_reported_attempt:
                    return
                if self.client.voice_host(self.attempt, result):
                    self._release_failure_reported_attempt = self.attempt
            else:
                # A final release may be requested again after the receiver
                # entered STOP, even if the host had already closed.
                self.client.voice_host(self.attempt, result)

    def _attempt_cancelled(self, attempt):
        with self._input_lock:
            return attempt in self._cancelled_attempts

    def _start_host(self, attempt, input_epoch=None):
        services = self.services
        if self.state != "idle" or not self.closed or attempt <= self.attempt:
            return
        # Refresh before claiming the settings services.  Once claimed, a reload
        # can only become pending, so provider/mode/backend/hotkey cannot be
        # mixed across one attempt.
        services.reload_settings()
        with services.shortcut.lock:
            if self.state != "idle" or not self.closed or attempt <= self.attempt:
                return
            self.attempt, self.state = attempt, "starting"
            self.start_at = time.monotonic()
            self.closed = False
            self._settings_claimed = True
            self.confirmed = self.ready_sent = False
            self.engaged = False
            self.failure_result = None
            self.capture_watch = None
            self._capture_watch_status = None
            self._tracking_loss_seen = False
            self._tracking_loss_at = 0.0
            self._tracking_keys_released = False
            self._toggle = None
            self._toggle_stop_sent = False
            self._sogou_finish_attempted = False
            self._wetype_finish_binding = chromecast_wetype_finish.TargetBinding()
            self._wetype_finish_attempted = False
            self._toggle_playback_guard = None
            self._hold_backend = None
            self._hold_tokens = None
            self._doubao_physicalizer_generation = None
            self._doubao_handsfree = False
            self._doubao_keyboard = False
            self._doubao_keyboard_finish_result = None
            self._doubao_finish_attempted = False
            self.pending_pcm.clear()
            self.pending_samples = 0
            self._output_pcm.clear()
            self._output_block_samples = _OUTPUT_BLOCK_SAMPLES
            self._playback_cleanup_pending = False
            self._waiting_chatterfly = False
            if voice_route.uses_local(services.settings()):
                self.provider = local_transcription.PROVIDER
                issue = None
            else:
                self.provider = voice_program_manager.normalize_voice_program_settings(
                    services.settings().get("voice_program")
                )["provider"]
                issue = voice_program_manager.voice_configuration_issue(
                    services.settings().get("voice_program")
                )
            trigger = str(
                services.settings().get("remote_recording_mode", "hold")
            ).strip().lower()
        generation = getattr(getattr(self.client, 'identity', None), 'generation', '')
        run = generation[:12] if isinstance(generation, str) else ''
        self._diagnostic_operation_id = f'{run or uuid.uuid4().hex}:voice:{attempt}'
        self._diagnostic_counts = dict(received_frames=0, received_bytes=0, decoded_samples=0,
                                       ignored_frames=0, startup_discarded_samples=0)
        self._diagnostic_ignored_events.clear()
        self._diagnostic_last_audio = 0.0
        self._capture_observation_signature = None
        observe_audio = getattr(services.audio, 'begin_observation', None)
        if callable(observe_audio):
            observe_audio(self._diagnostic_operation_id)
        self._observe('start', run=run or 'unknown', mode=trigger,
                      backend=services.configured_backend(),
                      startup_budget_ms=_HOST_START_TIMEOUT_SECONDS * 1000)
        # The running service also owns the mapping page's detection request.
        # Claim before output/hotkey preparation; suppress this whole attempt.
        if key_detection_bridge.publish_next_button(services.config_root, "mic"):
            services.logger.info("key detection captured button=mic; mapped action suppressed")
            with services.shortcut.lock:
                self.closed, self.state = True, "stopping"
                self._settings_claimed = False
                services.apply_pending_settings()
            self.reply("failed")  # Receiver closes the observed physical stream only.
            return
        if (self.stopping.is_set() or self.input_lost.is_set()
                or self._attempt_cancelled(attempt)
                or (input_epoch is not None and input_epoch != self.input_epoch)):
            self._fail_voice("keyboard tracking changed before voice startup")
            return
        if self.provider == local_transcription.PROVIDER:
            if not services.voice_mapping_enabled() or services.local_voice is None:
                self._fail_voice("local voice mapping is disabled")
                return
            self.decoder = ChromecastAudioSession(gain_db=services.settings().get("gain_db", 10.0))
            if not services.local_voice.begin():
                self.reply("failed")
                return
            self.engaged = self.confirmed = self.ready_sent = True
            if self.stopping.is_set() or self.input_lost.is_set() or self._attempt_cancelled(attempt):
                self._stop_host()
                return
            services.set_active(True)
            self.reply("ready")
            return
        if chatterfly_control_windows.previous_close_pending():
            self.provider = voice_program_manager.VOICE_PROGRAM_CHATTERFLY
            self.failure_result = status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING
            services.set_result(self.failure_result, provider=self.provider)
            self.reply("failed")
            return
        app_target = app_voice_controls.foreground_target(services.settings(), trigger)
        if app_target is not None and services.voice_mapping_enabled():
            self.provider = app_target.preset.provider
        elif issue:
            self._fail_voice(issue)
            return
        self.decoder = ChromecastAudioSession(gain_db=services.settings().get("gain_db", 10.0))
        if self.provider in _APP_HOLD_PROVIDERS:
            with services.shortcut.lock:
                self._start_app_hold(app_target, input_epoch)
            return
        # Do not call a generic shortcut return value 'host ready'. Other host
        # proof adapters can be added without changing the recording policy.
        if (self.provider not in (
                    "wetype",
                    "sogou",
                    voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
                    voice_program_manager.VOICE_PROGRAM_CHATTERFLY,
                )
                or (self.provider == "wetype" and services.configured_backend() != "wetype_hotkey")
                or not services.voice_mapping_enabled()):
            services.logger.warning("Chromecast voice: selected provider is not supported")
            self._fail_voice("voice host is not supported or voice mapping is disabled")
            return
        with services.shortcut.lock:
            if services.shortcut.pending_tokens is not None and not services.shortcut.release_pending():
                self._fail_voice("previous voice shortcut cleanup is still pending")
                return
            if self.provider == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME and doubao_voice_keyboard.installed_service():
                if trigger == "hold" and not config.voice_hotkey_for_provider(services.settings(), self.provider):
                    self._fail_voice("请先刷新或手动录入按住型语音快捷键。")
                    return
                self._start_doubao_keyboard(trigger, input_epoch)
                return
            if (self.provider == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
                    and getattr(sys, "frozen", False)):
                self._fail_voice("当前豆包版本未适配内置虚拟键盘。")
                return
            if self.provider == "sogou":
                self._start_sogou(input_epoch)
                return
            if (
                self.provider == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
                and trigger == "toggle"
            ):
                self._start_doubao_handsfree(input_epoch)
                return
            if self.provider == voice_program_manager.VOICE_PROGRAM_CHATTERFLY:
                self._start_chatterfly(input_epoch, trigger)
                return
            if config.voice_hotkey_trigger_for_settings(services.settings()) == "toggle":
                self._start_toggle(input_epoch)
                return
            if not config.voice_hotkey_for_provider(services.settings(), self.provider):
                self._fail_voice("请先刷新或手动录入按住型语音快捷键。")
                return
            tokens = tuple(services.shortcut.hotkey.modifiers) + (services.shortcut.hotkey.key,)
            backend = services.configured_backend()
            if not win32_input.can_begin_tracked_hold(tokens):
                self._fail_voice("keyboard safety tracking is unavailable; shortcut was not sent")
                return
            if (
                self.provider == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
                and not services.ensure_key_tracking(tokens, backend)
            ):
                self._fail_voice("语音按键兼容处理不可用；未发送快捷键。")
                return
            if not services.audio.open():
                self._fail_voice("audio output could not open", status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED)
                return
            services.audio.stats.reset()
            services.begin_diagnostic(
                provider_shortcut_mode="hold",
                effective_hotkey_tokens=tokens,
                effective_backend=backend,
            )
            self.diagnostic_started = True
            self.capture_watch = CaptureWatch(
                (read_doubao_capture
                 if self.provider == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
                 else None),
                fast_start=self.provider == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
            )
            self.capture_watch.begin()
            cancelled = lambda: (
                self.stopping.is_set()
                or self.input_lost.is_set()
                or self._attempt_cancelled(attempt)
                or input_epoch is not None and input_epoch != self.input_epoch
            )
            if cancelled():
                return
            action = services.shortcut.controller.on_mic_button_pressed()
            if self.provider == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME:
                self._hold_backend = backend
                self._hold_tokens = tokens
                delivered = services.shortcut.apply(
                    action,
                    backend_override=backend,
                    tokens_override=tokens,
                    cancelled=cancelled,
                )
                self._doubao_physicalizer_generation = (
                    services.shortcut.doubao_physicalizer.generation
                )
            else:
                delivered = services.shortcut.apply(action)
            if not delivered:
                services.shortcut.controller.cancel_pending()
                if cancelled():
                    services.set_result(status.VOICE_RUNTIME_NOT_TESTED)
                    return  # Intentional startup cancellation, not host failure.
                self._fail_voice("voice shortcut was not delivered")
                return
            self.engaged = True
            if cancelled():
                return  # Poll cancels this attempt before ready/PCM can escape.
            services.set_active(True)
            services.set_result(status.VOICE_RUNTIME_ACTIVE)

    def _start_app_hold(self, target, input_epoch):
        services = self.services
        if not workbuddy_voice.cable_selected(services.settings()) or not services.audio.open():
            self._fail_voice("应用自带语音需要可用的 CABLE Input",
                             status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED)
            return
        if services.shortcut.pending_tokens is not None and not services.shortcut.release_pending():
            self._fail_voice("previous voice shortcut cleanup is still pending")
            return
        try:
            self.capture_watch = target.capture_watch()
        except OSError:
            self.capture_watch = None
        if self.capture_watch is None or not target.can_press():
            self._fail_voice("应用自带语音麦克风或操作入口不可用")
            return
        if (self.stopping.is_set() or self.input_lost.is_set()
                or self._attempt_cancelled(self.attempt)
                or input_epoch is not None and input_epoch != self.input_epoch):
            return
        self._hold_backend = app_voice_controls.BACKEND
        self._hold_tokens = ()
        services.audio.stats.reset()
        services.begin_diagnostic(provider_shortcut_mode="hold",
                                  effective_hotkey_tokens=self._hold_tokens,
                                  effective_backend=self._hold_backend)
        self.diagnostic_started = True
        services.shortcut.controller.on_mic_button_pressed()
        started = services.shortcut.start_app_recording(
            target, operation_id=self._diagnostic_operation_id,
            cancelled=lambda: self.stopping.is_set() or self.input_lost.is_set()
            or self._attempt_cancelled(self.attempt))
        if not started:
            services.shortcut.controller.cancel_pending()
            self._fail_voice("应用自带语音未能开始录音")
            return
        self.engaged = True

    def _start_chatterfly(self, input_epoch, trigger):
        services = self.services
        # Both device gestures own the same explicit start/stop session. A
        # missing shortcut or a failed keyboard hook cannot block this IPC.
        self.capture_watch = CaptureWatch(services.shortcut.chatterfly_control.activity, fast_start=True)
        self.capture_watch.begin()
        if not services.audio.open():
            self._fail_voice("audio output could not open", status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED)
            return
        services.audio.stats.reset()
        tokens = (*services.shortcut.hotkey.modifiers, services.shortcut.hotkey.key)
        self._hold_backend, self._hold_tokens = _VOICE_HOTKEY_BACKEND_CHATTERFLY, tokens
        services.begin_diagnostic(
            provider_shortcut_mode=trigger,
            effective_hotkey_tokens=tokens,
            effective_backend=_VOICE_HOTKEY_BACKEND_CHATTERFLY,
        )
        self.diagnostic_started = True
        cancelled = lambda: (
            self.stopping.is_set() or self.input_lost.is_set()
            or self._attempt_cancelled(self.attempt)
            or input_epoch is not None and input_epoch != self.input_epoch
        )
        action = services.shortcut.controller.on_mic_button_pressed()
        if not services.shortcut.apply(action, backend_override=self._hold_backend,
                                       tokens_override=tokens, cancelled=cancelled):
            services.shortcut.controller.cancel_pending()
            self._fail_voice("Chatterfly 录音启动失败或已有录音；本次未重复启动。")
            return
        self.engaged = True
        services.logger.info(
            "Chromecast Chatterfly attempt=%s transport=ipc host_state=waiting_window",
            self.attempt,
        )

    def _start_doubao_keyboard(self, trigger, input_epoch):
        pid = doubao_voice_keyboard.service_pid()
        if pid is not None:
            self._dispatch_doubao_keyboard(pid, trigger, input_epoch)
            return
        try:
            target = doubao_voice_keyboard.focus.current_target(allow_unfocused=True)
            activation = wetype_control_windows.begin_doubao_voice_activation(target)
        except (OSError, RuntimeError) as exc:
            self._observe('doubao_profile_prepare', failure=True, outcome='start_failed',
                          error_type=type(exc).__name__)
            self._fail_voice("未能为原输入框准备豆包输入法。")
            return
        self._doubao_startup = _DoubaoStartup(
            target, trigger, input_epoch, self.start_at + _DOUBAO_START_WAIT_SECONDS, activation,
        )
        self._observe('doubao_profile_prepare', outcome='waiting')

    def _cancel_doubao_startup(self):
        startup, self._doubao_startup = self._doubao_startup, None
        if startup is not None and startup.activation is not None:
            startup.activation.cancel()

    def _poll_doubao_startup(self, now):
        startup = self._doubao_startup
        if startup is None or self.stopping.is_set():
            return
        if not doubao_voice_keyboard.focus.target_is_current(startup.target):
            self._cancel_doubao_startup()
            self._observe('doubao_profile_prepare', outcome='target_changed')
            self._fail_voice("原输入框已切换，本次未发送豆包快捷键。")
            return
        if now >= startup.deadline:
            self._cancel_doubao_startup()
            self._observe('doubao_profile_prepare', failure=True, outcome='not_ready')
            self._fail_voice("豆包语音服务尚未就绪。")
            return
        if startup.activation is not None:
            if not startup.activation.settled.is_set():
                return
            try:
                startup.activation.result(0)
            except doubao_voice_keyboard.focus.ProfileConfirmationTimeout:
                # The service may already be starting in this window even if
                # TSF never acknowledged the switch. Keep the original deadline.
                self._observe('doubao_profile_prepare', outcome='profile_unconfirmed')
            except (OSError, RuntimeError) as exc:
                self._cancel_doubao_startup()
                self._observe('doubao_profile_prepare', failure=True, outcome='activation_failed',
                              error_type=type(exc).__name__)
                self._fail_voice("未能为原输入框准备豆包输入法。")
                return
            else:
                if startup.activation.input_target != startup.target:
                    self._cancel_doubao_startup()
                    self._observe('doubao_profile_prepare', outcome='target_changed')
                    self._fail_voice("原输入框已切换，本次未发送豆包快捷键。")
                    return
            startup.activation = None
        if now < startup.next_service_check:
            return
        startup.next_service_check = now + _DOUBAO_SERVICE_RECHECK_SECONDS
        pid = doubao_voice_keyboard.service_pid()
        if pid is not None:
            self._doubao_startup = None
            with self.services.shortcut.lock:
                self._dispatch_doubao_keyboard(pid, startup.trigger, startup.input_epoch, startup=startup)

    def _dispatch_doubao_keyboard(self, pid, trigger, input_epoch, *, startup=None):
        services = self.services
        self.capture_watch = CaptureWatch(lambda: doubao_voice_keyboard.activity.read_doubao_capture_for_pid(pid),
                                          fast_start=True)
        self.capture_watch.begin()
        if self.capture_watch.baseline != set():
            self._fail_voice("豆包正在录音，或无法读取话筒状态。")
            return
        if not services.audio.open():
            self._fail_voice("音频输出打开失败", status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED)
            return
        services.audio.stats.reset()
        services.begin_diagnostic(provider_shortcut_mode=trigger, effective_hotkey_tokens=(),
                                  effective_backend="doubao_virtual_keyboard")
        self.diagnostic_started = True
        if (self.stopping.is_set() or self.input_lost.is_set() or self._attempt_cancelled(self.attempt)
                or (input_epoch is not None and input_epoch != self.input_epoch)):
            return
        if startup is not None:
            # The receiver also checks the input field it captured at the physical press.
            if not doubao_voice_keyboard.focus.target_is_current(startup.target):
                self._fail_voice("原输入框已切换，本次未发送豆包快捷键。")
                return
            if time.monotonic() - self.start_at >= _HOST_START_TIMEOUT_SECONDS:
                self._fail_voice("豆包语音服务准备超时。")
                return
            self._observe('doubao_profile_prepare', outcome='host_ready')
        if not self.client.voice_host(self.attempt, "voice_keyboard_start"):
            self._fail_voice("豆包快捷键请求未送达遥控器接收程序。")
            return
        self._doubao_keyboard = True
        self.engaged = True

    def _start_doubao_handsfree(self, input_epoch):
        services = self.services
        shortcut = config.voice_hotkey_for_provider(
            services.settings(),
            voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
            trigger="toggle",
        )
        if not shortcut:
            self._fail_voice("请先刷新或手动录入豆包免按模式快捷键。")
            return
        try:
            spec = hotkey.HotkeySpec.parse(shortcut)
            tokens = (*spec.modifiers, spec.key)
            if any(item.state == 1 for item in read_doubao_capture()):
                self._fail_voice("豆包已有未结束的语音采集；本次未发送启动快捷键。")
                return
        except Exception:
            self._fail_voice("豆包采集状态无法确认；本次未发送启动快捷键。")
            return
        backend = services.configured_backend()
        if not win32_input.can_begin_tracked_hold(tokens):
            self._fail_voice("keyboard safety tracking is unavailable; shortcut was not sent")
            return
        if not services.ensure_key_tracking(tokens, backend):
            self._fail_voice("豆包按键跟踪不可用；未发送免按模式快捷键。")
            return
        if not services.audio.open():
            self._fail_voice("audio output could not open", status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED)
            return
        services.audio.stats.reset()
        services.begin_diagnostic(
            provider_shortcut_mode="toggle",
            effective_hotkey_tokens=tuple(tokens),
            effective_backend=backend,
        )
        self.diagnostic_started = True
        self.capture_watch = CaptureWatch(read_doubao_capture, fast_start=True)
        self.capture_watch.begin()
        cancelled = lambda: (
            self.stopping.is_set()
            or self.input_lost.is_set()
            or self._attempt_cancelled(self.attempt)
            or input_epoch is not None and input_epoch != self.input_epoch
        )
        if cancelled():
            return
        down = services.shortcut.controller.on_mic_button_pressed()
        delivered = services.shortcut.apply(
            down,
            backend_override=backend,
            tokens_override=tokens,
            cancelled=cancelled,
        )
        self._doubao_physicalizer_generation = services.shortcut.doubao_physicalizer.generation
        if not delivered:
            services.shortcut.controller.cancel_pending()
            self._fail_voice("豆包免按模式启动快捷键未成功发送。")
            return
        up = services.shortcut.controller.on_mic_button_released()
        if up is None or not services.shortcut.apply(
            up,
            backend_override=backend,
            tokens_override=tokens,
        ):
            if up is not None:
                services.shortcut.controller.restore_pending(up)
            self._fail_voice("豆包免按模式启动快捷键未完整释放。")
            return
        self._hold_backend = backend
        self._hold_tokens = tokens
        self._doubao_handsfree = True
        self.engaged = True
        if cancelled():
            return
        services.set_active(True)
        services.set_result(status.VOICE_RUNTIME_ACTIVE)
        services.logger.info(
            "Chromecast Doubao hands-free attempt=%s action=start sent_once=True "
            "keys_released=True capture_state=%s",
            self.attempt,
            self.capture_watch.status,
        )

    def _prepare_sogou_shortcut(self):
        if not self.services.wait_sogou():
            raise OSError("搜狗语音程序尚未运行")
        return False  # Global shortcut: no input-profile switching.

    def _start_sogou(self, input_epoch):
        services = self.services
        trigger = config.voice_hotkey_trigger_for_settings(services.settings())
        shortcut = config.voice_hotkey_for_provider(services.settings(), "sogou", trigger=trigger)
        if not shortcut:
            self._fail_voice("请先刷新或手动录入搜狗当前模式的快捷键。")
            return
        if not services.audio.open():
            self._fail_voice("audio output could not open", status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED)
            return
        self.capture_watch = CaptureWatch(read_sogou_capture, fast_start=trigger == "hold")
        self.capture_watch.begin()
        services.audio.stats.reset()
        if trigger == "toggle":
            try:
                diagnostic_spec = hotkey.HotkeySpec.parse(shortcut)
                diagnostic_tokens = tuple(
                    (*diagnostic_spec.modifiers, diagnostic_spec.key)
                )
            except hotkey.HotkeyParseError:
                diagnostic_tokens = (shortcut,)
        else:
            diagnostic_tokens = tuple(
                (*services.shortcut.hotkey.modifiers, services.shortcut.hotkey.key)
            )
        services.begin_diagnostic(
            provider_shortcut_mode=trigger,
            effective_hotkey_tokens=diagnostic_tokens,
            effective_backend=(
                "toggle_shortcut"
                if trigger == "toggle"
                else services.configured_backend()
            ),
        )
        self.diagnostic_started = True
        cancelled = lambda: (self.stopping.is_set() or self.input_lost.is_set() or
                             input_epoch is not None and input_epoch != self.input_epoch)
        try:
            if trigger == "toggle":
                self._toggle = ToggleShortcut(
                    shortcut, prepare=self._prepare_sogou_shortcut,
                    ensure_key_tracking=lambda tokens: services.ensure_key_tracking(
                        tokens, _VOICE_HOTKEY_BACKEND_MARKED),
                )
                self._toggle.send(cancelled)
            else:
                self._prepare_sogou_shortcut()
                if cancelled():
                    raise OSError("Sogou start cancelled before shortcut")
                if not services.shortcut.apply(services.shortcut.controller.on_mic_button_pressed()):
                    raise OSError("Sogou hold shortcut was not delivered")
        except Exception:
            services.logger.exception("Chromecast Sogou shortcut failed; no automatic resend")
            self._fail_voice("搜狗快捷键未成功发送；未自动重发。")
            return
        self.engaged = True
        if cancelled():
            self._fail_voice("Sogou cancelled after send; no compensating toggle")
            return
        services.set_active(True)
        services.set_result(status.VOICE_RUNTIME_ACTIVE)
        services.logger.info("Chromecast Sogou attempt=%s trigger=%s shortcut=%s sent_once=True capture_state=%s",
                           self.attempt, trigger, shortcut, self.capture_watch.status)
        if trigger == "toggle":
            self.confirmed = self.ready_sent = True  # Local audio permission, not recognition proof.
            self.reply("ready")

    def _start_toggle(self, input_epoch):
        services = self.services
        from . import voice_compatibility
        self._wetype_finish_binding = chromecast_wetype_finish.TargetBinding(
            voice_compatibility.snapshot_for(services.config_root))
        shortcut = config.voice_hotkey_for_provider(services.settings(), "wetype", trigger="toggle")
        if not shortcut:
            self._fail_voice("请先刷新或手动录入微信“启动语音输入”的开关快捷键。")
            return
        if not services.audio.open():
            self._fail_voice("audio output could not open", status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED)
            return
        # ToggleShortcut uses marked keybd_event even when the provider's
        # hold-mode backend is wetype_hotkey. Prepare its actual transport.
        self._toggle = ToggleShortcut(
            shortcut,
            ensure_key_tracking=lambda tokens: services.ensure_key_tracking(
                tokens, _VOICE_HOTKEY_BACKEND_MARKED),
        )
        try:
            self._toggle_playback_guard = playback_sessions.prepare_playback_mute_guard(
                services.settings().get("output_endpoint_name", ""))
        except Exception:
            services.logger.exception("Chromecast toggle playback mute baseline unavailable")
        services.audio.stats.reset()
        try:
            diagnostic_spec = hotkey.HotkeySpec.parse(shortcut)
            diagnostic_tokens = tuple(
                (*diagnostic_spec.modifiers, diagnostic_spec.key)
            )
        except hotkey.HotkeyParseError:
            diagnostic_tokens = (shortcut,)
        services.begin_diagnostic(
            provider_shortcut_mode="toggle",
            effective_hotkey_tokens=diagnostic_tokens,
            effective_backend="toggle_shortcut",
        )
        self.diagnostic_started = True
        cancelled = lambda: (self.stopping.is_set() or self.input_lost.is_set() or
                             self._attempt_cancelled(self.attempt) or
                             input_epoch is not None and input_epoch != self.input_epoch)
        baseline_failure = None

        def begin_capture_watch():
            nonlocal baseline_failure
            # Preparation can switch the active input profile.  Take the
            # baseline afterwards so only this shortcut's new capture counts.
            self.capture_watch = CaptureWatch(fast_start=True)
            self.capture_watch.begin()
            if self.capture_watch.baseline is None:
                baseline_failure = "微信录音状态无法确认；本次未发送启动快捷键。"
                raise OSError("WeType capture baseline unavailable")
            if self.capture_watch.baseline:
                baseline_failure = "微信已有未结束的语音采集；本次未发送启动快捷键。"
                raise OSError("WeType capture already active")
        try:
            switched = self._toggle.send(cancelled, before_send=begin_capture_watch)
        except Exception:
            services.logger.exception("Chromecast toggle shortcut failed; no automatic resend")
            self._fail_voice(baseline_failure or "微信开关快捷键发送失败；未自动重发。")
            return
        self.engaged = True
        if cancelled():
            self._fail_voice("toggle cancelled after send; no compensating toggle")
            return
        self._toggle_guard_deadline = time.monotonic() + 2.5
        self._toggle_guard_next = 0.0
        services.logger.info("Chromecast toggle attempt=%s action=physical_press shortcut=%s switched=%s "
                           "sent_once=True keys_released=True host_state=waiting_capture",
                           self.attempt, shortcut, switched)

    def _toggle_second_press(self):
        if (self._toggle is None or self._toggle_stop_sent or self.closed or not self.engaged
                or self.state not in ("starting", "recording")):
            return
        if self.provider == "wetype" and not self.confirmed:
            return
        self._toggle_stop_sent = True  # Never resend after a failure or duplicate notification.
        try:
            switched = self._toggle.send(lambda: self.stopping.is_set() or self.input_lost.is_set())
            self.services.logger.info("Chromecast toggle attempt=%s action=physical_press "
                                   "sent_once=True keys_released=True switched=%s host_state=unobserved",
                                   self.attempt, switched)
        except Exception:
            self.services.logger.exception("Chromecast toggle second press failed; no automatic resend")

    def _fail_voice(self, reason, result=status.VOICE_RUNTIME_HOST_START_FAILED, *, command="failed"):
        self.failure_result = result
        self.services.logger.warning("Chromecast voice failed: %s", reason)
        if self.provider in _APP_HOLD_PROVIDERS:
            self.services.set_result(result, provider=self.provider)
        else:
            self.services.set_result(result)
        self.reply(command)

    def _observe_tracking_loss(self):
        # Shared key ownership remains mandatory. This is a tracker failure,
        # not a keyboard/mouse gesture or foreground-window change.
        if not self.closed and self.input_lost.is_set() and not self._tracking_loss_seen:
            self._tracking_loss_seen = True
            self._tracking_loss_at = time.monotonic()
            self.services.logger.info(
                "Chromecast recording attempt=%s 原因=输入跟踪失效停止(keyboard_tracking_lost); "
                "phase=tracking_loss_observed elapsed_ms=%.1f", self.attempt, 0.0)
            self.reply("stop")

    def _release_host_shortcut(self, *, complete_app_recording=False):
        if self._doubao_keyboard:
            # The receiver releases its device after the audio tail has drained.
            return True
        if self._toggle is not None:
            return self._toggle.cleanup()  # UP-only, never an automatic toggle.
        services = self.services
        action = services.shortcut.controller.reset()
        if self._hold_backend == app_voice_controls.BACKEND:
            done = services.shortcut.finish_app_recording(
                complete=complete_app_recording and action is not None,
                cancelled=lambda: self.stopping.is_set() or self.input_lost.is_set())
            if not done and action is not None:
                services.shortcut.controller.restore_pending(action)
            return done
        if action is not None and self._hold_backend is not None:
            delivered = services.shortcut.apply(
                action,
                backend_override=self._hold_backend,
                tokens_override=self._hold_tokens,
            )
        elif action is not None:
            delivered = services.shortcut.apply(action)
        else:
            delivered = True
        # An uncertain IPC acknowledgement is not an outstanding keyboard
        # release. Keep observing this target without restoring a second UP.
        if (action is not None and not delivered
                and not (self._hold_backend == _VOICE_HOTKEY_BACKEND_CHATTERFLY
                         and services.shortcut.control_flag("stop_sent", self._hold_backend))):
            services.shortcut.controller.restore_pending(action)
        pending_released = services.shortcut.release_pending()
        if self.provider == "sogou":
            return pending_released and not services.shortcut.controller.active
        backend = self._hold_backend or "wetype_hotkey"
        return (pending_released and not services.shortcut.controller.active
                and not services.shortcut.control_flag("completion_pending", backend)
                and not services.shortcut.control_flag("cleanup_pending", backend))

    def _chatterfly_close_outstanding(self):
        shortcut = self.services.shortcut
        return (self._hold_backend == _VOICE_HOTKEY_BACKEND_CHATTERFLY
                and not shortcut.controller.active
                and shortcut.control_flag("cleanup_pending", self._hold_backend))

    def _stop_host(self, reason="", received_at=None):
        if self.provider == local_transcription.PROVIDER:
            return self._stop_local(reason)
        if self._waiting_chatterfly:
            shortcut = self.services.shortcut
            control = shortcut.chatterfly_control
            if control.cleanup_pending and shortcut.retry_timer is None:
                # Timer creation can fail, or shutdown can have cancelled it.
                with shortcut.lock:
                    if shortcut.retry_timer is None:
                        shortcut.release_pending()
            if control.cleanup_pending:
                if (control.cleanup_failed and control.stop_sent
                        and self.failure_result != status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING):
                    self.failure_result = status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING
                    self.services.set_result(self.failure_result)
                    self.reply("release_failed")
                # The shortcut's retry timer observes late closure. Don't
                # flush audio or rewrite status on every 20 ms host tick.
                return False
            self._waiting_chatterfly = False
            if self.failure_result == status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING:
                self.failure_result = None
        self._cancel_doubao_startup()
        # Preserve only this attempt's bound capture before normal cleanup clears
        # its watcher. No other stop reason or cleanup retry may submit the host.
        finish_deadline = ((time.monotonic() if received_at is None else received_at)
                           + chromecast_wetype_finish.STOP_WINDOW_SECONDS)
        self._observe('stop_begin', reason=reason or 'cleanup')
        finish_wetype = (
            reason in ("device_ended", "time_limit") and self.provider == "wetype"
            and self._toggle is not None and not self._toggle_stop_sent
            and not self._wetype_finish_attempted and not self.closed
            and self.engaged and self.confirmed and self.state == "recording"
            and self.capture_watch is not None and self.capture_watch.status == "tracking"
        )
        if finish_wetype:
            self._wetype_finish_attempted = True
        if self.provider == "wetype" and self._toggle is not None and not self.closed:
            self.services.logger.info(
                "Chromecast WeType finish decision attempt=%s reason=%s eligible=%s "
                "bound=%s confirmed=%s capture_state=%s",
                self.attempt, reason or "cleanup", finish_wetype,
                self._wetype_finish_binding.target is not None, self.confirmed,
                self.capture_watch.status if self.capture_watch is not None else "unbound")
        wetype_target = self._wetype_finish_binding.take_target()
        finish_sogou = (reason == "time_limit" and self.provider == "sogou"
                        and self._toggle is not None and not self._toggle_stop_sent
                        and not self._sogou_finish_attempted and not self.closed
                        and self.engaged and self.state == "recording")
        finish_doubao = (
            reason in ("second_press", "time_limit", "audio_stalled")
            and self.provider == voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
            and self._doubao_handsfree
            and not self._doubao_finish_attempted
            and not self.closed
            and self.engaged
            and self.state == "recording"
        )
        capture_identity = self.capture_watch.identity if self.capture_watch is not None else None
        if finish_sogou:
            self._sogou_finish_attempted = True
        if finish_doubao:
            self._doubao_finish_attempted = True
        # Cleanup retries must not keep querying or repeat capture-ended stop requests.
        self.capture_watch = None
        services = self.services
        if self.closed:
            self.reply("released")
            return True
        output_healthy = self._doubao_physicalizer_healthy()
        was_confirmed = self.confirmed
        self.state, self.confirmed = "stopping", False
        self._toggle_playback_guard = None
        self.pending_pcm.clear()
        self.pending_samples = 0
        released = False
        self._observe_tracking_loss()
        with services.shortcut.lock:
            services.disable_forwarding()
            # Tracker loss can arrive while acquiring the lock or before the
            # receiver's stop event. Preserve key-first cleanup on that failure.
            self._observe_tracking_loss()
            tail, self._output_pcm = self._output_pcm, []
            abort_recording = (self._hold_backend == app_voice_controls.BACKEND and
                               (reason != "released" or received_at is None or not was_confirmed
                                or self._app_recording_should_cancel() or self.failure_result is not None
                                or self.stopping.is_set() or self.input_lost.is_set()))
            if (tail and not self._tracking_loss_seen and not self.stopping.is_set()
                    and not self.input_lost.is_set() and output_healthy
                    and self.failure_result is None and not abort_recording):
                # A normal remote release drains the last partial block before
                # releasing its shortcut. Tracker loss discards that tail.
                self._submit_output(tail)
            if abort_recording and not self._tracking_loss_seen:
                released = self._release_host_shortcut()
                audio_released = self._finish_playback("Chromecast native voice cancelled")
            elif self._tracking_loss_seen:
                if not self._release_host_shortcut():
                    services.set_active(False)
                    self._waiting_chatterfly = self._chatterfly_close_outstanding()
                    if (self.provider == voice_program_manager.VOICE_PROGRAM_CHATTERFLY
                            and services.shortcut.chatterfly_control.completion_pending):
                        services.set_result(status.VOICE_RUNTIME_FINISHING)
                    else:
                        services.set_result(status.VOICE_RUNTIME_HOST_STOP_FAILED)
                        self.reply("release_failed")
                    return False  # Keep ownership; retry keys before any slow audio flush.
                if not self._tracking_keys_released:
                    self._tracking_keys_released = True
                    services.logger.info(
                        "Chromecast recording attempt=%s phase=shortcut_released elapsed_ms=%.1f",
                        self.attempt, (time.monotonic() - self._tracking_loss_at) * 1000)
                audio_released = self._finish_playback("Chromecast keyboard tracking lost")
                released = True
            else:
                allow_startup_drain = (received_at is not None and was_confirmed and output_healthy
                                       and self.failure_result is None and not self.stopping.is_set()
                                       and not self.input_lost.is_set())
                audio_released = self._finish_playback("Chromecast voice end",
                                                       allow_startup_drain=allow_startup_drain)
                if (self.provider in _APP_HOLD_PROVIDERS and allow_startup_drain
                        and audio_released and services.audio.stats.frames):
                    workbuddy_voice.wait_for_capture_tail()
                if self._hold_backend == app_voice_controls.BACKEND:
                    released = self._release_host_shortcut(
                        complete_app_recording=(reason == "released" and allow_startup_drain
                                                and audio_released and bool(services.audio.stats.frames)))
                else:
                    released = self._release_host_shortcut()
            if audio_released and not released:
                self._waiting_chatterfly = self._chatterfly_close_outstanding()
            released = released and audio_released
            if released and self._doubao_keyboard:
                # This reply only confirms that the host drained the audio.
                # The receiver still has to finish the owned keyboard session.
                if self.failure_result is None:
                    result = status.VOICE_RUNTIME_NOT_TESTED
                    if was_confirmed:
                        result = (status.VOICE_RUNTIME_SUCCESS if services.audio.stats.frames
                                  else status.VOICE_RUNTIME_AUDIO_EMPTY)
                    self._doubao_keyboard_finish_result = result
                self.reply("released")
            services.set_active(False)
            if released and (self._toggle is not None or self.provider in {
                    "sogou", voice_program_manager.VOICE_PROGRAM_CHATTERFLY, *_APP_HOLD_PROVIDERS,
                }) and self.failure_result is None:
                # Do not leave the settings page stuck in ACTIVE, or claim that
                # a provider recognized audio merely because a shortcut was delivered.
                services.set_result(status.VOICE_RUNTIME_NOT_TESTED)
            if released and self.engaged:
                if self.failure_result is not None:
                    services.set_result(self.failure_result)
                elif self._doubao_keyboard_finish_result is not None:
                    services.set_result(status.VOICE_RUNTIME_FINISHING, provider=self.provider)
                elif self._toggle is None and self.provider in {
                    "wetype",
                    voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
                }:
                    services.shortcut.record_audio_result(services.audio.stats.frames)
            if released:
                self._doubao_physicalizer_generation = None
                if self._doubao_keyboard_finish_result is None:
                    self._settings_claimed = False
                    services.apply_pending_settings()
            elif not released:
                services.set_result(
                    status.VOICE_RUNTIME_FINISHING
                    if self.provider == voice_program_manager.VOICE_PROGRAM_CHATTERFLY
                    and services.shortcut.chatterfly_control.completion_pending
                    else status.VOICE_RUNTIME_HOST_STOP_FAILED
                )
            if released and self.diagnostic_started:
                services.finish_diagnostic(
                    "chromecast_session_closed", pcm_frames=services.audio.stats.frames)
                self.diagnostic_started = False
        self.closed = released
        if finish_wetype:
            result, observed, error = "cleanup_incomplete", "unobserved", 0
            if released and self.failure_result is None:
                result, observed, error = chromecast_wetype_finish.finish(
                    wetype_target, deadline=finish_deadline,
                    cancelled=lambda: (self.stopping.is_set() or self.input_lost.is_set()
                                       or self._tracking_loss_seen))
            services.logger.info(
                "Chromecast WeType finish attempt=%s reason=%s result=%s "
                "observation=%s native_error=%s shortcut_fallback=False retry=False",
                self.attempt, reason, result, observed, error)
        if finish_sogou:
            # Outside the audio lock. Native UIA is isolated in a time-bounded
            # child so an unresponsive host cannot hold up cleanup indefinitely.
            outcome = "audio_failed" if self._playback_cleanup_pending else "cleanup_incomplete"
            if released and self.failure_result is None:
                outcome = ("recording_cancelled" if self.stopping.is_set() or self.input_lost.is_set()
                           else sogou_submit_windows.finish_with_timeout(
                               capture_identity, cancel_event=self.stopping))
            services.logger.info("Chromecast Sogou finish attempt=%s reason=time_limit result=%s "
                               "shortcut_fallback=False retry=False completion=unobserved",
                               self.attempt, outcome)
        if finish_doubao:
            outcome = "audio_failed" if self._playback_cleanup_pending else "cleanup_incomplete"
            if released and self.failure_result is None:
                outcome = (
                    "recording_cancelled"
                    if self.stopping.is_set() or self.input_lost.is_set()
                    else chromecast_doubao_handsfree.finish_with_timeout(
                        capture_identity,
                        cancel_event=self.stopping,
                    )
                )
            services.logger.info(
                "Chromecast Doubao hands-free finish attempt=%s reason=%s "
                "result=%s private_rpc=True retry=False completion=unobserved",
                self.attempt,
                reason,
                outcome,
            )
        if self._toggle is not None:
            services.logger.info("Chromecast toggle attempt=%s audio_cleanup=%s automatic_toggle_sent=False "
                               "host_state=unobserved", self.attempt, released)
        if released:
            with self._input_lock:
                self._cancelled_attempts.discard(self.attempt)
            if self._tracking_loss_seen:
                services.logger.info(
                    "Chromecast recording attempt=%s phase=cleanup_finished elapsed_ms=%.1f",
                    self.attempt, (time.monotonic() - self._tracking_loss_at) * 1000)
        if released:
            if not self._doubao_keyboard:
                self.reply("released")
        elif (self.provider != voice_program_manager.VOICE_PROGRAM_CHATTERFLY
              or not services.shortcut.chatterfly_control.completion_pending):
            self.reply("release_failed")
        self._observe('stop_done', reason=reason or 'cleanup', released=released,
                      failure=not released)
        return released

    def _stop_local(self, reason):
        services = self.services
        with services.shortcut.lock:
            if not self.closed:
                if self.engaged:
                    services.set_active(False)
                    if (reason in ("released", "second_press", "device_ended", "time_limit")
                            and self.state == "recording" and self.confirmed
                            and not self.failure_result and not self.stopping.is_set()
                            and not self.input_lost.is_set()):
                        services.local_voice.finish()
                    else:
                        services.local_voice.cancel(no_audio=reason == "audio_stalled")
                self.engaged = self.confirmed = self._settings_claimed = False
                self.closed, self.state = True, "stopping"
                self.decoder = None
                services.apply_pending_settings()
        self.reply("released")
        return True

    def _handle(self, event):
        kind, attempt = event["event"], event["attempt"]
        if kind == "available":
            self.limited_hold = event["data"] == READY_LIMITED_HOLD
            self.services.logger.info("Chromecast voice control availability=%s", event["data"])
            if (event["data"] in ("ready", READY_LIMITED_HOLD) and self.closed and not self.stopping.is_set()
                    and not voice_route.uses_local(self.services.settings())
                    and self.services.settings().get("voice_program", {}).get("provider") == "doubao_ime"
                    and doubao_voice_keyboard.installed_service() is not None):
                # The first WASAPI open can outlast a complete physical hold.
                # This opens only the selected playback endpoint. No shortcut
                # or microphone request is made until the user's gesture.
                self.services.audio.open()
            return
        if kind == "host_start":
            self._start_host(attempt, event.get("_input_epoch"))
            return
        if attempt != self.attempt:
            key = (attempt, kind)
            if key not in self._diagnostic_ignored_events and len(self._diagnostic_ignored_events) < 16:
                self._diagnostic_ignored_events.add(key)
                log_diagnostic(self.services.logger, 'voice_event_ignored',
                               operation_id=getattr(self, '_diagnostic_operation_id', None),
                               attempt=attempt, current_attempt=self.attempt, reason='stale_attempt', kind=kind)
            return
        if kind == "voice_keyboard_error":
            self.failure_result = {
                "stop": status.VOICE_RUNTIME_HOST_STOP_FAILED,
                "stop_focus": status.VOICE_RUNTIME_DOUBAO_STOP_FOCUS,
            }.get(event["data"], status.VOICE_RUNTIME_HOST_START_FAILED)
            self.services.set_result(self.failure_result)
            self.services.logger.warning("内置虚拟键盘操作失败 phase=%s", event["data"])
            return
        if kind == "host_stop":
            with self._input_lock:
                self._cancelled_attempts.add(attempt)
            if event.get("data") == "second_press":
                self._toggle_second_press()
            self._stop_host(event.get("data", ""), event.get("_received_at"))
        elif kind == "state":
            self.services.logger.info("Chromecast recording attempt=%s state=%s", attempt, event["data"])
            self._observe('receiver_state', receiver_state=event['data'],
                          failure=event['data'] == 'blocked')
            if event["data"] == "blocked" and self.failure_result not in (
                    status.VOICE_RUNTIME_DOUBAO_STOP_FOCUS, status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING):
                self.failure_result = status.VOICE_RUNTIME_HOST_STOP_FAILED
                self.services.set_result(self.failure_result)
            if event["data"] == "idle" and self.closed:
                self.state = "idle"
                self.decoder = None
                if self._doubao_keyboard_finish_result is not None:
                    self._settle_doubao_keyboard(self._doubao_keyboard_finish_result)
                elif self.failure_result in (
                    status.VOICE_RUNTIME_DOUBAO_STOP_FOCUS, status.VOICE_RUNTIME_HOST_STOP_FAILED,
                    status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING,
                ):
                    if (self.failure_result == status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING
                            and chatterfly_control_windows.previous_close_pending()):
                        return
                    self.failure_result = None
                    self.services.set_result(status.VOICE_RUNTIME_NOT_TESTED)
            elif (not self._attempt_cancelled(attempt)
                  and event["data"] == "recording" and self.confirmed):
                self.state = "recording"
        elif kind == "control" and self.decoder and self.state in ("starting", "recording"):
            if self._attempt_cancelled(attempt):
                return
            self.decoder.handle_control(bytes.fromhex(event["data"]))
        elif kind == "audio" and self.decoder and self.decoder.mic_open and self.state in ("starting", "recording"):
            counters = self._diagnostic_counts
            counters['received_frames'] += 1
            counters['received_bytes'] += len(event['data']) // 2
            self._diagnostic_last_audio = time.monotonic()
            if self._attempt_cancelled(attempt):
                counters['ignored_frames'] += 1
                return
            samples = self.decoder.handle_audio(bytes.fromhex(event["data"]))
            counters['decoded_samples'] += len(samples) if samples is not None else 0
            if not samples:
                return
            if counters['received_frames'] == 1:
                self._observe('first_decoded_audio')
            if self.confirmed:
                self._output(samples)
            elif self.pending_samples + len(samples) <= _MAX_STARTUP_SAMPLES:
                self.pending_pcm.append(samples)
                self.pending_samples += len(samples)
            else:
                counters['startup_discarded_samples'] += len(samples)
                self.reply("failed")
                self._stop_host()

    def _output(self, samples):
        if (self.stopping.is_set() or self.input_lost.is_set() or not self.confirmed
                or self._attempt_cancelled(self.attempt)
                or not self._doubao_physicalizer_healthy()):
            return
        if self.provider == local_transcription.PROVIDER:
            self.services.local_voice.append(samples)
            return
        if self._app_recording_should_cancel():
            return
        self._output_pcm.extend(samples)
        block_samples = self._output_block_samples
        while len(self._output_pcm) >= block_samples:
            block = self._output_pcm[:block_samples]
            del self._output_pcm[:block_samples]
            if not self._submit_output(block):
                self._stop_host()
                return

    def _submit_output(self, samples):
        writer = self.services.audio.writer
        if writer is not None and writer.submit(samples):
            return True
        self.failure_result = self.failure_result or status.VOICE_RUNTIME_HOST_STOP_FAILED
        self._playback_cleanup_pending = True
        self.reply("stop")
        return False

    def _finish_playback(self, reason, *, allow_startup_drain=False):
        if not self._playback_cleanup_pending:
            audio = self.services.audio
            budget = DEFAULT_FLUSH_TIMEOUT_SECONDS
            if (allow_startup_drain and self._output_block_samples == _LONG_BACKLOG_BLOCK_SAMPLES
                    and audio.writer is not None):
                counts = audio.writer.diagnostic_counts()
                remaining = (counts["queued_samples"] - counts["written_samples"]) / SOURCE_SAMPLE_RATE_HZ
                # The sink writes at playback speed. Allow the confirmed
                # startup backlog to drain on normal release, within a fixed cap.
                budget = max(budget, min(_HOST_START_TIMEOUT_SECONDS + 1, remaining + 1))
            if budget > DEFAULT_FLUSH_TIMEOUT_SECONDS:
                flush = audio.flush(reason, timeout=budget)
            else:
                flush = audio.flush(reason)
            if flush.error is None:
                return flush.completed
            # A failed recording remains failed, but a historical write error
            # is not evidence that its resources are still alive.
            self.failure_result = self.failure_result or status.VOICE_RUNTIME_HOST_STOP_FAILED
            self._playback_cleanup_pending = True
            self.services.logger.error("Chromecast audio failed during %s: %s", reason, flush.error)
        return self._retire_playback()

    def _retire_playback(self):
        services = self.services
        writer = services.audio.writer
        if writer is not None:
            if not services.audio.stop_writer():
                return False
        if services.audio.sink is not None:
            try:
                services.audio.close_sink()
            except Exception:
                services.logger.exception("Chromecast audio endpoint cleanup pending")
                return False
        return True

    def _poll_host(self):
        if self._attempt_cancelled(self.attempt) and not self.closed:
            # The queued host_stop still owns its reason (second_press,
            # time_limit, etc.).  Cancellation blocks ready/PCM immediately,
            # but the event itself performs the one semantic stop action.
            return
        if not self._doubao_physicalizer_healthy():
            with self._input_lock:
                self._cancelled_attempts.add(self.attempt)
            self._fail_voice(
                "Doubao input adapter was lost; recording cancelled",
                command="stop",
            )
            self._stop_host()
            return
        if self._app_recording_should_cancel():
            self.reply("stop")
            self._stop_host()
            return
        if self._toggle_playback_guard is not None:
            now = time.monotonic()
            if now >= self._toggle_guard_deadline or self.stopping.is_set() or self.input_lost.is_set():
                self._toggle_playback_guard = None
            elif now >= self._toggle_guard_next:
                self._toggle_guard_next = now + .1
                try:
                    outcome = self._toggle_playback_guard.restore_if_muted()
                except Exception:
                    outcome = "failed"
                if outcome != "waiting":
                    self._toggle_playback_guard = None
                    self.services.logger.info("Chromecast toggle playback mute guard=%s", outcome)
        if self.input_lost.is_set():
            if not self.closed:
                # "failed" only cancels a STARTING receiver; an already
                # RECORDING receiver needs the explicit stop command.
                self._fail_voice("keyboard safety tracking was lost; recording cancelled", command="stop")
                self._stop_host()
            self.input_lost.clear()
            return
        now = time.monotonic()
        self._poll_doubao_startup(now)
        if self.engaged and not self.closed and self.capture_watch is not None:
            ended = self.capture_watch.poll(now)
            current = self.capture_watch.status
            observation = getattr(self.capture_watch, 'observation', {})
            if not isinstance(observation, dict):
                observation = {}
            signature = (current, tuple(sorted(observation.items())))
            if signature != self._capture_observation_signature:
                self._capture_observation_signature = signature
                identity = self.capture_watch.identity
                log_diagnostic(self.services.logger, 'capture_observation',
                               operation_id=self._diagnostic_operation_id,
                               state=current, attempt=self.attempt, provider=self.provider,
                               bound_ref=hashlib.sha256(repr(identity).encode('utf-8')).hexdigest()[:16]
                               if identity is not None else 'none',
                               endpoint_ref=hashlib.sha256(repr(identity[0]).encode('utf-8')).hexdigest()[:16]
                               if isinstance(identity, tuple) and identity else 'unknown', **observation)
            if self.provider == "wetype" and self._toggle is not None:
                outcome = self._wetype_finish_binding.poll(
                    self.capture_watch.identity, current, now)
                if outcome is not None:
                    self.services.logger.info("Chromecast WeType finish binding attempt=%s result=%s",
                                            self.attempt, outcome)
            if current != self._capture_watch_status:
                identity = self.capture_watch.identity
                if self.provider == voice_program_manager.VOICE_PROGRAM_CHATTERFLY:
                    self.services.logger.info(
                        "Chromecast Chatterfly voice window attempt=%s state=%s "
                        "pid=%s visible=%s",
                        self.attempt, current,
                        identity[2] if identity is not None else 0,
                        current == "tracking",
                    )
                else:
                    # Only process identity and a correlation token; session
                    # strings can contain paths. Capture is not bubble visibility.
                    capture_token = (hashlib.sha256(repr(identity).encode("utf-8")).hexdigest()[:16]
                                     if identity is not None else "none")
                    self.services.logger.info(
                        "Chromecast host activity attempt=%s state=%s provider=%s "
                        "capture_pid=%s capture_token=%s baseline_count=%s bubble=unobserved",
                        self.attempt, current, self.provider,
                        identity[2] if identity is not None else 0, capture_token,
                        len(self.capture_watch.baseline) if self.capture_watch.baseline is not None else -1)
                self._capture_watch_status = current
            if ended:
                label = {
                    "sogou": "搜狗",
                    "wetype": "微信",
                    voice_program_manager.VOICE_PROGRAM_DOUBAO_IME: "豆包",
                    voice_program_manager.VOICE_PROGRAM_CHATTERFLY: "Chatterfly",
                }.get(self.provider, "语音程序")
                self.services.logger.info("Chromecast recording attempt=%s 原因=%s接收已结束(host_capture_ended)", self.attempt, label)
                self.reply("stop")
                self._stop_host()
                return
        if self.state != "starting" or self.ready_sent or not self.engaged:
            return
        services = self.services
        wetype_toggle = self.provider == "wetype" and self._toggle is not None
        decision_now = time.monotonic() if self.provider == "wetype" else now
        if wetype_toggle and self._attempt_cancelled(self.attempt):
            # The queued host_stop still owns its reason and cleanup action.
            return
        if wetype_toggle and self.stopping.is_set():
            self._stop_host()
            return
        if wetype_toggle and self.input_lost.is_set():
            self._fail_voice(
                "keyboard safety tracking was lost; recording cancelled",
                command="stop",
            )
            self._stop_host()
            self.input_lost.clear()
            return
        if (self.provider == voice_program_manager.VOICE_PROGRAM_CHATTERFLY
                and services.shortcut.control_flag("start_failed", _VOICE_HOTKEY_BACKEND_CHATTERFLY)):
            self._fail_voice("Chatterfly 语音服务未能启动或已有录音。")
            self._stop_host()
            return
        # A late hold-observer callback must not extend the receiver's ready
        # deadline either. Both WeType modes use this same protocol limit.
        if self.provider == "wetype" and decision_now - self.start_at >= _HOST_START_TIMEOUT_SECONDS:
            confirmed = False
        elif self.provider in {
            "sogou",
            *_APP_HOLD_PROVIDERS,
            voice_program_manager.VOICE_PROGRAM_DOUBAO_IME,
            voice_program_manager.VOICE_PROGRAM_CHATTERFLY,
        } or wetype_toggle:
            confirmed = True if self.capture_watch is not None and self.capture_watch.status == "tracking" else None
        else:
            with services.shortcut.runtime_lock:
                confirmed = services.shortcut.runtime_mic_confirmed
        if confirmed is True:
            if self._attempt_cancelled(self.attempt):
                self._stop_host()
                return
            if (self.provider in _APP_HOLD_PROVIDERS
                    and not services.shortcut.app_recording.confirm_capture(self.capture_watch.identity)):
                self._fail_voice("application recording microphone changed during startup")
                self._stop_host()
                return
            self.confirmed = self.ready_sent = True
            if wetype_toggle or self._doubao_keyboard or self.provider in {
                    voice_program_manager.VOICE_PROGRAM_CHATTERFLY, *_APP_HOLD_PROVIDERS}:
                services.set_active(True)
                services.set_result(status.VOICE_RUNTIME_ACTIVE)
                services.logger.info(
                    "Chromecast toggle attempt=%s host_state=confirmed_capture ready=True",
                    self.attempt,
                )
            self.reply("ready")
            if self.pending_samples > DEFAULT_FLUSH_TIMEOUT_SECONDS * SOURCE_SAMPLE_RATE_HZ:
                # 9 seconds occupy at most 45 of the writer's 64 slots. Keep
                # that headroom during live audio while the backlog drains.
                self._output_block_samples = _LONG_BACKLOG_BLOCK_SAMPLES
            while self.pending_pcm and self.confirmed:
                self._output(self.pending_pcm.popleft())
            self.pending_samples = 0
        elif confirmed is False or decision_now - self.start_at >= (
                workbuddy_voice.START_TIMEOUT_SECONDS if self.provider == workbuddy_voice.PROVIDER
                else _HOST_START_TIMEOUT_SECONDS):
            self.ready_sent = True
            label = {
                "sogou": "Sogou",
                "wetype": "WeType",
                **{provider: preset.label for provider, preset in app_voice_controls.PRESETS.items()},
                voice_program_manager.VOICE_PROGRAM_DOUBAO_IME: "Doubao",
                voice_program_manager.VOICE_PROGRAM_CHATTERFLY: "Chatterfly",
            }.get(self.provider, "Voice host")
            self._fail_voice(f"{label} microphone startup was not confirmed")
            self._stop_host()

    def _app_recording_should_cancel(self):
        if self.provider not in app_voice_controls.PRESETS or not self.engaged or self.closed:
            return False
        recording = self.services.shortcut.app_recording
        return recording is None or not recording.can_continue()

    def _doubao_physicalizer_healthy(self):
        generation = self._doubao_physicalizer_generation
        if (
            self.provider != voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
            or not self.engaged
            or self.closed
            or self.state == "stopping"
            or generation is None
        ):
            return True
        return self.services.shortcut.doubao_physicalizer.is_active_generation(generation)

    def _run(self):
        try:
            while not self.stopping.is_set():
                try:
                    event = self.events.get(timeout=.02)
                except queue.Empty:
                    event = None
                if event is not None:
                    try:
                        self._handle(event)
                    except ATVVProtocolError as error:
                        # A rejected frame cancels this recording. Keep the
                        # owner alive to finish asynchronous host cleanup and
                        # consume the receiver's idle acknowledgement. Never
                        # continue decoding or replay the failed recording.
                        reason = str(error)
                        if reason not in FRAMED_8K_ERRORS:
                            raise  # Preserve the legacy protocol failure path.
                        self.services.logger.error(
                            "Chromecast voice processing rejected: attempt=%s reason=%s",
                            self.attempt, reason)
                        with self._input_lock:
                            self._cancelled_attempts.add(self.attempt)
                        self._fail_voice(reason, status.VOICE_RUNTIME_HOST_STOP_FAILED, command="stop")
                        self._stop_host()
                self._poll_host()
                if self.state == "stopping" and not self.closed:
                    self._stop_host()
        except Exception as error:
            # Persistent logging strips traceback/exception text for privacy;
            # keep a fixed location and the exception type explicitly.
            self.services.logger.error("Chromecast voice processing failed: attempt=%s error_type=%s",
                                       self.attempt, type(error).__name__, exc_info=True)
            self.reply("stop")
        finally:
            self.reply("stop")
            self._close_resources()

    def _settle_doubao_keyboard(self, result):
        services = self.services
        with services.shortcut.lock:
            self._doubao_keyboard_finish_result = None
            self.failure_result = None
            self._settings_claimed = False
            services.set_result(result, provider=self.provider)
            services.apply_pending_settings()

    def _close_resources(self):
        with self._cleanup_lock:
            if self.services.local_voice is not None:
                self.services.local_voice.cancel()
            session_closed = self._stop_host()
            # Clear confirmed-dead resources even when a shortcut still needs
            # release; never tie their ownership to an earlier session error.
            audio_closed = self._retire_playback()
            if (self.stopping.is_set() and self._waiting_chatterfly and audio_closed and not session_closed):
                with self.services.shortcut.lock:
                    if self.services.shortcut.defer_chatterfly_close_on_shutdown():
                        # Only local resources have retired. Do not report
                        # "released" to the receiver or claim the host closed.
                        self._waiting_chatterfly = False
                        self._settings_claimed = False
                        if self.diagnostic_started:
                            self.services.finish_diagnostic(
                                status.VOICE_RUNTIME_CHATTERFLY_CLOSE_PENDING, pcm_frames=self.services.audio.stats.frames)
                            self.diagnostic_started = False
                        self.closed = True
                        return
            self.closed = session_closed and audio_closed
            if self._doubao_keyboard_finish_result is not None:
                self._settle_doubao_keyboard(
                    self.failure_result or status.VOICE_RUNTIME_HOST_STOP_FAILED
                )
