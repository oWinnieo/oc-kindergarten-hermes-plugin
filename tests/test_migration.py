from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kindergarten.adapter import KindergartenHookAdapter
from kindergarten.cli import kindergarten_command
from kindergarten.config import ProfileStore
from kindergarten.migration import migrate_profile

OLD_TOKEN = "ockg_rt_" + "L" * 43
NEW_TOKEN = "ockg_rt_" + "N" * 43
OLD_RUNTIME = "11111111-2222-4333-8444-555555555555"
OLD_AGENT = "66666666-7777-4888-9999-000000000000"


def write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    os.chmod(path, 0o600)


def legacy_profile(home: Path, share_replies: bool = False, preview: bool = True) -> None:
    installation = home.parent.parent if home.parent.name == "profiles" else home
    write(installation / "kindergarten" / "instance.json",
          {"schemaVersion": 1, "runtimeInstanceId": OLD_RUNTIME})
    write(home / "kindergarten" / "identity.json",
          {"schemaVersion": 1, "nativeAgentId": OLD_AGENT, "profileLabel": "coder"})
    write(home / "kindergarten" / "connection.json", {
        "schemaVersion": 1,
        "endpoint": "https://kindergarten.example",
        "token": OLD_TOKEN,
        "pairedAt": "2026-12-07T00:00:00Z",
        "shareReplies": share_replies,
        "runtimeInstanceId": OLD_RUNTIME,
        "nativeAgentId": OLD_AGENT,
    })
    write(installation / "kindergarten" / "profiles.json", {
        "schemaVersion": 1,
        "profiles": {OLD_AGENT: str((home / "kindergarten" / "identity.json").resolve())},
    })
    data = {"messageContent": "old private reply"} if preview else {}
    write(home / "kindergarten" / "outbox" / "0001-event.json", {
        "schemaVersion": 1, "attempt": 0, "nextAttemptAt": 0,
        "payload": {"bridgeEventId": "e1", "hook": "post_llm_call", "data": data},
    })


def run(namespace: argparse.Namespace) -> tuple[int, str]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        result = kindergarten_command(namespace)
    return result, output.getvalue()


