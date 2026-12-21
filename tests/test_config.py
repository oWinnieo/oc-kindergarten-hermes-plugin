from __future__ import annotations

import tempfile
import unittest
import shutil
from pathlib import Path

from kindergarten.config import ProfileStore

TOKEN_A = "ockg_rt_" + "A" * 43
TOKEN_B = "ockg_rt_" + "B" * 43


class ProfileStoreTest(unittest.TestCase):
    def test_kirara_uses_an_independent_profile_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".hermes"
            store = ProfileStore(root)
            self.assertEqual(store.profile_dir, root / "kirara")
            self.assertEqual(store.instance_path.parent, root / "kirara")
            self.assertEqual(store.profile_registry_path.parent, root / "kirara")
            store.load_or_create_identity("default")
            self.assertFalse((root / "kindergarten").exists())

    def test_profiles_share_installation_but_not_native_identity_or_credential(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".hermes"
            first = ProfileStore(root / "profiles" / "first")
            second = ProfileStore(root / "profiles" / "second")

            first_identity = first.load_or_create_identity("default")
            second_identity = second.load_or_create_identity("default")
            self.assertEqual(
                first_identity.runtime_instance_id,
                second_identity.runtime_instance_id,
            )
            self.assertNotEqual(
                first_identity.native_agent_id,
                second_identity.native_agent_id,
            )

            first.save_connection("https://kindergarten.example", TOKEN_A)
            second.save_connection("https://kindergarten.example", TOKEN_B)
            self.assertEqual(first.load_connection().token, TOKEN_A)
            self.assertEqual(second.load_connection().token, TOKEN_B)

            first.clear_connection()
            self.assertIsNone(first.load_connection())
            self.assertEqual(second.load_connection().token, TOKEN_B)
            self.assertEqual(first.identity_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(second.connection_path.stat().st_mode & 0o777, 0o600)

    def test_copied_profile_rotates_identity_and_rejects_copied_credential(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".hermes"
            original = ProfileStore(root / "profiles" / "original")
            original_identity = original.load_or_create_identity("original")
            original.save_connection("https://kindergarten.example", TOKEN_A)
            original.outbox_dir.mkdir(mode=0o700, parents=True)
            (original.outbox_dir / "copied-event.json").write_text(
                '{"payload":"old identity"}', encoding="utf-8"
            )

            clone_home = root / "profiles" / "clone"
            shutil.copytree(original.profile_home, clone_home)
            clone = ProfileStore(clone_home)
            clone_identity = clone.load_or_create_identity("clone")

            self.assertEqual(
                original_identity.runtime_instance_id,
                clone_identity.runtime_instance_id,
            )
            self.assertNotEqual(
                original_identity.native_agent_id,
                clone_identity.native_agent_id,
            )
            self.assertIsNone(clone.load_connection())
            self.assertFalse(clone.connection_path.exists())
            self.assertEqual(list(clone.outbox_dir.glob("*.json")), [])
            self.assertEqual(original.load_connection().token, TOKEN_A)


if __name__ == "__main__":
    unittest.main()
