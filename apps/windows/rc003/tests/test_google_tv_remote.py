"""New-model admission, selector reports, bounded receive and codec regression."""
import asyncio
from collections import deque
from dataclasses import replace
import logging
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock

from ovb_rc003 import google_tv_remote as model
from ovb_rc003 import google_tv_input_windows as raw
from ovb_rc003 import chromecast_device_windows as device
from ovb_rc003 import chromecast_hid_worker as worker
from ovb_rc003 import chromecast_voice_receiver as receiver
from ovb_rc003 import remote_layout, remote_selection
from ovb_rc003.atvv_session import ATVVSession, ATVVProtocolError
from ovb_rc003.chromecast_voice_audio import ChromecastAudioSession
from ovb_rc003.chromecast_voice import (Recording, supported_capabilities,
    GET_CAPABILITIES)
from ovb_rc003.chromecast_channel import Channel, SessionIdentity
from ovb_rc003.chromecast_voice_host import VoiceHost
from ovb_rc003.chromecast_observation import valid_record

ENTITY = "a" * 64
BASE = r"\\?\HID#{00001812-0000-1000-8000-00805f9b34fb}_Dev_VID&0218d1_PID&9451_REV&0105_112233445566"
CONSUMER = BASE + r"&Col02#b&1&0&1#{interface}"
KEYBOARD = BASE + r"&Col01#b&1&0&0#{interface}"
CAPS = bytes.fromhex("0b0100010300860000")
START = bytes.fromhex("04030101")
STOP = bytes.fromhex("0002")


def frame(sequence, predictor=200, index=10):
    return (sequence.to_bytes(2, "big") + b"\0" + predictor.to_bytes(2, "big", signed=True)
            + bytes((index,)) + b"\x12" * 128)


def opened_decoder():
    target = ChromecastAudioSession(gain_db=0)
    target.handle_control(CAPS)
    target.handle_control(START)
    return target


