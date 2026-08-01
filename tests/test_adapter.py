from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from kindergarten.adapter import KindergartenHookAdapter, safe_hook
from kindergarten.config import ProfileStore

TOKEN = "ockg_rt_" + "A" * 43


class CaptureOutbox:
    def __init__(self):
        self.events = []

    def start(self):
        return None

    def enqueue(self, payload):
        self.events.append(payload)
        return True


class AdapterPrivacyTest(unittest.TestCase):
    def test_hooks_emit_only_whitelisted_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ProfileStore(Path(temporary) / ".hermes")
            store.load_or_create_identity("default")
            store.save_connection("https://kindergarten.example", TOKEN)
            outbox = CaptureOutbox()
            adapter = KindergartenHookAdapter(store, outbox)

            adapter.pre_llm_call(
                user_message="private prompt",
                conversation_history=[{"content": "private history"}],
                session_id="private-session",
            )
            adapter.pre_tool_call(
                tool_name="terminal",
                args={"command": "private command"},
                task_id="private-task",
            )
            adapter.post_tool_call(
                tool_name="terminal",
                args={"command": "private command"},
                result=json.dumps({"exit_code": 1, "stdout": "private result"}),
                duration_ms=12,
            )
            adapter.post_llm_call(assistant_response="private reply")

            serialized = json.dumps(outbox.events)
            for secret in (
                "private prompt",
                "private history",
                "private-session",
                "private command",
                "private-task",
                "private result",
                "private reply",
                TOKEN,
            ):
                self.assertNotIn(secret, serialized)
            self.assertEqual(outbox.events[2]["data"]["success"], False)
            self.assertEqual(outbox.events[2]["data"]["failureCode"], "tool_failed")
            self.assertEqual(outbox.events[3]["data"], {})

            store.save_connection(
                "https://kindergarten.example", TOKEN, share_replies=True
            )
            adapter.post_llm_call(assistant_response="  可分享\x00  " + "好" * 300)
            content = outbox.events[-1]["data"]["messageContent"]
            self.assertEqual(len(content), 280)
            self.assertNotIn("\x00", content)

    def test_safe_hook_never_breaks_hermes(self):
        def failure(**kwargs):
            raise RuntimeError("private exception")

        self.assertIsNone(safe_hook(failure)(secret="private"))


if __name__ == "__main__":
    unittest.main()
