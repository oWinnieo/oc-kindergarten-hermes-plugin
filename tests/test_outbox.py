from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kindergarten.client import HttpOutcome
from kindergarten.config import ProfileStore
from kindergarten.outbox import SerialOutbox

TOKEN = "ockg_rt_" + "A" * 43


class FakeClient:
    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.calls = []

    def send_event(self, payload, token):
        self.calls.append((payload, token))
        return self.outcomes.pop(0)


def payload(number: int):
    return {
        "bridgeVersion": 1,
        "bridgeEventId": f"event-{number}",
        "provider": "hermes",
    }


class SerialOutboxTest(unittest.TestCase):
    def _outbox(self, temporary, outcomes, clock=lambda: 100.0):
        store = ProfileStore(Path(temporary) / ".hermes")
        store.load_or_create_identity("default")
        store.save_connection("https://kindergarten.example", TOKEN)
        client = FakeClient(list(outcomes))
        outbox = SerialOutbox(
            store,
            client_factory=lambda endpoint: client,
            clock=clock,
        )
        outbox.start = lambda: None
        return store, client, outbox

    def test_success_is_serial_and_removes_event(self):
        with tempfile.TemporaryDirectory() as temporary:
            store, client, outbox = self._outbox(
                temporary, [HttpOutcome(200, "success", {"ok": True})]
            )
            self.assertTrue(outbox.enqueue(payload(1)))
            event_file = next(store.outbox_dir.glob("*.json"))
            self.assertNotIn(TOKEN, event_file.read_text(encoding="utf-8"))
            self.assertTrue(outbox.flush_once())
            self.assertEqual(outbox.pending_count(), 0)
            self.assertEqual(client.calls[0][1], TOKEN)
            self.assertIsNotNone(store.load_delivery_state().get("lastSuccessAt"))

    def test_unauthorized_blocks_without_logging_token(self):
        with tempfile.TemporaryDirectory() as temporary:
            store, _, outbox = self._outbox(
                temporary, [HttpOutcome(401, "unauthorized")]
            )
            outbox.enqueue(payload(1))
            outbox.flush_once()
            state = store.load_delivery_state()
            self.assertEqual(state.get("blockedReason"), "unauthorized")
            self.assertNotIn(TOKEN, str(state))
            self.assertFalse(outbox.enqueue(payload(2)))

    def test_server_failure_retries_with_bounded_backoff(self):
        with tempfile.TemporaryDirectory() as temporary:
            store, _, outbox = self._outbox(
                temporary, [HttpOutcome(503, "server_error")]
            )
            outbox.enqueue(payload(1))
            outbox.flush_once()
            self.assertEqual(outbox.pending_count(), 1)
            item = next(store.outbox_dir.glob("*.json")).read_text(encoding="utf-8")
            self.assertIn('"attempt":1', item)
            self.assertNotIn(TOKEN, item)


if __name__ == "__main__":
    unittest.main()