class ModelTests(unittest.TestCase):
    def test_new_model_runtime_modules_are_in_the_existing_frozen_manifest(self):
        from tests.test_build_artifacts import _spec_hidden_imports
        spec = Path(__file__).resolve().parents[1] / 'build' / 'RemoteMicRC003.spec'
        required = {model.__name__, raw.__name__, ChromecastAudioSession.__module__}
        self.assertLessEqual(required, set(_spec_hidden_imports(spec.read_text(encoding='utf-8'))))

    def test_selector_array_all_declared_controls_and_release(self):
        names = ("up", "down", "left", "right", "ok", "back", "home", "mic",
                 "volume_mute", "youtube", "netflix", "power", "input_source")
        for selector, name in enumerate(names, 1):
            expected = 0 if name == "mic" else remote_layout.CHROMECAST_REPORT_CODES[name]
            for report in (bytes((2, selector, 0)), bytes((2, 0, selector)), bytes((2, selector, selector))):
                self.assertEqual(model.ordinary_report(report), bytes((expected, 0, 0, 0, 0, 0, 0, 0)))
        self.assertEqual(model.ordinary_report(b"\2\0\0"), bytes(8))
        self.assertEqual(model.ordinary_report(b"\2\1\10")[0], remote_layout.CHROMECAST_REPORT_CODES['up'])

    def test_unknown_shape_revision_and_multi_button_fail_closed(self):
        for value in (b"\1\1\0", b"\2\1", b"\2\16\0", b"\2\1\2", bytearray(b"\2\1\0")):
            with self.assertRaises(ValueError):
                model.ordinary_report(value)
        self.assertTrue(model.matches_path(CONSUMER))
        self.assertFalse(model.matches_path(CONSUMER.replace('0105', '0106')))
        self.assertFalse(model.matches_path(CONSUMER.replace('0218d1', '0118d1')))
        self.assertFalse(model.matches_path(CONSUMER.replace('9451', '9450')))

    def test_only_unique_selected_container_is_bound(self):
        paths = model.selected_paths(ENTITY, enumerate_paths=lambda **_: [CONSUMER, KEYBOARD], resolve=lambda _: ENTITY)
        self.assertEqual(paths, dict(consumer=CONSUMER, keyboard=KEYBOARD))
        for candidates, resolve in (([CONSUMER], lambda _: 'b'*64),
                                    ([CONSUMER, CONSUMER], lambda _: ENTITY),
                                    ([BASE+'#unknown'], lambda _: ENTITY)):
            with self.assertRaises(ValueError):
                model.selected_paths(ENTITY, enumerate_paths=lambda **_: candidates, resolve=resolve)

    def test_input_queue_loss_and_abort_cannot_report_ready(self):
        tap = raw.GoogleTvInput(ENTITY)
        for _ in range(257):
            tap.put(('report', '00', 0.0))
        self.assertEqual(tap.poll()[0][0], 'error')
        tap = raw.GoogleTvInput(ENTITY)
        tap.abort_start()
        with self.assertRaises(RuntimeError):
            tap.start()
        self.assertTrue(tap.close())

    def test_listener_accepts_only_bound_paths_and_decodes_reports(self):
        tap = raw.GoogleTvInput(ENTITY)
        listener = raw._Listener(tap, dict(consumer=CONSUMER, keyboard=KEYBOARD))
        self.assertTrue(listener._is_selected_device_path(next(iter(listener.paths))))
        self.assertFalse(listener._is_selected_device_path('unrelated keyboard'))
        listener._handle_hid_body(struct.pack('<II', 3, 1)+b'\2\1\0')
        self.assertEqual(tap.poll()[0][1], '0300000000000000')
        listener._handle_hid_body(struct.pack('<II', 3, 1)+b'\2\16\0')
        self.assertEqual(tap.poll()[0][0], 'error')

    def test_bound_google_tv_samples_keep_both_edges_and_survive_fault(self):
        from ovb_rc003.chromecast_observation import valid_record

        tap = raw.GoogleTvInput(ENTITY, collect_key_samples=True)
        listener = raw._Listener(tap, dict(consumer=CONSUMER, keyboard=KEYBOARD))
        report = struct.pack("<II", 3, 2) + b"\2\1\0\2\0\0"
        listener._handle_hid_body(report)
        samples = [row for row in tap.poll_startup() if row["reason"] == "raw_key_sample"]
        self.assertEqual([row["details"]["raw_key_report"] for row in samples], [0x020100, 0x020000])
        self.assertTrue(all(valid_record(row) for row in samples))
        tap.lost("raw_device_removed")
        evidence = tap.poll_startup()
        self.assertEqual([row["details"]["raw_key_report"] for row in evidence[:-1]], [0x020100, 0x020000])
        self.assertEqual(evidence[-1]["reason"], "raw_device_removed")

    def test_other_collection_neutral_cannot_release_or_rearm_held_volume(self):
        tap=raw.GoogleTvInput(ENTITY)
        event=SimpleNamespace(source='keyboard',decode_error=None,vkey=0xaf,make_code=0x30,flags=2,is_pressed=True)
        tap.keyboard(event)
        tap.hid(b'\2\10\0')  # Voice/search has no ordinary mapping.
        tap.hid(b'\2\0\0')
        self.assertEqual([row[1] for row in tap.poll()],['0c00000000000000']*3)
        event.is_pressed=False
        tap.keyboard(event)
        self.assertEqual(tap.poll()[0][1],'0000000000000000')
        tap.hid(b'\2\1\0')
        event.is_pressed=True
        tap.keyboard(event)
        self.assertEqual(tap.poll()[0][0],'error')

    def test_volume_uses_existing_vkey_and_unmapped_scancode_decoder(self):
        for vkey, make, button in ((0xaf, 0x30, 'volume_up'), (0xae, 0x2e, 'volume_down'),
                                   (0xff, 0x30, 'volume_up'), (0xff, 0x2e, 'volume_down')):
            tap = raw.GoogleTvInput(ENTITY)
            event = SimpleNamespace(source='keyboard', decode_error=None, vkey=vkey,
                                    make_code=make, flags=2, is_pressed=True)
            tap.keyboard(event)
            event.is_pressed = False
            tap.keyboard(event)
            self.assertEqual([r[1] for r in tap.poll()],
                [bytes((remote_layout.CHROMECAST_REPORT_CODES[button],)+ (0,)*7).hex(), '00'*8])
            row = tap.poll_startup()[-1]
            self.assertTrue(valid_record(row))
            self.assertEqual(row['details']['keyboard_reports'], 2)
            self.assertEqual(row['details']['keyboard_vkey'], vkey)
        tap = raw.GoogleTvInput(ENTITY)
        tap.keyboard(SimpleNamespace(source='keyboard', decode_error=None, vkey=0xff,
                                     make_code=0x31, flags=2, is_pressed=True))
        self.assertEqual(tap.poll(), [])
        self.assertEqual(tap.poll_startup()[-1]['details']['keyboard_edges'], 0)

    def test_start_failure_releases_registered_listener_without_ready(self):
        tap=raw.GoogleTvInput(ENTITY)
        listener=SimpleNamespace(start=mock.Mock(),stop=mock.Mock(),is_running=True)
        with mock.patch.object(model,'selected_paths',return_value={'consumer':CONSUMER}), \
             mock.patch.object(raw,'_Listener',return_value=listener),mock.patch.object(tap,'source_alive',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'source_changed'):
                tap.start()
        listener.stop.assert_called_once()
        self.assertEqual(tap.poll(),[])

    def test_first_raw_failure_retains_structural_evidence_without_payload(self):
        tap = raw.GoogleTvInput(ENTITY)
        listener = raw._Listener(tap, dict(consumer=CONSUMER))
        listener._handle_hid_body(struct.pack('<II', 3, 1) + b'\2\16\0')
        tap.lost('raw_device_removed')
        rows = tap.poll_startup()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(valid_record(row))
        self.assertEqual(row['reason'], 'raw_hid_report_rejected')
        self.assertEqual(row['details']['report_length'], 3)
        self.assertEqual(row['details']['report_id'], 2)
        self.assertNotIn('payload', row['details'])
        self.assertEqual(tap.poll()[0][0], 'error')

    def test_source_query_failure_and_path_change_are_distinct(self):
        for error, reason in ((ValueError('unknown'), 'raw_source_query_failed'),
                              (None, 'raw_source_paths_changed')):
            tap = raw.GoogleTvInput(ENTITY)
            tap.paths = {'consumer': CONSUMER}
            tap.listener = SimpleNamespace(is_running=True)
            with mock.patch.object(model, 'selected_paths', side_effect=error,
                                   return_value={'consumer': CONSUMER+'changed'}):
                self.assertFalse(tap.source_alive())
            row = tap.poll_startup()[-1]
            self.assertTrue(valid_record(row))
            self.assertEqual(row['reason'], reason)
            self.assertTrue(tap.failed.is_set())

    def test_removed_handle_can_only_refresh_an_idle_identical_live_source(self):
        for held, live, refreshed in ((False, True, True), (True, True, False), (False, False, False)):
            tap = raw.GoogleTvInput(ENTITY)
            tap.paths = {'consumer': CONSUMER, 'keyboard': KEYBOARD}
            listener = raw._Listener(tap, tap.paths)
            listener._selected_device_handles.add(123)
            if held:
                tap.hid(b'\2\1\0')
            current = tap.paths if live else {'consumer': CONSUMER+'changed'}
            with mock.patch.object(model, 'selected_paths', return_value=current), \
                 mock.patch.object(raw.RawInputButtonListener, '_handle_device_change') as base:
                listener._handle_device_change(2, 123)
            self.assertEqual(base.call_count, 0 if refreshed else 1)
            if refreshed:
                self.assertNotIn(123, listener._selected_device_handles)
                self.assertFalse(tap.failed.is_set())
                self.assertEqual(tap.poll_startup()[-1]['reason'], 'raw_device_refreshed')

    def test_refresh_refuses_unavailable_source_and_does_not_rebind_other_device(self):
        tap = raw.GoogleTvInput(ENTITY)
        tap.paths = {'consumer': CONSUMER}
        listener = raw._Listener(tap, tap.paths)
        listener._selected_device_handles.add(123)
        with mock.patch.object(model, 'selected_paths', side_effect=ValueError('missing')):
            listener._handle_device_change(2, 123)
        self.assertTrue(tap.failed.is_set())
        self.assertEqual(tap.poll_startup()[-1]['reason'], 'raw_device_removed')
        tap = raw.GoogleTvInput(ENTITY)
        listener = raw._Listener(tap, {'consumer': CONSUMER})
        with mock.patch.object(model, 'selected_paths') as scan:
            listener._handle_device_change(2, 456)
        scan.assert_not_called()
        self.assertFalse(tap.failed.is_set())

    def test_short_missing_collection_pauses_input_until_same_identity_is_reproved(self):
        tap = raw.GoogleTvInput(ENTITY)
        tap.paths = {'consumer': CONSUMER}
        listener = tap.listener = raw._Listener(tap, tap.paths)
        with mock.patch.object(type(listener), 'is_running', new_callable=mock.PropertyMock, return_value=True):
            with mock.patch.object(model, 'selected_paths', side_effect=ValueError('google_tv_input_unavailable')):
                self.assertTrue(tap.source_alive())
                self.assertTrue(tap.refresh_pending)
                self.assertEqual(tap.poll(), [])
                self.assertFalse(listener._is_selected_device_path(next(iter(listener.paths))))
            with mock.patch.object(model, 'selected_paths', return_value=tap.paths):
                self.assertTrue(listener._is_selected_device_path(next(iter(listener.paths))))
            self.assertFalse(tap.refresh_pending)
            self.assertFalse(tap.failed.is_set())
            self.assertEqual(tap.poll_startup()[-1]['reason'], 'raw_device_refreshed')

    def test_missing_collection_grace_expires_and_cannot_rearm_held_key(self):
        for held in (False, True):
            tap = raw.GoogleTvInput(ENTITY)
            tap.paths = {'consumer': CONSUMER}
            tap.listener = SimpleNamespace(is_running=True)
            if held:
                tap.hid(b'\2\1\0')
            clock = [100.0]
            with mock.patch.object(raw.time, 'monotonic', side_effect=lambda: clock[0]), \
                 mock.patch.object(model, 'selected_paths', side_effect=ValueError('google_tv_input_unavailable')):
                self.assertEqual(tap.source_alive(), not held)
                clock[0] += 1.01
                self.assertEqual(tap.poll()[0][0], 'error')
            self.assertTrue(tap.failed.is_set())

    def test_removed_idle_handle_can_wait_briefly_but_reports_stay_untrusted(self):
        tap = raw.GoogleTvInput(ENTITY)
        tap.paths = {'consumer': CONSUMER}
        listener = raw._Listener(tap, tap.paths)
        listener._selected_device_handles.add(123)
        with mock.patch.object(model, 'selected_paths', side_effect=ValueError('google_tv_input_unavailable')):
            listener._handle_device_change(2, 123)
        self.assertTrue(tap.refresh_pending)
        self.assertFalse(tap.failed.is_set())
        self.assertNotIn(123, listener._selected_device_handles)

    def test_missing_source_never_discards_a_queued_release_after_delivered_down(self):
        for source in ('hid', 'keyboard'):
            for entry in ('health', 'removed'):
                with self.subTest(source=source, entry=entry):
                    tap = raw.GoogleTvInput(ENTITY)
                    tap.paths = dict(consumer=CONSUMER, keyboard=KEYBOARD)
                    listener = tap.listener = raw._Listener(tap, tap.paths)
                    listener._selected_device_handles.add(123)
                    if source == 'hid':
                        tap.hid(b'\2\1\0')
                    else:
                        event = SimpleNamespace(source='keyboard', decode_error=None,
                            vkey=0xaf, make_code=0x30, flags=2, is_pressed=True)
                        tap.keyboard(event)
                    self.assertNotEqual(tap.poll()[0][1], '00'*8)
                    if source == 'hid':
                        tap.hid(b'\2\0\0')
                    else:
                        event.is_pressed = False
                        tap.keyboard(event)
                    with mock.patch.object(type(listener), 'is_running', new_callable=mock.PropertyMock, return_value=True), \
                         mock.patch.object(model, 'selected_paths', side_effect=ValueError('google_tv_input_unavailable')):
                        if entry == 'health':
                            self.assertFalse(tap.source_alive())
                        else:
                            listener._handle_device_change(2, 123)
                    # Fail/cancel the receive owner instead of silently losing
                    # UP and leaving its delivered DOWN logically held.
                    self.assertTrue(tap.failed.is_set())
                    self.assertFalse(tap.refresh_pending)
                    self.assertEqual(tap.poll()[0][0], 'error')

    def test_queue_age_and_repeated_health_evidence_are_bounded(self):
        tap = raw.GoogleTvInput(ENTITY)
        tap.put(('report', '00'*8, time.monotonic()-3))
        tap.poll()
        self.assertGreaterEqual(tap.poll_startup()[-1]['details']['queue_age_ms'], 3000)
        for _ in range(30):
            tap._record('success')
        rows = tap.poll_startup()
        self.assertEqual(len(rows), 16)
        self.assertTrue(all(valid_record(row) for row in rows))
        self.assertEqual(tap.poll_startup(), [])


