"""Offline regression checks for the persistent proxy inventory."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config
from proxy_pool import ProxyPoolError, ProxyPoolManager


class ProxyInventoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = Config(base_dir=temp.name, profile_root=temp.name)
        self.cfg.ensure_dirs()
        self.pool = ProxyPoolManager(self.cfg)
        self.route = {"server": "socks5h://fixture:synthetic-secret@proxy.example:1080"}

    def add(self):
        return self.pool.add([self.route])[0]["id"]

    def test_deduplication_redaction_and_reopen(self):
        pid = self.add()
        duplicate = self.pool.add([self.route, self.route])
        self.assertEqual([item["id"] for item in duplicate], [pid])
        self.assertEqual(duplicate[0]["status"], "unchecked")
        self.assertNotIn("synthetic-secret", json.dumps(duplicate))
        self.assertEqual(self.pool.get(pid)["proxy"]["password"], "synthetic-secret")
        reopened = ProxyPoolManager(self.cfg)
        self.assertEqual(reopened.list_public(), duplicate)
        self.assertEqual(reopened.route_id(self.route), pid)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(Path(self.pool.path).stat().st_mode), 0o600)

    def test_one_dropped_connection_does_not_quarantine(self):
        pid = self.add()
        with patch("proxy_pool._probe_once", side_effect=[(False, 5, "x"), (True, 9, "")]) as probe:
            self.assertEqual(self.pool.test(pid)["status"], "healthy")
        self.assertEqual(probe.call_count, 2)
        with patch("proxy_pool._probe_once", return_value=(False, 5, "x")) as probe:
            self.assertEqual(self.pool.test(pid)["status"], "quarantined")
        self.assertEqual(probe.call_count, 2)

    def test_dead_proxy_is_retried_within_ten_minutes(self):
        pid = self.add()
        with patch("proxy_pool.time.time", return_value=1000), patch("proxy_pool._probe", return_value=(False, 1, "x")):
            for _ in range(12):
                result = self.pool.test(pid)
        self.assertEqual(result["next_check_at"], 1600)

    def test_quarantine_backoff_recovery_and_disable(self):
        pid = self.add()
        with patch("proxy_pool.time.time", return_value=1000), patch("proxy_pool._probe", return_value=(False, 10, "无法连接代理，或用户名、密码有误")):
            first = self.pool.test(pid)
            second = self.pool.test(pid)
        self.assertEqual((first["status"], first["consecutive_failures"], first["next_check_at"]), ("quarantined", 1, 1030))
        self.assertEqual((second["consecutive_failures"], second["next_check_at"]), (2, 1060))
        self.assertEqual(self.pool.state_for_route(self.route), "quarantined")
        with patch("proxy_pool.time.time", return_value=1060), patch("proxy_pool._probe", return_value=(True, 7, "")):
            recovered = self.pool.sweep_due()[0]
        self.assertEqual((recovered["status"], recovered["consecutive_failures"], recovered["next_check_at"]), ("healthy", 0, 1360))
        self.assertEqual(self.pool.state_for_route(self.route), "healthy")
        self.assertEqual(self.pool.update(pid, enabled=False)["status"], "disabled")
        self.assertEqual(self.pool.state_for_route(self.route), "disabled")
        with self.assertRaises(ProxyPoolError) as error:
            self.pool.test(pid)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.pool.update(pid, enabled=True)["status"], "unchecked")

    def test_no_stale_result_after_concurrent_disable(self):
        pid = self.add()
        started, release = threading.Event(), threading.Event()

        def probe(_):
            started.set()
            if not release.wait(5):
                raise AssertionError("probe did not release")
            return True, 10, ""

        with patch("proxy_pool._probe", side_effect=probe), ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(self.pool.test, pid)
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaises(ProxyPoolError) as running:
                    self.pool.test(pid)
                self.assertEqual(running.exception.status_code, 409)
                self.pool.update(pid, enabled=False)
            finally:
                release.set()
            with self.assertRaises(ProxyPoolError) as changed:
                pending.result(timeout=3)
            self.assertEqual(changed.exception.status_code, 409)
        self.assertEqual(self.pool.state_for_route(self.route), "disabled")
        self.assertFalse(self.pool.list_public()[0]["testing"])

    def test_failed_persistence_does_not_publish_update(self):
        pid = self.add()
        previous = Path(self.pool.path).read_bytes()
        before = self.pool.list_public()
        with patch("proxy_pool._write", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                self.pool.update(pid, enabled=False)
            with patch("proxy_pool._probe", return_value=(True, 1, "")):
                with self.assertRaises(OSError):
                    self.pool.test(pid)
        self.assertEqual(self.pool.list_public(), before)
        self.assertEqual(Path(self.pool.path).read_bytes(), previous)

    def test_corrupt_inventory_is_preserved(self):
        self.add()
        path = Path(self.pool.path)
        corrupted = b'[{"id":"broken","proxy":{"server":"http://proxy.example:80"}}]'
        path.write_bytes(corrupted)
        with self.assertRaises(ProxyPoolError) as error:
            ProxyPoolManager(self.cfg)
        self.assertEqual(error.exception.status_code, 500)
        self.assertEqual(path.read_bytes(), corrupted)

    def test_bounded_sweep_reaches_remaining_unchecked_entries(self):
        self.pool.add([{"server": f"http://proxy.example:{port}"} for port in range(8000, 8040)])
        with patch("proxy_pool.time.time", return_value=1000), patch("proxy_pool._probe", return_value=(False, 1, "offline")):
            self.assertEqual(len(self.pool.sweep_due()), 32)
            self.assertEqual(len(self.pool.sweep_due()), 8)
            self.assertEqual(self.pool.sweep_due(), [])
        self.assertTrue(all(row["status"] == "quarantined" for row in self.pool.list_public()))


if __name__ == "__main__":
    unittest.main()
