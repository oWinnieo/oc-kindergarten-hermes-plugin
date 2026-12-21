from __future__ import annotations

import argparse
import contextlib
import http.client
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kindergarten import outbox as outbox_module
from kindergarten.cli import kindergarten_command, register_cli
from kindergarten.client import HttpOutcome, KindergartenClient
from kindergarten.config import ProfileStore
from kindergarten.outbox import SerialOutbox

TOKEN = "ockg_rt_" + "R" * 43


def payload(number: int):
    return {"bridgeVersion": 1, "bridgeEventId": f"event-{number}", "provider": "hermes",
            "hook": "pre_llm_call", "data": {}}


class RaisingThenOkClient:
    def __init__(self, failures: int):
        self.failures = failures
        self.sent = []

    def send_event(self, event, token):
        if self.failures:
            self.failures -= 1
            raise http.client.BadStatusLine("garbage")
        self.sent.append(event)
        return HttpOutcome(200, "success")


class DeliveryThreadTest(unittest.TestCase):
    def test_exception_in_a_round_does_not_stop_the_loop(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ProfileStore(Path(temporary) / ".hermes")
            store.load_or_create_identity("default")
            store.save_connection("https://kindergarten.example", TOKEN)
            client = RaisingThenOkClient(failures=2)
            outbox = SerialOutbox(store, client_factory=lambda endpoint: client)
            with patch.object(outbox_module, "ROUND_BACKOFF_START_SECONDS", 0.01), \
                    self.assertLogs("kirara", level="WARNING") as logs:
                outbox.enqueue(payload(1))
                deadline = time.monotonic() + 5
                while not client.sent and time.monotonic() < deadline:
                    time.sleep(0.02)
                outbox.stop()
            self.assertEqual(len(client.sent), 1)
            self.assertTrue(outbox._thread is not None)
            self.assertEqual(outbox.pending_count(), 0)
            joined = "\n".join(logs.output)
            self.assertIn("BadStatusLine", joined)
            self.assertNotIn("garbage", joined)
            self.assertNotIn(TOKEN, joined)
            state = store.load_delivery_state()
            self.assertEqual(state["lastErrorType"], "BadStatusLine")
            self.assertEqual(state["lastErrorReason"], "unexpected_error")
            self.assertIn("lastSuccessAt", state)
            self.assertNotIn(TOKEN, json.dumps(state))

    def test_backoff_doubles_and_is_capped(self):
        with tempfile.TemporaryDirectory() as temporary:
            outbox = SerialOutbox(ProfileStore(Path(temporary) / ".hermes"))
            with self.assertLogs("kirara", level="WARNING"):
                delays = [outbox._round_failed(RuntimeError("x")) for _ in range(12)]
            self.assertEqual(delays[:4], [2.0, 4.0, 8.0, 16.0])
            self.assertEqual(delays[-1], 300.0)

    def test_damaged_queue_item_is_dropped_not_fatal(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ProfileStore(Path(temporary) / ".hermes")
            store.load_or_create_identity("default")
            store.save_connection("https://kindergarten.example", TOKEN)
            outbox = SerialOutbox(store, client_factory=lambda endpoint: None)
            store.outbox_dir.mkdir(parents=True)
            (store.outbox_dir / "0001-bad.json").write_text(
                json.dumps({"attempt": "x", "nextAttemptAt": "soon", "payload": {}})
            )
            self.assertTrue(outbox.flush_once())
            self.assertEqual(outbox.pending_count(), 0)

    def test_retryable_outcome_records_last_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ProfileStore(Path(temporary) / ".hermes")
            store.load_or_create_identity("default")
            store.save_connection("https://kindergarten.example", TOKEN)

            class Client:
                def send_event(self, event, token):
                    return HttpOutcome(None, "invalid_response")

            outbox = SerialOutbox(store, client_factory=lambda endpoint: Client())
            outbox.start = lambda: None
            outbox.enqueue(payload(1))
            outbox.flush_once()
            state = store.load_delivery_state()
            self.assertEqual(state["lastErrorReason"], "invalid_response")
            self.assertEqual(outbox.pending_count(), 1)


class ClientExceptionTest(unittest.TestCase):
    def test_post_turns_any_exception_into_an_outcome(self):
        client = KindergartenClient("https://kindergarten.example")
        for error in (http.client.IncompleteRead(b"x"), http.client.BadStatusLine("x"),
                      RuntimeError("boom")):
            with patch("urllib.request.OpenerDirector.open", side_effect=error):
                outcome = client.send_event(payload(1), TOKEN)
            self.assertIsNone(outcome.status)
            self.assertIn(outcome.category, {"network_error", "invalid_response"})

    def test_preview_check_fails_closed_on_any_exception(self):
        client = KindergartenClient("https://kindergarten.example")
        for error in (http.client.HTTPException(), RuntimeError(), KeyError("x")):
            with patch.object(client, "_post", side_effect=error):
                self.assertFalse(client.allows_preview({}, TOKEN))


class ShareRepliesTest(unittest.TestCase):
    def parse(self, *argv):
        parser = argparse.ArgumentParser()
        register_cli(parser)
        return parser.parse_args(list(argv))

    def test_flags(self):
        self.assertIsNone(self.parse("pair", "CODE").share_replies)
        self.assertTrue(self.parse("pair", "CODE", "--share-replies").share_replies)
        self.assertFalse(self.parse("pair", "CODE", "--no-share-replies").share_replies)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parse("pair", "CODE", "--share-replies", "--no-share-replies")
        self.assertEqual(self.parse("share-replies", "off").state, "off")

    def test_toggle_keeps_pairing_and_shows_in_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            store = ProfileStore(home)
            store.load_or_create_identity("default")
            store.save_connection("https://kindergarten.example", TOKEN, share_replies=True)
            with patch.dict(os.environ, {"HERMES_HOME": str(home)}):
                for state, expected in (("off", False), ("on", True)):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(kindergarten_command(
                            argparse.Namespace(kindergarten_command="share-replies", state=state)
                        ), 0)
                    self.assertNotIn(TOKEN, output.getvalue())
                    connection = store.load_connection()
                    self.assertEqual(connection.token, TOKEN)
                    self.assertEqual(connection.share_replies, expected)
                    self.assertEqual(os.stat(store.connection_path).st_mode & 0o777, 0o600)
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        kindergarten_command(
                            argparse.Namespace(kindergarten_command="status", json_output=True)
                        )
                    status = json.loads(output.getvalue())
                    self.assertEqual(status["shareReplies"], expected)
                    self.assertEqual(status["replyPolicy"], "owner" if expected else "disabled")

    def test_pair_default_follows_owner_and_repair_keeps_local_choice(self):
        import threading
        from http.server import ThreadingHTTPServer

        from tests.test_cli import PairHandler

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            server = ThreadingHTTPServer(("127.0.0.1", 0), PairHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            endpoint = f"http://127.0.0.1:{server.server_port}"

            def pair(share):
                with contextlib.redirect_stdout(io.StringIO()):
                    return kindergarten_command(argparse.Namespace(
                        kindergarten_command="pair", pairing_code="ABCDE-F0123-45678-9ABCD",
                        endpoint=endpoint, label="default", share_replies=share,
                    ))

            try:
                with patch.dict(os.environ, {"HERMES_HOME": str(home)}), patch(
                    "kindergarten.cli.SerialOutbox.start", return_value=None
                ):
                    store = ProfileStore(home)
                    self.assertEqual(pair(None), 0)
                    self.assertTrue(store.load_connection().share_replies)
                    self.assertEqual(pair(False), 0)
                    self.assertFalse(store.load_connection().share_replies)
                    self.assertEqual(pair(None), 0)
                    self.assertFalse(store.load_connection().share_replies)
            finally:
                server.shutdown()
                server.server_close()

    def test_toggle_without_pairing_changes_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            with patch.dict(os.environ, {"HERMES_HOME": str(home)}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(kindergarten_command(
                    argparse.Namespace(kindergarten_command="share-replies", state="on")
                ), 1)
            self.assertFalse(ProfileStore(home).connection_path.exists())


if __name__ == "__main__":
    unittest.main()


class QuarantineTest(unittest.TestCase):
    def test_head_item_that_keeps_raising_is_set_aside(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ProfileStore(Path(temporary) / ".hermes")
            store.load_or_create_identity("default")
            store.save_connection("https://kindergarten.example", TOKEN)
            sent = []

            class Client:
                def send_event(self, event, token):
                    if event["bridgeEventId"] == "poison":
                        raise RuntimeError("boom")
                    sent.append(event["bridgeEventId"])
                    return HttpOutcome(200, "success")

            outbox = SerialOutbox(store, client_factory=lambda endpoint: Client())
            store.outbox_dir.mkdir(parents=True)
            poison = store.outbox_dir / "0001-poison.json"
            poison.write_text(json.dumps({
                "attempt": 0, "nextAttemptAt": 0,
                "payload": {"bridgeEventId": "poison", "hook": "post_llm_call",
                            "data": {"messageContent": "private words"}},
            }))
            (store.outbox_dir / "0002-ok.json").write_text(json.dumps({
                "attempt": 0, "nextAttemptAt": 0, "payload": payload(2),
            }))
            delays = []
            with self.assertLogs("kirara", level="WARNING"):
                for _ in range(outbox_module.MAX_HEAD_FAILURES):
                    with self.assertRaises(RuntimeError):
                        outbox.flush_once()
                    delays.append(outbox._round_failed(RuntimeError("boom")))
            self.assertEqual(delays[-1], 0.0)
            self.assertEqual(outbox.pending_count(), 1)
            self.assertEqual(outbox.quarantined_count(), 1)
            moved = next(outbox.quarantine_dir.glob("*.json"))
            self.assertNotIn("private words", moved.read_text())
            self.assertEqual(os.stat(moved).st_mode & 0o777, 0o600)
            self.assertTrue(outbox.flush_once())
            self.assertEqual(sent, ["event-2"])
            self.assertEqual(store.load_delivery_state()["lastErrorReason"], "event_quarantined")
            with patch.dict(os.environ, {"HERMES_HOME": str(store.profile_home)}):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    kindergarten_command(
                        argparse.Namespace(kindergarten_command="status", json_output=True)
                    )
            self.assertEqual(json.loads(output.getvalue())["quarantinedOutbox"], 1)
            outbox.clear()
            self.assertEqual(outbox.quarantined_count(), 0)