class AudioTests(unittest.TestCase):
    def test_whole_split_and_joined_frames_have_identical_16k_output(self):
        whole = opened_decoder()
        expected = whole.handle_audio(frame(1))+whole.handle_audio(frame(2))
        self.assertEqual(len(expected), 1024)
        split = opened_decoder()
        actual = []
        for packet in (frame(1), frame(2)):
            for offset in range(0, 134, 20):
                actual.extend(split.handle_audio(packet[offset:offset+20]))
        self.assertEqual(actual, expected)
        self.assertEqual(opened_decoder().handle_audio(frame(1)+frame(2)), expected)

    def test_header_is_prior_state_not_an_extra_sample(self):
        target = opened_decoder()
        self.assertEqual(len(target.handle_audio(frame(1))), 256*2)
        self.assertEqual(target.capabilities.sample_rate, 8000)

    def test_adpcm_prior_state_and_nibble_order_match_independent_golden_vector(self):
        # CPython 3.12 audioop.adpcm2lin reference, 128 * 0x12,
        # initial (predictor, index)=(1000,20); no Cypress code is copied.
        target=opened_decoder()
        with mock.patch.object(target.session.dc,'process',side_effect=lambda samples:samples), \
             mock.patch.object(sys.modules['ovb_rc003.atvv_protocol'],'postprocess',side_effect=lambda samples,_gain:samples):
            pcm=target.handle_audio(frame(1,predictor=1000,index=20))
        self.assertEqual(pcm[:10],[1018,1018,1018,1032,1045,1052,1060,1071,1082,1088])

    def test_8k_toggle_retains_existing_open_second_press_and_close_policy(self):
        gate=Recording('toggle',codec=1)
        gate.control(START,1.)
        gate.control(b'\10',1.01)
        gate.control(STOP,1.1)
        command=gate.host_result(1,True,1.2)[0]
        self.assertTrue(gate.command_submitted(command))
        # Native 9451 reply is reason 1 / codec 1 / stream 0.
        gate.control(b'\4\1\1\0',1.3)
        self.assertEqual(gate.state,'recording')
        effects=gate.control(b'\10',2.)
        self.assertEqual(gate.state,'stopping')
        self.assertTrue(any(effect.kind=='device' and effect.value==b'\15\0' for effect in effects))

    def test_native_software_start_reaches_decoder_and_stop_confirms_cleanup(self):
        for stop in (b'\0\0', b'\0\1'):
            with self.subTest(stop=stop):
                gate = Recording('toggle', codec=1)
                gate.control(START, 1.)
                gate.control(STOP, 1.1)
                command = gate.host_result(1, True, 1.2)[0]
                self.assertTrue(gate.command_submitted(command))
                gate.control(b'\4\1\1\0', 1.3)
                self.assertEqual(gate.state, 'recording')
                self.assertFalse(gate.open_pending)
                audio = ChromecastAudioSession(gain_db=0)
                audio.handle_control(CAPS)
                audio.handle_control(b'\4\1\1\0')
                self.assertEqual(len(audio.handle_audio(frame(1))), 512)
                gate.finish(2., 'host_stop')
                gate.control(stop, 2.1)
                gate.host_stopped(1, True, 2.5)
                audio.handle_control(stop)
                self.assertEqual(gate.state, 'idle')
                self.assertFalse(gate.possible_open)
                self.assertFalse(audio.mic_open)

    def test_native_software_start_does_not_create_an_unsolicited_host_attempt(self):
        gate = Recording(codec=1)
        effects = gate.control(b'\4\1\1\0', 1.)
        self.assertFalse(any(effect.kind == 'host_start' for effect in effects))
        self.assertNotEqual(gate.state, 'recording')
        self.assertEqual(gate.reason, 'unsolicited_open')

    def test_software_reason_is_model_specific(self):
        for codec, unexpected_reason in ((1, 0), (2, 1)):
            with self.subTest(codec=codec):
                gate = Recording('toggle', codec=codec)
                gate.control(bytes((4, 3, codec, 1)), 1.)
                gate.control(STOP, 1.1)
                command = gate.host_result(1, True, 1.2)[0]
                self.assertTrue(gate.command_submitted(command))
                gate.control(bytes((4, unexpected_reason, codec, 0)), 1.3)
                self.assertNotEqual(gate.state, 'recording')
                self.assertEqual(gate.control_result, 'unsupported_voice_stream')

    def test_cancelled_software_open_waits_for_actual_stop_without_restarting(self):
        gate = Recording('toggle', codec=1)
        gate.control(START, 1.)
        gate.control(STOP, 1.1)
        command = gate.host_result(1, True, 1.2)[0]
        self.assertTrue(gate.command_submitted(command))
        gate.finish(1.3, 'host_stop')
        effects = gate.control(b'\4\1\1\0', 1.4)
        self.assertEqual(gate.state, 'stopping')
        self.assertFalse(any(effect.kind == 'host_start' for effect in effects))
        self.assertTrue(gate.possible_open)
        gate.control(b'\0\1', 1.5)
        gate.host_stopped(1, True, 1.9)
        self.assertEqual(gate.state, 'idle')
        self.assertFalse(gate.possible_open)

    def test_new_decoder_rejects_unverified_software_headers_and_classic_stop_is_unchanged(self):
        for start in (b'\4\0\1\0', b'\4\1\1\1', b'\4\2\1\0'):
            with self.subTest(start=start):
                audio = ChromecastAudioSession(gain_db=0)
                audio.handle_control(CAPS)
                with self.assertRaises(ATVVProtocolError):
                    audio.handle_control(start)
        gate = Recording(codec=2)
        gate.control(b'\4\3\2\1', 1.)
        gate.control(b'\0\1', 2.)
        self.assertEqual(gate.control_result, 'invalid_stop')

    def test_bad_header_gap_and_wrong_stream_are_rejected(self):
        for packet in (frame(1, index=89), frame(1)[:2]+b'\1'+frame(1)[3:]):
            with self.assertRaises(ATVVProtocolError):
                opened_decoder().handle_audio(packet)
        target = opened_decoder()
        target.handle_audio(frame(1))
        with self.assertRaises(ATVVProtocolError):
            target.handle_audio(frame(3))
        with self.assertRaises(ATVVProtocolError):
            target.handle_control(b'\4\3\2\2')

    def test_stop_drops_partial_frame_and_new_hold_has_no_old_state(self):
        target = opened_decoder()
        self.assertEqual(target.handle_audio(frame(1)[:20]), [])
        target.handle_control(STOP)
        self.assertFalse(target.mic_open)
        self.assertEqual(target.handle_audio(frame(1)[20:]), [])
        target.handle_control(START)
        self.assertEqual(target.handle_audio(frame(9)), opened_decoder().handle_audio(frame(9)))

    def test_sequence_wrap_and_sequence_only_sync(self):
        target = opened_decoder()
        target.handle_audio(frame(65535))
        target.handle_control(b'\12\0\1')
        self.assertEqual(len(target.handle_audio(frame(0))), 512)

    def test_classic_and_xiaomi_keep_the_original_16k_behavior(self):
        caps = bytes.fromhex('0b0100020300a00000')
        old, adapted = ATVVSession(gain_db=0), ChromecastAudioSession(gain_db=0)
        for payload in (caps, b'\4\3\2\1'):
            old.handle_control(payload)
            adapted.handle_control(payload)
        for payload in (bytes(120), bytes(40), bytes(range(160))):
            self.assertEqual(adapted.handle_audio(payload), old.handle_audio(payload))
        with self.assertRaises(ATVVProtocolError):
            ATVVSession().handle_control(CAPS)
        self.assertFalse(supported_capabilities(CAPS))
        self.assertTrue(supported_capabilities(CAPS, codec=1))
        self.assertFalse(supported_capabilities(CAPS, codec=9))

    def test_8k_gate_matches_only_the_negotiated_codec_and_sync(self):
        for codec in (1, 2):
            gate = Recording(codec=codec)
            gate.control(bytes((4, 3, codec, 1)), 1.0)
            self.assertEqual(gate.state, 'starting')
            gate.control(STOP, 2.0)
            self.assertEqual(gate.state, 'stopping')
        gate = Recording()
        gate.control(START, 1.0)
        self.assertEqual(gate.state, 'idle')


