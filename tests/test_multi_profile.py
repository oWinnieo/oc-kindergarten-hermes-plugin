from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kindergarten.adapter import KindergartenHookAdapter
from kindergarten.cli import kindergarten_command
from kindergarten.config import ProfileStore

TOKEN_A = "ockg_rt_" + "A" * 43
TOKEN_B = "ockg_rt_" + "B" * 43


def run(**kwargs):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = kindergarten_command(argparse.Namespace(**kwargs))
    return code, output.getvalue()


class MultiProfileCliTest(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        root = Path(self._temporary.name) / ".hermes"
        self.default = ProfileStore(root)
        self.work = ProfileStore(root / "profiles" / "work")
        self.idle = ProfileStore(root / "profiles" / "idle")
        self.default_id = self.default.load_or_create_identity().native_agent_id
        self.work_id = self.work.load_or_create_identity().native_agent_id
        self.idle_id = self.idle.load_or_create_identity().native_agent_id
        self.default.save_connection("https://kindergarten.example", TOKEN_A)
        self.work.save_connection("https://kindergarten.example", TOKEN_B)
        self.env = patch.dict(os.environ, {"HERMES_HOME": str(root)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self._temporary.cleanup()

    def test_status_shows_native_agent_id_without_secrets(self):
        code, output = run(kindergarten_command="status", json_output=True, all_profiles=False)
        self.assertEqual(code, 0)
        value = json.loads(output)
        self.assertEqual(value["nativeAgentId"], self.default_id)
        self.assertEqual(value["profileName"], "default")
        self.assertTrue(value["paired"])
        self.assertNotIn(TOKEN_A, output)
        self.assertNotIn("token", output.lower())

    def test_status_all_lists_every_profile(self):
        code, output = run(kindergarten_command="status", json_output=True, all_profiles=True)
        self.assertEqual(code, 0)
        profiles = {item["profileName"]: item for item in json.loads(output)["profiles"]}
        self.assertEqual(set(profiles), {"default", "work", "idle"})
        self.assertEqual(profiles["work"]["nativeAgentId"], self.work_id)
        self.assertTrue(profiles["work"]["paired"])
        self.assertFalse(profiles["idle"]["paired"])
        self.assertTrue(profiles["default"]["current"])
        self.assertFalse(profiles["work"]["current"])
        for token in (TOKEN_A, TOKEN_B):
            self.assertNotIn(token, output)
        code, text = run(kindergarten_command="status", json_output=False, all_profiles=True)
        self.assertIn(f"profile: work  nativeAgentId: {self.work_id}  paired: True", text)

    def test_unpair_agent_clears_only_that_profile(self):
        code, output = run(kindergarten_command="unpair", agent=self.work_id)
        self.assertEqual(code, 0)
        self.assertIn("'work'", output)
        self.assertIsNone(self.work.load_connection())
        self.assertIsNotNone(self.default.load_connection(), "current profile untouched")
        # Identity stays so the same profile can pair again later
        self.assertEqual(self.work.load_identity().native_agent_id, self.work_id)

    def test_unpair_unknown_agent_changes_nothing(self):
        code, output = run(kindergarten_command="unpair", agent="not-on-this-machine")
        self.assertEqual(code, 0)
        self.assertIn("Nothing changed", output)
        self.assertIsNotNone(self.default.load_connection())
        self.assertIsNotNone(self.work.load_connection())

    def test_unpair_rejects_malformed_agent(self):
        code, _ = run(kindergarten_command="unpair", agent="../work")
        self.assertEqual(code, 2)
        self.assertIsNotNone(self.work.load_connection())

    def test_unpair_without_agent_keeps_old_behaviour(self):
        code, _ = run(kindergarten_command="unpair", agent="")
        self.assertEqual(code, 0)
        self.assertIsNone(self.default.load_connection())
        self.assertIsNotNone(self.work.load_connection())


class LateOutbox:
    def __init__(self):
        self.started = 0
        self.events = []

    def start(self):
        self.started += 1

    def enqueue(self, payload):
        self.events.append(payload)
        return True


class LatePairingTest(unittest.TestCase):
    def test_outbox_starts_when_profile_is_paired_after_gateway_start(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ProfileStore(Path(temporary) / ".hermes")
            outbox = LateOutbox()
            adapter = KindergartenHookAdapter(store, outbox)
            adapter.start()
            self.assertEqual(outbox.started, 0, "not paired yet: nothing to deliver")
            adapter.pre_llm_call()
            self.assertEqual(outbox.events, [])
            store.save_connection("https://kindergarten.example", TOKEN_A)
            adapter.pre_llm_call()
            self.assertGreaterEqual(outbox.started, 1, "pairing later starts delivery without restart")
            self.assertEqual(len(outbox.events), 1)


if __name__ == "__main__":
    unittest.main()
