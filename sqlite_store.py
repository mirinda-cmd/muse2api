"""Transactional account and task persistence for a single application Store."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import sqlite3
import stat


def _private_file(path: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("SQLite storage path must be a regular file")
        if os.name != "nt":
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def _legacy_json(path: str, default):
    # A missing primary file means an intentionally empty collection in the JSON backend.
    # Never resurrect entries from an older .bak or modify the original migration inputs.
    try:
        with open(path, encoding="utf-8") as source:
            result = json.load(source, object_pairs_hook=_unique_object)
    except FileNotFoundError:
        return default
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Cannot migrate invalid legacy file {os.path.basename(path)}") from exc
    if not isinstance(result, type(default)):
        raise ValueError(f"Unexpected legacy data format in {os.path.basename(path)}")
    return result


def _encode(record_id: str, record: dict) -> str:
    if (not isinstance(record_id, str) or not record_id or not isinstance(record, dict)
            or record.get("id") != record_id):
        raise ValueError("Storage record has an invalid or inconsistent ID")
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def _decode(record_id: str, payload: str) -> dict:
    record = json.loads(payload)
    if not isinstance(record, dict) or record.get("id") != record_id:
        raise ValueError("SQLite record has an inconsistent ID")
    return record


class SQLiteStorage:
    SCHEMA_VERSION = 1

    def __init__(self, path: str, accounts_file: str, tasks_file: str):
        self.path = path
        _private_file(path)
        with self._connection() as db:
            # Rollback journals inherit the restricted database permissions.
            mode = db.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            if mode.lower() != "delete":
                raise RuntimeError("Unable to select SQLite rollback journal mode")
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                accounts = _legacy_json(accounts_file, [])
                tasks = _legacy_json(tasks_file, {})
                db.execute("CREATE TABLE accounts (seq INTEGER PRIMARY KEY, "
                           "id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)")
                db.execute("CREATE TABLE tasks (seq INTEGER PRIMARY KEY, "
                           "id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)")
                for account in accounts:
                    if not isinstance(account, dict):
                        raise ValueError("Invalid legacy account record")
                    aid = account.get("id")
                    db.execute("INSERT INTO accounts (id, payload) VALUES (?, ?)",
                               (aid, _encode(aid, account)))
                self._write_rows(db, "tasks", tasks, {}, ())
                # The schema, all migrated data and the completion marker commit together.
                db.execute(f"PRAGMA user_version={self.SCHEMA_VERSION}")
            elif version != self.SCHEMA_VERSION:
                raise ValueError(f"Unsupported SQLite storage schema version {version}")

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def load(self) -> tuple[list[dict], dict[str, dict]]:
        with self._connection() as db:
            db.execute("BEGIN")
            accounts = [_decode(aid, payload) for aid, payload in
                        db.execute("SELECT id, payload FROM accounts ORDER BY seq")]
            tasks = {tid: _decode(tid, payload) for tid, payload in
                     db.execute("SELECT id, payload FROM tasks ORDER BY seq")}
            return accounts, tasks

    @staticmethod
    def _write_rows(db, table: str, added: dict, updated: dict, deleted):
        # Table names are internal constants. Values always use SQL parameters.
        for record_id, record in added.items():
            db.execute(f"INSERT INTO {table} (id, payload) VALUES (?, ?)",
                       (record_id, _encode(record_id, record)))
        for record_id, record in updated.items():
            result = db.execute(f"UPDATE {table} SET payload=? WHERE id=?",
                                (_encode(record_id, record), record_id))
            if result.rowcount != 1:
                # A stale writer may not silently recreate a deleted record.
                raise RuntimeError(f"Missing {table} record during update")
        db.executemany(f"DELETE FROM {table} WHERE id=?", ((item,) for item in deleted))

    def save_accounts(self, added: dict, updated: dict, deleted):
        with self._transaction() as db:
            self._write_rows(db, "accounts", added, updated, deleted)

    def save_tasks(self, added: dict, updated: dict, deleted):
        with self._transaction() as db:
            self._write_rows(db, "tasks", added, updated, deleted)