class HostRecoveryTests(unittest.TestCase):
    def setUp(self):
        from tests.test_chromecast_voice import HostTests
        HostTests.setUp(self)

    def test_rejected_frame_waits_for_async_cleanup_then_accepts_a_fresh_attempt(self):
        host = self.host
        host._start_host(1)
        host.decoder = opened_decoder()
        host.decoder.handle_audio(frame(1))
        host.state = 'recording'
        host.provider = 'chatterfly'
        control = self.owner._voice_shortcut.chatterfly_control
        control.completion_pending = True
        attempts = []
        released = threading.Event()
        second = threading.Event()

        def release():
            attempts.append(True)
            if len(attempts) < 3:
                return False
            control.completion_pending = False
            return True

        def reply(attempt, result):
            if result == 'released' and attempt == 1:
                released.set()

        original_start = host._start_host
        def start(attempt, epoch=None):
            original_start(attempt, epoch)
            if host.attempt == 2:
                second.set()

        host.client.voice_host.side_effect = reply
        with mock.patch.object(host, '_release_host_shortcut', side_effect=release), \
             mock.patch.object(host, '_start_host', side_effect=start):
            host.enqueue(dict(event='audio', attempt=1, data=frame(3).hex()))
            host.start(host.client)
            try:
                self.assertTrue(released.wait(2))
                self.assertTrue(host.thread.is_alive())
                self.assertTrue(host.closed)
                self.assertEqual(host.state, 'stopping')
                self.assertGreaterEqual(len(attempts), 3)
                host.enqueue(dict(event='state', attempt=1, data='idle'))
                host.enqueue(dict(event='host_start', attempt=2, data='epoch/0'))
                self.assertTrue(second.wait(2))
                self.assertEqual(host.attempt, 2)
            finally:
                host.stop()
        host.services.logger.error.assert_any_call(
            'Chromecast voice processing rejected: attempt=%s reason=%s', 1, 'lost_8k_audio_frame')

    def test_unclassified_failure_logs_only_type_and_keeps_terminal_behavior(self):
        host = self.host
        host.enqueue(dict(event='available', attempt=0, data='ready'))
        with mock.patch.object(host, '_handle', side_effect=RuntimeError('PRIVATE AUDIO TEXT')):
            host._run()
        call = host.services.logger.error.call_args
        self.assertEqual(call.args[-1], 'RuntimeError')
        self.assertNotIn('PRIVATE AUDIO TEXT', repr(call))

    def test_rejected_frame_does_not_admit_another_attempt_before_cleanup(self):
        host = self.host
        host._start_host(1)
        host.decoder = opened_decoder()
        host.decoder.handle_audio(frame(1))
        host.state = 'recording'
        checked = threading.Event()

        def poll():
            host._handle(dict(event='state', attempt=1, data='idle'))
            host._start_host(2)
            self.assertEqual(host.attempt, 1)
            self.assertFalse(host.closed)
            self.assertEqual(host.state, 'stopping')
            checked.set()
            host.stopping.set()

        host.enqueue(dict(event='audio', attempt=1, data=frame(3).hex()))
        with mock.patch.object(host, '_release_host_shortcut', return_value=False), \
             mock.patch.object(host, '_poll_host', side_effect=poll):
            host._run()
        self.assertTrue(checked.is_set())
        self.assertFalse(any(call.args[-1] == 'released' for call in host.client.voice_host.call_args_list))

    def test_failure_category_survives_persistent_logging_and_zip_export(self):
        from ovb_rc003 import logging_setup, log_export
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = logging_setup.log_file_path(root)
            path.parent.mkdir()
            handler = logging_setup.EvidenceFileHandler(path, encoding='utf-8')
            handler.addFilter(logging_setup.PrivacySafeExceptionFilter())
            logger = logging.Logger('google_tv_recovery_test')
            logger.addHandler(handler)
            try:
                host = self.host
                host.services = replace(host.services, logger=logger)
                host.enqueue(dict(event='available', attempt=0, data='ready'))
                with mock.patch.object(host, '_handle', side_effect=RuntimeError('PRIVATE AUDIO TEXT')):
                    host._run()
                destination = root / 'evidence.zip'
                result = log_export.export_logs(destination, root=root)
                self.assertEqual(result.outcome, 'exported')
                self.assertFalse(result.incomplete)
                with zipfile.ZipFile(destination) as archive:
                    content = archive.read('app.log').decode('utf-8')
                    self.assertIn('error_type=RuntimeError', content)
                    self.assertNotIn('PRIVATE AUDIO TEXT', content)
                    self.assertNotIn('Traceback', content)
            finally:
                logger.removeHandler(handler)
                handler.close()


class StartupConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import winrt.windows.devices.bluetooth.genericattributeprofile as gatt
        self.target = device.SelectedDevice(ENTITY)
        self.link = SimpleNamespace(can_maintain_connection=True, maintain_connection=False,
            session_status=0, close=mock.Mock())
        self.create_session = mock.AsyncMock(return_value=self.link)
        callbacks = {}
        self.watcher = SimpleNamespace(stop=mock.Mock())
        for name in ('added', 'removed', 'stopped', 'enumeration_completed'):
            setattr(self.watcher, 'add_' + name, lambda cb, name=name: callbacks.setdefault(name, cb))
            setattr(self.watcher, 'remove_' + name, mock.Mock())
        def start():
            callbacks['added'](None, SimpleNamespace(id='radio'))
            callbacks['enumeration_completed'](None, None)
        self.watcher.start = start
        self.opened = SimpleNamespace(device_id='selected', bluetooth_device_id=object(),
            connection_status=0, close=mock.Mock())
        self.ble = SimpleNamespace(get_device_selector_from_pairing_state=lambda _: 'paired',
            from_id_async=mock.AsyncMock(return_value=self.opened))
        infos = SimpleNamespace(create_watcher_aqs_filter=lambda _: self.watcher,
            find_all_async_aqs_filter_and_additional_properties=mock.AsyncMock(return_value=[
                SimpleNamespace(id='selected', name='Google TV Remote')]))
        modules = {
            'winrt.windows.devices.bluetooth': SimpleNamespace(
                BluetoothAdapter=SimpleNamespace(get_device_selector=lambda: 'radio'), BluetoothLEDevice=self.ble),
            'winrt.windows.devices.enumeration': SimpleNamespace(DeviceInformation=infos),
        }
        for patch in (mock.patch.dict(sys.modules, modules),
                      mock.patch.object(remote_selection, 'candidate_key', return_value=ENTITY),
                      mock.patch.object(gatt, 'GattSession',
                          SimpleNamespace(from_device_id_async=self.create_session))):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.target.close)

    async def test_missing_collection_requests_connection_then_reuses_its_session(self):
        def paths(_):
            if not self.link.maintain_connection:
                raise ValueError('google_tv_input_unavailable')
            self.assertFalse(self.target.google_tv_input)
            return {'consumer': CONSUMER}
        with mock.patch.object(model, 'selected_paths', side_effect=paths):
            await asyncio.wait_for(self.target.open(require_input=False), .5)
        self.assertTrue(self.target.google_tv_input)
        self.create_session.assert_awaited_once_with(self.opened.bluetooth_device_id)
        self.assertIs(self.target.voice_session, self.link)
        with mock.patch.object(self.target, '_discover_voice', new_callable=mock.AsyncMock) as discover:
            await self.target.open_voice(direct=True)
        discover.assert_awaited_once_with(direct=True)
        self.create_session.assert_awaited_once()
        self.target.close()
        self.assertFalse(self.link.maintain_connection)
        self.link.close.assert_called_once()

    async def test_cancel_wait_releases_connection_without_enabling_input_or_voice(self):
        with mock.patch.object(model, 'selected_paths', side_effect=ValueError('google_tv_input_unavailable')):
            pending = asyncio.create_task(self.target.open(require_input=False))
            try:
                for _ in range(20):
                    if self.create_session.await_count:
                        break
                    await asyncio.sleep(.01)
                self.create_session.assert_awaited_once()
                self.assertTrue(self.link.maintain_connection)
                self.assertFalse(self.target.google_tv_input)
                self.assertIsNone(self.target.voice_tx)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                self.target.close()
        self.assertFalse(self.link.maintain_connection)
        self.link.close.assert_called_once()
        self.assertFalse(self.target.input_pending)
        self.watcher.stop.assert_called_once()


class ReceiverTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_waits_for_missing_selected_collection_before_binding(self):
        target = device.SelectedDevice(ENTITY)
        paths = {'consumer': CONSUMER}
        with mock.patch.object(model, 'selected_paths', side_effect=[
                ValueError('google_tv_input_unavailable'), paths]):
            pending = asyncio.create_task(target._resolve_google_tv_input())
            await asyncio.sleep(0)
            self.assertTrue(target.input_pending)
            self.assertFalse(target.google_tv_input)
            self.assertEqual(await asyncio.wait_for(pending, 1), paths)
        self.assertFalse(target.input_pending)

    async def test_startup_wait_is_cancellable_without_late_ready(self):
        target = device.SelectedDevice(ENTITY)
        with mock.patch.object(model, 'selected_paths', side_effect=ValueError('google_tv_input_unavailable')):
            pending = asyncio.create_task(target._resolve_google_tv_input())
            await asyncio.sleep(0)
            self.assertTrue(target.input_pending)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertFalse(target.input_pending)
        self.assertFalse(target.google_tv_input)
        self.assertIsNone(target.device)

    async def test_startup_ambiguity_query_failure_and_changed_radio_never_wait(self):
        for error in (ValueError('ambiguous_google_tv_input'), OSError('unavailable metadata')):
            target = device.SelectedDevice(ENTITY)
            with mock.patch.object(model, 'selected_paths', side_effect=error) as query:
                with self.assertRaisesRegex(Exception, 'input_identity_unconfirmed'):
                    await target._resolve_google_tv_input()
            query.assert_called_once_with(ENTITY)
            self.assertFalse(target.input_pending)
        target.changed.set()
        with mock.patch.object(model, 'selected_paths') as query:
            with self.assertRaisesRegex(Exception, 'radio_ambiguous'):
                await target._resolve_google_tv_input()
        query.assert_not_called()

    async def test_pair_scan_lists_new_alias_but_keeps_unknown_names_disabled(self):
        from ovb_rc003 import ble_transport_winrt
        infos = [SimpleNamespace(name=name, properties={'System.Devices.Aep.ContainerId': value})
                 for name,value in [('Google TV Remote','11111111-1111-4111-8111-111111111111'),
                                    ('Google TV Remote Plus','22222222-2222-4222-8222-222222222222')]]
        api = SimpleNamespace(bluetooth_le_device=SimpleNamespace(get_device_selector_from_pairing_state=lambda _: 'paired'),
            device_information=SimpleNamespace(find_all_async_aqs_filter_and_additional_properties=mock.AsyncMock(return_value=infos)))
        with mock.patch.object(ble_transport_winrt,'_import_winrt',return_value=api):
            rows=await remote_selection._scan_paired()
        self.assertEqual([row['profile'] for row in rows],[remote_selection.CHROMECAST_PROFILE,''])

    async def test_name_alone_cannot_enable_new_hardware_or_codec(self):
        for verified in (True,False):
            target=device.SelectedDevice(ENTITY)
            callbacks={}
            watcher=SimpleNamespace(stop=mock.Mock())
            for name in ('added','removed','stopped','enumeration_completed'):
                setattr(watcher,'add_'+name,lambda cb,name=name:callbacks.setdefault(name,cb))
                setattr(watcher,'remove_'+name,mock.Mock())
            def start():
                callbacks['added'](None,SimpleNamespace(id='radio'))
                callbacks['enumeration_completed'](None,None)
            watcher.start=start
            opened=SimpleNamespace(device_id='selected',close=mock.Mock())
            ble=SimpleNamespace(get_device_selector_from_pairing_state=lambda _: 'paired',from_id_async=mock.AsyncMock(return_value=opened))
            infos=SimpleNamespace(create_watcher_aqs_filter=lambda _:watcher,
                find_all_async_aqs_filter_and_additional_properties=mock.AsyncMock(return_value=[SimpleNamespace(id='selected',name='Google TV Remote')]))
            modules={'winrt.windows.devices.bluetooth':SimpleNamespace(BluetoothAdapter=SimpleNamespace(get_device_selector=lambda:'radio'),BluetoothLEDevice=ble),
                     'winrt.windows.devices.enumeration':SimpleNamespace(DeviceInformation=infos)}
            with mock.patch.dict(sys.modules,modules),mock.patch.object(remote_selection,'candidate_key',return_value=ENTITY), \
                 mock.patch.object(model,'selected_paths',side_effect=None if verified else ValueError('unverified'),return_value={'consumer':CONSUMER}):
                if verified:
                    await target.open(require_input=False)
                    self.assertTrue(target.google_tv_input)
                    self.assertEqual(target.voice_codec,1)
                else:
                    with self.assertRaisesRegex(Exception,'input_identity_unconfirmed'):
                        await target.open(require_input=False)
                    ble.from_id_async.assert_not_called()
                    self.assertFalse(target.google_tv_input)
                target.close()

    async def test_worker_routes_verified_model_to_standard_input_not_driver_tap(self):
        identity=SessionIdentity.create(ENTITY)
        commands,events=Channel(identity,commands=True),Channel(identity,commands=False)
        inbox=deque([commands.encode('start',mode='run')])
        reports=deque([('hook_ready','',time.monotonic())])
        target=SimpleNamespace(google_tv_input=True,changed=threading.Event(),open=mock.AsyncMock(),close_voice=mock.AsyncMock(),close=mock.Mock())
        tap=SimpleNamespace(start=mock.Mock(),abort_start=mock.Mock(),source_alive=lambda:True,
            poll=lambda:[reports.popleft()] if reports else [],poll_startup=lambda:[],close=mock.Mock(return_value=True))
        received=[]
        def write(raw_event):
            event=events.decode(raw_event)
            received.append(event)
            if event['type']=='ready':
                inbox.append(commands.encode('stop'))
        with mock.patch.object(worker,'_selected',return_value=True),mock.patch.object(worker,'SelectedDevice',return_value=target), \
             mock.patch.object(worker,'GoogleTvInput',return_value=tap) as factory,mock.patch.object(worker,'HidTap') as legacy, \
             mock.patch.object(worker,'verify_peer'),mock.patch.object(worker,'inspect_peer'):
            result=await asyncio.wait_for(worker.receive(identity,SimpleNamespace(pid=1),SimpleNamespace(read=lambda:inbox.popleft() if inbox else None,write=write)),3)
        self.assertEqual(result,0)
        factory.assert_called_once_with(ENTITY, collect_key_samples=True)
        legacy.assert_not_called()
        self.assertTrue(any(event['type']=='ready' for event in received))
        tap.close.assert_called_once()

    def make_receiver(self, codec=1, **kwargs):
        self.sent = []
        target = SimpleNamespace(voice_codec=codec, open_voice=mock.AsyncMock(), close_voice=mock.AsyncMock(),
            write_voice=mock.AsyncMock(), voice_attributes={57:'control',54:'audio'})
        with mock.patch.object(receiver.config, 'load_config', return_value={}):
            adapter = receiver.VoiceReceiver(target, lambda *row:self.sent.append(row), direct_notifications=True, **kwargs)
        self.target, self.adapter = target, adapter
        return adapter

    async def test_detect_only_uses_negotiated_codec_without_opening_or_decoding_audio(self):
        for codec in (1, 2):
            with self.subTest(codec=codec):
                adapter = self.make_receiver(codec=codec, detect_only=True)
                adapter.available = True
                adapter.notification(57, bytes((4, 3, 3-codec, 1)), time.monotonic())
                self.assertFalse(any(r[0] == 'mic' for r in self.sent))
                for _ in range(2):
                    adapter.notification(57, bytes((4, 3, codec, 1)), time.monotonic())
                adapter.notification(54, frame(1), time.monotonic())
                adapter.notification(57, STOP, time.monotonic())
                adapter.notification(57, bytes((4, 3, codec, 2)), time.monotonic())
                await adapter.tick()
                self.assertEqual([r[2] for r in self.sent if r[0] == 'mic'], ['pressed', 'pressed'])
                self.assertFalse(any(r[0] in ('audio', 'host_start') for r in self.sent))
                self.assertEqual(adapter.gate.state, 'idle')
                self.assertFalse(adapter.queue)
                self.target.write_voice.assert_not_awaited()

    async def test_negotiation_frame_coalescing_host_decode_and_normal_release(self):
        adapter = self.make_receiver()
        async def write(command):
            # ATVV 1.0 section 3: 0003 is a fixed legacy field, not a
            # requested sampling rate. The remote reports its codec in CAPS.
            self.assertEqual(command, bytes.fromhex('0a0100000303'))
            adapter.notification(57, CAPS, time.monotonic())
        self.target.write_voice.side_effect = write
        await adapter.open()
        self.assertTrue(adapter.available)
        adapter.notification(57, START, time.monotonic())
        for offset in range(0,134,20):
            adapter.notification(54,frame(1)[offset:offset+20],time.monotonic())
        adapter.notification(57,b'\12\0\1',time.monotonic())
        adapter.notification(57,STOP,time.monotonic())
        audio=[row for row in self.sent if row[0]=='audio']
        self.assertEqual(len(audio),1)
        self.assertEqual(bytes.fromhex(audio[0][2]),frame(1))
        self.assertEqual(adapter.gate.state,'stopping')
        host = VoiceHost(mock.Mock())
        host.attempt,host.state,host.decoder=1,'starting',ChromecastAudioSession(gain_db=0)
        channel = Channel(SessionIdentity.create(ENTITY),commands=False)
        channel.encode('ready')
        for kind,attempt,data,stamp in self.sent:
            channel.encode('voice',event=kind,attempt=attempt,data=data,time=stamp)
            if kind in ('control','audio'):
                host._handle(dict(event=kind,attempt=attempt,data=data))
        self.assertEqual(host.pending_samples,512)
        self.assertFalse(host.decoder.mic_open)
        await adapter.close()

    async def test_new_model_write_gate_accepts_standard_caps_rejects_codec_substitution(self):
        from winrt.windows.devices.bluetooth import BluetoothConnectionStatus
        target = device.SelectedDevice(ENTITY)
        target.voice_codec = 1
        target.device = SimpleNamespace(connection_status=BluetoothConnectionStatus.CONNECTED)
        target.voice_tx = SimpleNamespace(write_value_with_result_and_option_async=mock.AsyncMock(
            return_value=SimpleNamespace(status=0)))
        target.voice_write_option = 0
        writer = mock.Mock()
        with mock.patch('winrt.windows.storage.streams.DataWriter', return_value=writer):
            for bad in ('0a0100000103', '0a0100000203'):
                with self.assertRaises(device.PipeError):
                    await target.write_voice(bytes.fromhex(bad))
            writer.write_bytes.assert_not_called()
            await target.write_voice(bytes.fromhex('0a0100000303'))
        writer.write_bytes.assert_called_once_with(bytes.fromhex('0a0100000303'))
        writer.close.assert_called_once()

    def test_partial_fragments_never_cross_attempt_or_stream(self):
        adapter=self.make_receiver()
        adapter.emit('host_start',1,'epoch/0',1.)
        adapter.emit('audio',1,frame(1)[:20].hex(),1.)
        adapter.emit('host_stop',1,'released',2.)
        adapter.emit('host_start',2,'epoch/0',3.)
        adapter.emit('control',2,START.hex(),3.)
        for offset in range(0,134,20):
            adapter.emit('audio',2,frame(7)[offset:offset+20].hex(),3.)
        self.assertEqual([bytes.fromhex(r[2]) for r in self.sent if r[0]=='audio'],[frame(7)])

    def test_small_notifications_do_not_fill_host_startup_queue(self):
        adapter=self.make_receiver()
        for seq in range(150):
            for offset in range(0,134,20):
                adapter.emit('audio',1,frame(seq)[offset:offset+20].hex(),1.)
            adapter.emit('control',1,b'\12\0\1'.hex(),1.)
        self.assertEqual(len(self.sent),150)  # 4.8 seconds, below 256 host events.

    async def test_classic_device_refuses_new_codec_reply(self):
        adapter=self.make_receiver(codec=2)
        async def write(command):
            self.assertEqual(command,GET_CAPABILITIES)
            adapter.notification(57,CAPS,time.monotonic())
        self.target.write_voice.side_effect=write
        await adapter.open()
        self.assertFalse(adapter.available)
        self.assertFalse(any(r[0]=='host_start' for r in self.sent))
        await adapter.close()
