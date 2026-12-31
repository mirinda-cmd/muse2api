"""A damaged data file must never cost the account pool. Offline."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import store as store_mod  # noqa: E402
from config import Config  # noqa: E402
from store import Store  # noqa: E402


class DurabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(base_dir=tmp.name, profile_root=tmp.name)
        self.cfg.ensure_dirs()
        self.accounts = Path(self.cfg.accounts_file)

    def labels(self, store):
        return [a["label"] for a in store.accounts]

    def test_damaged_accounts_come_back_from_the_previous_copy(self):
        store = Store(self.cfg)
        store.add_account({"hatch_sess": "1"}, "one")
        store.add_account({"hatch_sess": "2"}, "two")
        store.mark(store.accounts[0]["id"], True)           # both accounts are now in the .bak too
        for damage in (b"", b'[{"id": "a', b'{"not": "a list"}', b"\xff\xfe\x00"):
            with self.subTest(damage):
                self.accounts.write_bytes(damage)
                again = Store(self.cfg)
                self.assertEqual(self.labels(again), ["one", "two"])
                again.mark(again.accounts[0]["id"], True)
                self.assertEqual(self.labels(Store(self.cfg)), ["one", "two"])
        self.assertIn(b"\xff\xfe\x00", [p.read_bytes() for p in self.accounts.parent.glob("accounts.json.corrupt-*")])

    def test_without_a_copy_the_damaged_file_is_kept(self):
        self.accounts.write_text('[{"id": "a", "cookies": {"hatch_sess": "precious"')
        store = Store(self.cfg)
        self.assertEqual(store.accounts, [])
        store.add_account({"hatch_sess": "2"}, "new")
        kept = next(self.accounts.parent.glob("accounts.json.corrupt-*"))
        self.assertIn("precious", kept.read_text())

    def test_deleted_file_means_an_empty_pool(self):
        store = Store(self.cfg)
        store.add_account({"hatch_sess": "1"}, "one")
        store.add_account({"hatch_sess": "2"}, "two")
        self.accounts.unlink()
        self.assertEqual(Store(self.cfg).accounts, [])

    def test_failed_write_leaves_the_old_file(self):
        store = Store(self.cfg)
        store.add_account({"hatch_sess": "1"}, "one")
        before = self.accounts.read_bytes()
        with patch.object(store_mod.os, "fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            store.add_account({"hatch_sess": "2"}, "two")
        self.assertEqual(self.accounts.read_bytes(), before)
        self.assertEqual([p.name for p in self.accounts.parent.iterdir() if p.name.startswith("tmp")], [])

    def test_secrets_are_readable_by_the_owner_only(self):
        store = Store(self.cfg)
        store.add_account({"hatch_sess": "1"}, "one")
        store.add_account({"hatch_sess": "2"}, "two")
        if os.name != "nt":
            for path in (self.accounts, Path(str(self.accounts) + ".bak")):
                self.assertEqual(path.stat().st_mode & 0o077, 0, path)

    def test_task_limit_only_drops_old_finished_records(self):
        store, day = Store(self.cfg), 86400
        now = int(time.time())
        for name, status, age in (("old1", "completed", 5 * day), ("old2", "failed", 4 * day), ("old3", "completed", 3 * day),
                                  ("stuck", "processing", 9 * day), ("fresh", "completed", 60)):
            store.tasks[name] = {"id": name, "kind": "video", "status": status, "created_at": now - age}
        store.create_task("video", "p")
        self.assertEqual(len(store.tasks), 6)               # default: keep everything
        self.cfg.max_tasks = 4
        store.create_task("video", "p")
        self.assertEqual({n for n in store.tasks if not n.startswith("task_")}, {"stuck", "fresh"})
        self.assertEqual(json.loads(Path(self.cfg.tasks_file).read_text()), store.tasks)


if __name__ == "__main__":
    unittest.main()
