import os
import subprocess
import sys
import tempfile
import time
import unittest

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PRIMARY = "http://127.0.0.1:6001"
REPLICA = "http://127.0.0.1:6002"
ORDERS = "http://127.0.0.1:6003"


def start(*args):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.Popen([sys.executable] + list(args), cwd=HERE, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_ready(url):
    for _ in range(100):
        try:
            requests.get(url + "/health", timeout=1)
            return
        except requests.exceptions.RequestException:
            time.sleep(0.1)
    raise RuntimeError("не запустился " + url)


def order():
    return requests.post(ORDERS + "/orders", json={"product_id": 1, "quantity": 1}, timeout=10)


class FailoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_file = os.path.join(self.tmp.name, "primary.json")
        self.replica = start("catalog_service.py", "--role", "replica", "--port", "6002")
        self.primary = self.start_primary()
        self.orders = start("orders_service.py", "--port", "6003", "--timeout", "1",
                            "--primary-url", PRIMARY, "--replica-url", REPLICA)
        for url in (REPLICA, PRIMARY, ORDERS):
            wait_ready(url)

    def start_primary(self):
        return start("catalog_service.py", "--role", "primary", "--port", "6001",
                     "--replica-url", REPLICA, "--replication-delay", "5",
                     "--data-file", self.data_file)

    def kill_primary(self):
        self.primary.kill()
        self.primary.wait()

    def tearDown(self):
        for p in (self.primary, self.replica, self.orders):
            if p.poll() is None:
                p.kill()
            p.wait()
        self.tmp.cleanup()

    def test_health_endpoints(self):
        for url, role in ((PRIMARY, "primary"), (REPLICA, "replica")):
            body = requests.get(url + "/health", timeout=2).json()
            self.assertEqual((body["status"], body["role"]), ("ok", role))

    def test_normal_reads_primary(self):
        r = order()
        self.assertEqual(r.status_code, 201)
        o = r.json()
        self.assertEqual((o["order_id"], o["catalog_source"], o["catalog_version"]), (101, "primary", 1))
        self.assertFalse(o["fallback"])

    def test_primary_down_falls_back_to_replica(self):
        self.kill_primary()
        o = order().json()
        self.assertEqual(o["catalog_source"], "replica")
        self.assertTrue(o["fallback"])
        self.assertIsNotNone(o["primary_error"])
        self.assertLess(o["elapsed_ms"], 2500)

    def test_recovery_returns_to_primary_with_saved_version(self):
        requests.put(PRIMARY + "/products/1?mode=sync", json={"price": 450000}, timeout=5)
        self.kill_primary()
        self.assertEqual(order().json()["catalog_source"], "replica")
        self.primary = self.start_primary()
        wait_ready(PRIMARY)
        o = order().json()
        self.assertEqual((o["catalog_source"], o["catalog_version"], o["price"]), ("primary", 2, 450000))

    def test_slow_primary_false_suspicion(self):
        requests.post(PRIMARY + "/admin/delay", json={"seconds": 3}, timeout=2)
        o = order().json()
        self.assertEqual(o["catalog_source"], "replica")
        self.assertEqual(o["primary_error"]["kind"], "read_timeout")
        body = requests.get(PRIMARY + "/health", timeout=5).json()
        self.assertEqual(body["status"], "ok")

    def test_stale_replica_after_primary_stop(self):
        requests.put(PRIMARY + "/products/1?mode=sync", json={"price": 450000}, timeout=5)
        requests.put(PRIMARY + "/products/1?mode=async", json={"price": 400000}, timeout=5)
        self.kill_primary()
        o = order().json()
        self.assertEqual((o["catalog_source"], o["price"], o["catalog_version"]), ("replica", 450000, 2))

    def test_both_down_503(self):
        self.kill_primary()
        self.replica.kill()
        self.replica.wait()
        self.assertEqual(order().status_code, 503)

    def test_replica_is_read_only(self):
        r = requests.put(REPLICA + "/products/1", json={"price": 1}, timeout=3)
        self.assertEqual(r.status_code, 403)


if __name__ == "__main__":
    unittest.main()
