"""First-gesture preparation and receiver lifecycle, without live devices."""
import asyncio
from collections import deque
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ovb_rc003 import chromecast_classic_input as classic
from ovb_rc003 import chromecast_hid_worker as worker
from ovb_rc003 import doubao_voice_keyboard as keyboard
from ovb_rc003 import chromecast_client as client_module, logging_setup
from ovb_rc003.chromecast_channel import Channel, ChannelError, SessionIdentity
from ovb_rc003.chromecast_observation import Observation
from tests.test_diagnostic_failure_export import exported


class KeyboardPreparationTests(unittest.TestCase):
    def device(self, *, number=0, result=None):
        value = Mock(number=number)
        value.process.poll.return_value = result
        return value

    def test_live_preparation_is_kept_without_waiting_or_sending_keys(self):
        host = keyboard.KeyboardHost()
        device = self.device()
        with patch.object(keyboard, "PreparedKeyboard", return_value=device) as create:
            host.warm_up()
            host.warm_up()
            create.assert_called_once_with()
        device.close.assert_not_called()
        device.begin.assert_not_called()
        device.process.stdin.write.assert_not_called()

    def test_failed_unused_preparation_is_retried_at_connection_ready(self):
        host = keyboard.KeyboardHost()
        failed, prepared = self.device(result=7), self.device()
        with patch.object(keyboard, "PreparedKeyboard", side_effect=[failed, prepared]) as create:
            host.warm_up()
            host.warm_up()
            host.warm_up()
            self.assertEqual(create.call_count, 2)
        failed.close.assert_called_once_with()
        self.assertIs(host.keyboard, prepared)
        prepared.begin.assert_not_called()

    def test_used_owner_is_never_replaced_by_connection_preparation(self):
        for result in (None, 1, 6):
            with self.subTest(result=result):
                host = keyboard.KeyboardHost()
                device = host.keyboard = self.device(number=1, result=result)
                with patch.object(keyboard, "PreparedKeyboard") as create:
                    host.warm_up()
                    create.assert_not_called()
                device.close.assert_not_called()
                self.assertIs(host.keyboard, device)

    def test_preparation_cleanup_failure_does_not_create_a_second_owner(self):
        host = keyboard.KeyboardHost()
        device = host.keyboard = self.device(result=1)
        device.close.side_effect = RuntimeError("reader still running")
        with patch.object(keyboard, "PreparedKeyboard") as create:
            with self.assertRaisesRegex(RuntimeError, "reader still running"):
                host.warm_up()
            create.assert_not_called()
        self.assertIs(host.keyboard, device)

    def test_preparation_status_distinguishes_pending_ready_failure_and_gesture(self):
        host = keyboard.KeyboardHost()
        self.assertEqual(host.preparation_status(), "not_started")
        device = host.keyboard = self.device()
        device.ready = False
        self.assertEqual(host.preparation_status(), "pending")
        device.ready = True
        self.assertEqual(host.preparation_status(), "ready")
        device.refresh.side_effect = keyboard.KeyboardStartError("keyboard_not_ready", "not ready")
        device.process.poll.return_value = 7
        self.assertEqual(host.preparation_status(), "failed/7")
        device.number = 1
        device.refresh.reset_mock()
        self.assertEqual(host.preparation_status(), "in_use")
        device.refresh.assert_not_called()


class ReceiverPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_failure_or_cancel_before_ready_preserves_preparation_and_terminal_in_export(self):
        for fail_start in (True, False):
            with self.subTest(fail_start=fail_start), TemporaryDirectory() as temporary:
                root = Path(temporary)
                handler = logging_setup.EvidenceFileHandler(root / "logs" / "app.log", asynchronous=True)
                handler.addFilter(logging_setup.PrivacySafeExceptionFilter())
                handler.setFormatter(logging.Formatter(logging_setup.LOG_FORMAT))
                logger = logging.getLogger("ovb_rc003")
                level = logger.level
                logger.setLevel(logging.INFO)
                logger.addHandler(handler)
                identity = SessionIdentity.create("a" * 64)
                commands, reader = Channel(identity, commands=True), Channel(identity, commands=False)
                inbox = deque([commands.encode("start", mode="run", voice=True)])
                received = []
                owner = client_module.Client(identity.entity, mode="run", on_edge=Mock())
                owner.identity = identity
                device = NS(classic_input_model=classic._B_MODEL, changed=asyncio.Event(),
                            open=AsyncMock(), close_voice=AsyncMock(), close=Mock(), poll_voice=lambda: [])
                pending = None

                async def start_input():
                    nonlocal pending
                    pending = asyncio.current_task()
                    if fail_start:
                        raise classic.PipeError("input_identity_unconfirmed")
                    inbox.append(commands.encode("stop"))
                    await asyncio.Event().wait()

                def write(raw):
                    event = reader.decode(raw)
                    received.append(event)
                    if event["type"] == "evidence":
                        owner._observe_evidence(event)
                    elif event["type"] == "diagnostic":
                        owner._observe_diagnostic(event)

                tap = Mock(start=start_input, poll=Mock(return_value=[]), poll_startup=Mock(return_value=[]),
                           waiting_for_link=False, close=Mock(return_value=True))
                tap.abort_start.side_effect = lambda: pending.cancel() if pending is not None else None
                host = Mock(preparation_status=Mock(return_value="failed/7"))
                pipe = NS(read=lambda: inbox.popleft() if inbox else None, write=write)
                try:
                    with (patch.object(worker, "_selected", return_value=True),
                          patch.object(worker, "SelectedDevice", return_value=device),
                          patch.object(worker, "inspect_peer"), patch.object(worker, "verify_peer"),
                          patch.object(worker, "enable_sensitive_logging"),
                          patch.object(worker.config, "load_config", return_value={"voice_program": {"provider": "doubao_ime"}}),
                          patch.object(keyboard, "installed_service", return_value=True),
                          patch.object(keyboard, "KeyboardHost", return_value=host),
                          patch.object(classic, "ChromecastClassicInput", return_value=tap),
                          patch.object(client_module.diagnostics, "request")):
                        result = await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 3)
                finally:
                    logger.removeHandler(handler)
                    logger.setLevel(level)
                    handler.close()
                self.assertEqual(result, 0)
                self.assertEqual(received[-1]["type"], "error" if fail_start else "stopped")
                self.assertEqual(received[-1]["reason"], "input_identity_unconfirmed" if fail_start else "stopped")
                self.assertFalse(any(row["type"] in ("ready", "edge", "voice") for row in received))
                owner.on_edge.assert_not_called()
                summaries = [row["record"] for row in received if row.get("record", {}).get("kind") == "summary"]
                self.assertEqual(summaries[-1]["counts"]["send_failed"], 0)
                _, manifest, files = exported(root)
                self.assertFalse(manifest["incomplete"])
                records = [json.loads(line.split("record=", 1)[1]) for line in files["app.log"].splitlines()
                           if "Chromecast evidence" in line]
                preparation = next(row for row in records if row["kind"] == "keyboard_preparation")
                self.assertEqual((preparation["state"], preparation["native_code"]), ("failed", 7))
                self.assertNotIn(str(root), files["app.log"])

    async def test_preparation_metadata_is_valid_before_input_ready_without_authorizing_keys(self):
        identity = SessionIdentity.create("a" * 64)
        for state, code in (("pending", -1), ("ready", -1), ("in_use", -1), ("not_started", -1),
                            ("failed", -1), ("failed", 7), ("failed", 1073807364)):
            reader, sender = Channel(identity, commands=False), Channel(identity, commands=False)
            records = []
            Observation(records.append).keyboard_preparation(state, code)
            row = reader.decode(sender.encode("evidence", record=records[0]))
            self.assertEqual(row["record"]["state"], state)
            self.assertFalse(reader.ready)
            self.assertFalse(reader.closed)
            terminal = reader.decode(sender.encode("error", reason="input_identity_unconfirmed"))
            self.assertEqual(terminal["reason"], "input_identity_unconfirmed")
        for state, code in (([], -1), ("path/private", -1), ("ready/key_down", -1), ("failed", "private"),
                            ("failed", 2**32), ("ready", 7)):
            sender = Channel(identity, commands=False)
            records = []
            Observation(records.append).keyboard_preparation(state, code)
            with self.assertRaises(ChannelError):
                sender.encode("evidence", record=records[0])

    async def test_connection_retries_only_unused_failed_preparation_and_preserves_edges(self):
        for first_exit in (None, 7):
            with self.subTest(first_exit=first_exit):
                identity = SessionIdentity.create("a" * 64)
                commands, reader = Channel(identity, commands=True), Channel(identity, commands=False)
                inbox = deque([commands.encode("start", mode="run", voice=True)])
                received = []
                devices = [Mock(number=0), Mock(number=0)]
                devices[0].process.poll.return_value = first_exit
                devices[1].process.poll.return_value = None
                devices[0].ready = devices[1].ready = True
                if first_exit is not None:
                    devices[0].refresh.side_effect = keyboard.KeyboardStartError("keyboard_not_ready", "not ready")
                device = NS(classic_input_model=classic._B_MODEL, changed=asyncio.Event(),
                            open=AsyncMock(), close_voice=AsyncMock(), close=Mock(), poll_voice=lambda: [])

                async def start_input():
                    self.assertEqual(create.call_count, 1)

                def write(raw):
                    event = reader.decode(raw)
                    received.append(event)
                    if event["type"] == "ready":
                        self.assertEqual(create.call_count, 1 if first_exit is None else 2)
                    if event["type"] == "edge" and event["action"] == "up":
                        inbox.append(commands.encode("stop"))

                stamp = time.monotonic()
                tap = Mock(start=start_input, poll=Mock(return_value=[
                    ("hook_ready", "", stamp), ("report", "0300000000000000", stamp),
                    ("report", "0000000000000000", stamp)]), source_alive=lambda: True,
                    poll_startup=Mock(return_value=[]), waiting_for_link=False, close=Mock(return_value=True))
                voice = NS(open=AsyncMock(), close=AsyncMock(), tick=AsyncMock(), stop=Mock(),
                           retry_ready=lambda: False, hardware_stopped=True, available=False)
                pipe = NS(read=lambda: inbox.popleft() if inbox else None, write=write)
                with (patch.object(worker, "_selected", return_value=True),
                      patch.object(worker, "SelectedDevice", return_value=device),
                      patch.object(worker, "inspect_peer"), patch.object(worker, "verify_peer"),
                      patch.object(worker, "enable_sensitive_logging"),
                      patch.object(worker.config, "load_config", return_value={"voice_program": {"provider": "doubao_ime"}}),
                      patch.object(keyboard, "installed_service", return_value=True),
                      patch.object(keyboard, "PreparedKeyboard", side_effect=devices) as create,
                      patch.object(classic, "ChromecastClassicInput", return_value=tap),
                      patch("ovb_rc003.chromecast_voice_receiver.VoiceReceiver", return_value=voice)):
                    result = await asyncio.wait_for(worker.receive(identity, NS(pid=1), pipe), 3)
                self.assertEqual(result, 0)
                self.assertEqual([row["action"] for row in received if row["type"] == "edge"], ["down", "up"])
                self.assertEqual(received[-1]["type"], "stopped")
                preparation = [row["record"] for row in received
                               if row.get("record", {}).get("kind") == "keyboard_preparation"]
                self.assertEqual([row["state"] for row in preparation],
                                 ["ready" if first_exit is None else "failed", "ready"])
                self.assertEqual(preparation[0]["native_code"], -1 if first_exit is None else 7)
                voice.close.assert_awaited_once()
                devices[0].begin.assert_not_called()


if __name__ == "__main__":
    unittest.main()