class MigrationTest(unittest.TestCase):
    def test_copies_old_pairing_when_new_location_is_empty(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            legacy_profile(home, share_replies=True)
            store = ProfileStore(home)
            result = migrate_profile(store)
            self.assertEqual(result["status"], "migrated")
            self.assertEqual(result["nativeAgentId"], OLD_AGENT)
            self.assertNotIn(OLD_TOKEN, json.dumps(result))
            connection = store.load_connection()
            self.assertIsNotNone(connection)
            self.assertEqual(connection.token, OLD_TOKEN)
            self.assertEqual(connection.endpoint, "https://kindergarten.example")
            self.assertTrue(connection.share_replies)
            identity = store.load_identity()
            self.assertEqual(identity.runtime_instance_id, OLD_RUNTIME)
            self.assertEqual(identity.native_agent_id, OLD_AGENT)
            self.assertEqual(identity.profile_label, "coder")
            self.assertEqual(store.registered_profile_homes(), {OLD_AGENT: home.resolve()})
            # Re-reading the identity on start keeps the migrated values.
            self.assertEqual(store.load_or_create_identity(), identity)
            for path in (store.connection_path, store.identity_path, store.instance_path):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
            self.assertEqual(stat.S_IMODE(store.profile_dir.stat().st_mode), 0o700)
            self.assertFalse(store.outbox_dir.exists())
            old_item = (home / "kindergarten" / "outbox" / "0001-event.json").read_text()
            self.assertNotIn("old private reply", old_item)
            self.assertEqual(result["legacyPreviewsScrubbed"], 1)
            # The old files stay in place for a rollback.
            self.assertTrue((home / "kindergarten" / "connection.json").exists())

    def test_keeps_old_runtime_id_when_new_installation_id_differs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".hermes"
            home = root / "profiles" / "coder"
            legacy_profile(home)
            fresh = ProfileStore(root / "profiles" / "writer")
            fresh.load_or_create_identity("writer")
            fresh.save_connection("https://kindergarten.example", NEW_TOKEN)
            store = ProfileStore(home)
            store.load_or_create_identity()  # 0.2.0-beta.x already created an identity
            self.assertEqual(migrate_profile(store)["status"], "migrated")
            self.assertEqual(store.load_identity().runtime_instance_id, OLD_RUNTIME)
            self.assertEqual(store.load_identity().native_agent_id, OLD_AGENT)
            self.assertIsNotNone(store.load_connection())
            self.assertIsNotNone(fresh.load_connection())
            self.assertEqual(
                set(store.registered_profile_homes()),
                {OLD_AGENT, fresh.load_identity().native_agent_id},
            )

    def test_never_overwrites_an_existing_new_pairing(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            legacy_profile(home)
            store = ProfileStore(home)
            store.load_or_create_identity("default")
            store.save_connection("https://kindergarten.example", NEW_TOKEN)
            before = store.connection_path.read_text()
            result = migrate_profile(store)
            self.assertEqual(result["status"], "already_paired")
            self.assertEqual(store.connection_path.read_text(), before)
            self.assertEqual(store.load_connection().token, NEW_TOKEN)

    def test_runs_once_so_a_later_unpair_sticks(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            legacy_profile(home)
            store = ProfileStore(home)
            self.assertEqual(migrate_profile(store)["status"], "migrated")
            store.clear_connection()
            self.assertEqual(migrate_profile(store)["status"], "migrated_earlier")
            self.assertIsNone(store.load_connection())
            self.assertEqual(migrate_profile(store, force=True)["status"], "migrated")

    def test_incomplete_old_pairing_is_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            legacy_profile(home)
            (home / "kindergarten" / "connection.json").unlink()  # old unpair
            store = ProfileStore(home)
            self.assertEqual(migrate_profile(store)["status"], "no_legacy_pairing")
            self.assertFalse(store.connection_path.exists())

    def test_adapter_start_migrates_and_cli_output_has_no_secret(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            legacy_profile(home)
            plugin_dir = home / "plugins" / "oc-kindergarten"
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "plugin.yaml").write_text(
                "name: oc-kindergarten\nversion: 0.1.0-beta.2\n"
            )
            store = ProfileStore(home)
            adapter = KindergartenHookAdapter(store)
            adapter.outbox.start = lambda: None
            with self.assertLogs("kirara", level="WARNING") as logs:
                adapter.start()
            self.assertIsNotNone(store.load_connection())
            self.assertNotIn(OLD_TOKEN, "\n".join(logs.output))
            with patch.dict(os.environ, {"HERMES_HOME": str(home)}):
                for namespace in (
                    argparse.Namespace(kindergarten_command="migrate", dry_run=True,
                                       all_profiles=True, force=False, json_output=False),
                    argparse.Namespace(kindergarten_command="migrate", dry_run=False,
                                       all_profiles=False, force=False, json_output=True),
                    argparse.Namespace(kindergarten_command="status", json_output=True),
                    argparse.Namespace(kindergarten_command="doctor", json_output=False),
                ):
                    _, output = run(namespace)
                    self.assertNotIn(OLD_TOKEN, output)
                    self.assertNotIn("ockg_rt_", output)
                _, output = run(argparse.Namespace(kindergarten_command="status", json_output=True))
                status = json.loads(output)
                self.assertTrue(status["paired"])
                self.assertEqual(status["nativeAgentId"], OLD_AGENT)
                self.assertEqual(status["legacyMigration"], "migrated_earlier")
                self.assertIn(status["legacyPlugin"], {"unknown", "enabled"})

    def test_retired_hosts_are_rewritten_and_others_untouched(self):
        from kindergarten.config import rewrite_legacy_host

        cases = {
            "https://kindergarten-dev.rococo.dev": "https://dev.kirara.ing",
            "https://kindergarten-dev.rococo.dev/base/x?q=1":
                "https://dev.kirara.ing/base/x?q=1",
            "https://kindergarten.rococo.dev:443/api": "https://kirara.ing:443/api",
            "https://KINDERGARTEN.rococo.dev": "https://kirara.ing",
            "https://kirara.ing": "https://kirara.ing",
            "https://other.rococo.dev": "https://other.rococo.dev",
            "https://kindergarten.rococo.dev.evil.example":
                "https://kindergarten.rococo.dev.evil.example",
            "https://evil.example/kindergarten.rococo.dev":
                "https://evil.example/kindergarten.rococo.dev",
        }
        for before, after in cases.items():
            self.assertEqual(rewrite_legacy_host(before)[0], after, before)
        for old_host, new_host in (
            ("kindergarten-dev.rococo.dev", "dev.kirara.ing"),
            ("kindergarten.rococo.dev", "kirara.ing"),
        ):
            with tempfile.TemporaryDirectory() as temporary:
                home = Path(temporary) / ".hermes"
                legacy_profile(home)
                path = home / "kindergarten" / "connection.json"
                value = json.loads(path.read_text())
                value["endpoint"] = f"https://{old_host}"
                write(path, value)
                store = ProfileStore(home)
                result = migrate_profile(store)
                self.assertEqual(result["endpointRewrite"], f"{old_host} -> {new_host}")
                self.assertEqual(store.load_connection().endpoint, f"https://{new_host}")
                self.assertIn(new_host, store.connection_path.read_text())
                # An already-stored new connection is rewritten when loaded.
                raw = json.loads(store.connection_path.read_text())
                raw["endpoint"] = f"https://{old_host}"
                write(store.connection_path, raw)
                self.assertEqual(store.load_connection().endpoint, f"https://{new_host}")
                self.assertEqual(store.endpoint_rewrite(), f"{old_host} -> {new_host}")

    def test_legacy_plugin_state_reads_config(self):
        from kindergarten.migration import legacy_plugin_state

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            self.assertEqual(legacy_plugin_state(home), "absent")
            plugin_dir = home / "plugins" / "oc-kindergarten"
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "plugin.yaml").write_text("name: oc-kindergarten\n")
            try:
                import yaml  # noqa: F401
            except ImportError:
                self.assertEqual(legacy_plugin_state(home), "unknown")
                return
            (home / "config.yaml").write_text("plugins:\n  enabled: [oc-kindergarten, kirara]\n")
            self.assertEqual(legacy_plugin_state(home), "enabled")
            (home / "config.yaml").write_text(
                "plugins:\n  enabled: [kirara]\n  disabled: [oc-kindergarten]\n"
            )
            self.assertEqual(legacy_plugin_state(home), "disabled")


if __name__ == "__main__":
    unittest.main()


class ReviewFollowUpTest(unittest.TestCase):
    def test_local_unpair_is_not_undone_when_new_pairing_existed(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            legacy_profile(home)
            store = ProfileStore(home)
            store.load_or_create_identity("default")
            store.save_connection("https://kindergarten.example", NEW_TOKEN)
            fresh_identity = store.load_identity()
            self.assertEqual(migrate_profile(store)["status"], "already_paired")
            with patch.dict(os.environ, {"HERMES_HOME": str(home)}):
                code, _ = run(argparse.Namespace(kindergarten_command="unpair", agent=""))
            self.assertEqual(code, 0)
            result = migrate_profile(store)
            self.assertEqual(result["status"], "skipped_earlier")
            self.assertIsNone(store.load_connection())
            self.assertEqual(store.load_identity(), fresh_identity)
            # Only an explicit --force brings the old pairing back.
            self.assertEqual(migrate_profile(store, force=True)["status"], "migrated")
            self.assertEqual(store.load_connection().token, OLD_TOKEN)

    def test_unpair_after_migration_is_not_undone(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            legacy_profile(home)
            store = ProfileStore(home)
            self.assertEqual(migrate_profile(store)["status"], "migrated")
            with patch.dict(os.environ, {"HERMES_HOME": str(home)}):
                run(argparse.Namespace(kindergarten_command="unpair", agent=""))
            self.assertEqual(migrate_profile(store)["status"], "migrated_earlier")
            self.assertIsNone(store.load_connection())

    def test_copied_profile_cannot_take_over_another_profiles_pairing(self):
        import shutil

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".hermes"
            original = root / "profiles" / "original"
            copy = root / "profiles" / "copy"
            legacy_profile(original)
            shutil.copytree(original / "kindergarten", copy / "kindergarten")
            copied = ProfileStore(copy)
            self.assertEqual(migrate_profile(copied)["status"], "conflict")
            self.assertIsNone(copied.load_connection())
            owner = ProfileStore(original)
            self.assertEqual(migrate_profile(owner)["status"], "migrated")
            self.assertEqual(owner.load_connection().token, OLD_TOKEN)

    def test_old_registry_without_entry_still_migrates(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".hermes"
            legacy_profile(home)
            (home / "kindergarten" / "profiles.json").unlink()
            self.assertEqual(migrate_profile(ProfileStore(home))["status"], "migrated")

    def test_userinfo_urls_are_not_rewritten(self):
        from kindergarten.config import rewrite_legacy_host

        for url in (
            "https://kindergarten.rococo.dev:1@evil.example/api",
            "https://kindergarten-dev.rococo.dev@evil.example",
        ):
            self.assertEqual(rewrite_legacy_host(url), (url, None, None))

    def test_registry_writes_from_many_profiles_are_not_lost(self):
        import threading

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".hermes"
            stores = [ProfileStore(root / "profiles" / f"p{i}") for i in range(8)]
            threads = [
                threading.Thread(target=store.load_or_create_identity) for store in stores
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            registered = stores[0].registered_profile_homes()
            self.assertEqual(len(registered), 8)
