"""Offline tests for SQLite migration and incremental storage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import Config  # noqa: E402
from store import Store  # noqa: E402
import store as store_mod  # noqa: E402


class SQLiteStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(base_dir=tmp.name, profile_root=tmp.name, storage_backend="sqlite",
                          max_tasks=0)
        self.cfg.ensure_dirs()
        self.accounts_file = Path(self.cfg.accounts_file)
        self.tasks_file = Path(self.cfg.tasks_file)
        self.db_file = Path(self.cfg.sqlite_file)

    def connect(self):
        return closing(sqlite3.connect(self.db_file))

    def legacy_store(self):
        return Store(replace(self.cfg, storage_backend="json"))

    def test_deployment_config_and_direct_default(self):
        self.assertEqual(Config().storage_backend, "json")
        self.assertEqual(Config(storage_backend=" SQLite ").storage_backend, "sqlite")
        with self.assertRaises(ValueError):
            Config(storage_backend="unknown")
        result = subprocess.run(
            [sys.executable, "-c", "from config import CFG, Config; "
             "print(CFG.storage_backend, Config().storage_backend)"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "MUSE2API_HOME": self.cfg.base_dir,
                 "MUSE2API_STORAGE_BACKEND": "sqlite"},
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(result.stdout.strip(), "sqlite json")

    def test_migration_preserves_records_order_and_legacy_files(self):
        legacy = self.legacy_store()
        first = legacy.add_account({"hatch_sess": "synthetic-one"}, "第一")
        second = legacy.add_account({"hatch_sess": "synthetic-two"}, "hai",
                                    proxy={"server": "http://example.invalid:8080"})
        legacy.mark(first["id"], True, "healthy")
        task = legacy.create_task("image", "ảnh thử")
        legacy.update_task(task["id"], status="completed", result={"images": ["test"]})
        files = (self.accounts_file, Path(self.cfg.accounts_file + ".bak"), self.tasks_file)
        original = {p: p.read_bytes() for p in files}

        db = Store(self.cfg)
        self.assertEqual(db.accounts, legacy.accounts)
        self.assertEqual(db.tasks, legacy.tasks)
        self.assertEqual([a["id"] for a in db.accounts], [first["id"], second["id"]])
        self.assertEqual({p: p.read_bytes() for p in files}, original)

        for a in list(db.accounts):
            self.assertTrue(db.delete_account(a["id"]))
        self.assertEqual(db.clear_tasks(), 1)
        for _ in range(2):
            reopened = Store(self.cfg)
            self.assertEqual(reopened.accounts, [])
            self.assertEqual(reopened.tasks, {})
        self.assertEqual({p: p.read_bytes() for p in files}, original)

    def test_failed_migration_rolls_back_schema_data_and_marker(self):
        legacy = self.legacy_store()
        account = legacy.add_account({"hatch_sess": "synthetic"}, "keep")
        # A task whose key and ID disagree fails after the account INSERT.
        self.tasks_file.write_text('{"bad":{"id":"different"}}', encoding="utf-8")
        before = self.accounts_file.read_bytes()
        with self.assertRaises(ValueError):
            Store(self.cfg)
        with self.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])
        self.assertEqual(self.accounts_file.read_bytes(), before)
        self.assertEqual(json.loads(self.tasks_file.read_text()), {"bad": {"id": "different"}})

        self.tasks_file.write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid legacy file"):
            Store(self.cfg)
        self.assertEqual(self.tasks_file.read_text(), "{broken")
        self.tasks_file.write_text("{}", encoding="utf-8")
        self.assertEqual(Store(self.cfg).accounts[0]["id"], account["id"])

    def test_missing_legacy_primary_does_not_restore_stale_backup(self):
        legacy = self.legacy_store()
        legacy.add_account({"hatch_sess": "synthetic-one"})
        legacy.add_account({"hatch_sess": "synthetic-two"})
        backup = Path(self.cfg.accounts_file + ".bak")
        before = backup.read_bytes()
        self.accounts_file.unlink()
        self.assertEqual(Store(self.cfg).accounts, [])
        self.assertFalse(self.accounts_file.exists())
        self.assertEqual(backup.read_bytes(), before)

    def test_duplicate_id_migration_fails_without_partial_import(self):
        account = {"id": "same", "cookies": {"hatch_sess": "synthetic"}}
        self.accounts_file.write_text(json.dumps([account, account]), encoding="utf-8")
        with self.assertRaises(sqlite3.IntegrityError):
            Store(self.cfg)
        with self.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

    def test_account_batch_is_atomic_and_preserves_live_references(self):
        store = Store(self.cfg)
        one = store.add_account({"hatch_sess": "one"}, "one")
        two = store.add_account({"hatch_sess": "two"}, "two")
        route = {"server": "http://example.invalid:9000"}
        changes = {one["id"]: {"proxy": route}, two["id"]: {"proxy": route}}
        with self.connect() as db, db:
            db.execute("CREATE TRIGGER bad_second BEFORE UPDATE ON accounts "
                       f"WHEN NEW.id='{two['id']}' BEGIN SELECT RAISE(ABORT,'test failure'); END")
        snapshot = [dict(a) for a in store.accounts]
        with self.assertRaises(sqlite3.IntegrityError):
            store.update_proxy_assignments(changes)
        self.assertEqual(store.accounts, snapshot)
        self.assertEqual(Store(self.cfg).accounts, snapshot)
        with self.connect() as db, db:
            db.execute("DROP TRIGGER bad_second")
        self.assertTrue(store.update_proxy_assignments(changes))
        self.assertIs(store.get_account(one["id"]), one)
        self.assertIs(store.get_account(two["id"]), two)
        self.assertEqual(one["proxy"], route)
        self.assertEqual(two["proxy"], route)
        self.assertEqual(Store(self.cfg).accounts, store.accounts)
        self.assertFalse(store.update_proxy_assignments({"missing": {"proxy": route}}))

    def test_writes_only_touch_changed_rows(self):
        store = Store(self.cfg)
        one = store.add_account({"hatch_sess": "one"})
        store.add_account({"hatch_sess": "two"})
        task = store.create_task("image", "one")
        store.create_task("image", "two")
        with self.connect() as db, db:
            db.execute("CREATE TABLE audit (collection TEXT, id TEXT)")
            for table in ("accounts", "tasks"):
                db.execute(f"CREATE TRIGGER audit_{table} AFTER UPDATE ON {table} "
                           f"BEGIN INSERT INTO audit VALUES ('{table}', NEW.id); END")
        self.assertIs(store.update_account(one["id"], label="updated"), one)
        self.assertIs(store.update_task(task["id"], status="completed", result={"ok": True}), task)
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT collection,id FROM audit ORDER BY rowid").fetchall(),
                             [("accounts", one["id"]), ("tasks", task["id"])])
        self.assertFalse(self.accounts_file.exists())
        self.assertFalse(self.tasks_file.exists())

    def test_progress_flushes_other_dirty_tasks_atomically(self):
        store = Store(self.cfg)
        with patch.object(store_mod.time, "monotonic", return_value=100):
            first = store.create_task("image", "one")
            second = store.create_task("image", "two")
        with patch.object(store_mod.time, "monotonic", return_value=101):
            store.update_task(first["id"], progress=1)
        self.assertEqual(first["progress"], 1)
        self.assertNotIn("progress", Store(self.cfg).get_task(first["id"]))
        with patch.object(store_mod.time, "monotonic", return_value=102):
            store.update_task(second["id"], status="processing")
        reopened = Store(self.cfg)
        self.assertEqual(reopened.get_task(first["id"])["progress"], 1)
        self.assertEqual(reopened.get_task(second["id"])["status"], "processing")

    def test_task_limit_and_failed_trim_are_transactional(self):
        store = Store(self.cfg)
        old = store.create_task("image", "old")
        active = store.create_task("image", "active")
        fresh = store.create_task("image", "fresh")
        before = int(time.time()) - 4 * 86400
        store.update_task(old["id"], created_at=before, status="completed")
        store.update_task(active["id"], created_at=before, status="processing")
        store.update_task(fresh["id"], status="completed")
        self.cfg.max_tasks = 3
        with self.connect() as db, db:
            db.execute("CREATE TRIGGER fail_trim BEFORE DELETE ON tasks "
                       "BEGIN SELECT RAISE(ABORT,'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            store.create_task("image", "new")
        self.assertEqual(set(store.tasks), {old["id"], active["id"], fresh["id"]})
        self.assertEqual(Store(self.cfg).tasks, store.tasks)
        with self.connect() as db, db:
            db.execute("DROP TRIGGER fail_trim")
        new = store.create_task("image", "new")
        self.assertEqual(set(store.tasks), {active["id"], fresh["id"], new["id"]})
        self.assertEqual(Store(self.cfg).tasks, store.tasks)
        self.assertTrue(store.delete_task(fresh["id"]))
        self.assertEqual(store.clear_tasks(keep=1), 1)
        self.assertEqual(Store(self.cfg).tasks, store.tasks)

    def test_concurrent_account_and_task_updates_survive_reopen(self):
        store = Store(self.cfg)
        shared = store.add_account({"hatch_sess": "shared"})

        def write(index):
            account = store.add_account({"hatch_sess": f"synthetic-{index}"}, str(index))
            store.mark(account["id"], True)
            store.pick_account(preferred_id=shared["id"], rotate=False)
            task = store.create_task("image", str(index))
            store.update_task(task["id"], status="completed", result={"index": index})
            return account["id"], task["id"]

        with ThreadPoolExecutor(max_workers=8) as workers:
            written = list(workers.map(write, range(20)))
        reopened = Store(self.cfg)
        self.assertEqual(reopened.accounts, store.accounts)
        self.assertEqual(reopened.tasks, store.tasks)
        self.assertEqual(reopened.get_account(shared["id"])["use_count"], 20)
        self.assertEqual(len({aid for aid, _ in written}), 20)
        self.assertEqual(set(reopened.tasks), {tid for _, tid in written})
        self.assertTrue(all(t["status"] == "completed" for t in reopened.tasks.values()))

    def test_stale_update_cannot_resurrect_deleted_records(self):
        store = Store(self.cfg)
        account = store.add_account({"hatch_sess": "synthetic"})
        task = store.create_task("image", "synthetic")
        stale = Store(self.cfg)
        store.delete_account(account["id"])
        store.delete_task(task["id"])
        with self.assertRaises(RuntimeError):
            stale.mark(account["id"], True)
        with self.assertRaises(RuntimeError):
            stale.update_task(task["id"], status="completed")
        reopened = Store(self.cfg)
        self.assertEqual(reopened.accounts, [])
        self.assertEqual(reopened.tasks, {})

    @unittest.skipIf(os.name == "nt", "POSIX permission modes")
    def test_database_and_rollback_journal_are_owner_only(self):
        store = Store(self.cfg)
        account = store.add_account({"hatch_sess": "synthetic"})
        self.assertEqual(self.db_file.stat().st_mode & 0o077, 0)
        with self.connect() as db, db:
            db.execute("UPDATE accounts SET payload=payload || ' ' WHERE id=?", (account["id"],))
            journal = Path(str(self.db_file) + "-journal")
            self.assertTrue(journal.is_file())
            self.assertEqual(journal.stat().st_mode & 0o077, 0)
        self.assertEqual(Store(self.cfg).accounts, store.accounts)


if __name__ == "__main__":
    unittest.main()
