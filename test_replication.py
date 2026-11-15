"""
Автотесты ЛР4 на настоящих процессах (порты 6001-6003, задержка async 1 с).

    python -m unittest -v test_replication
"""

import os
import subprocess
import sys
import time
import unittest

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PRIMARY = "http://127.0.0.1:6001"
REPLICA = "http://127.0.0.1:6002"
ORDERS = "http://127.0.0.1:6003"
DELAY = 1.0


def start(*args):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.Popen([sys.executable] + list(args), cwd=HERE, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_ready(url):
    for _ in range(100):
        try:
            requests.get(url + "/", timeout=1)
            return
        except requests.exceptions.RequestException:
            time.sleep(0.1)
    raise RuntimeError("не запустился " + url)


def product(url):
    return requests.get(url + "/products/1", timeout=3).json()


def order(source):
    return requests.post(ORDERS + "/orders", timeout=5,
                         json={"product_id": 1, "quantity": 1, "catalog_source": source})


def put(changes, mode):
    return requests.put(PRIMARY + "/products/1", params={"mode": mode}, json=changes, timeout=10)


class ReplicationTest(unittest.TestCase):
    def setUp(self):
        # свежие процессы на каждый тест: начальное состояние v1
        self.procs = [
            start("catalog_service.py", "--role", "primary", "--port", "6001",
                  "--replica-url", REPLICA, "--replication-delay", str(DELAY)),
            start("catalog_service.py", "--role", "replica", "--port", "6002"),
            start("orders_service.py", "--port", "6003",
                  "--primary-url", PRIMARY, "--replica-url", REPLICA),
        ]
        for url in (PRIMARY, REPLICA, ORDERS):
            wait_ready(url)

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()

    def test_initial_state_equal(self):
        expected = {"id": 1, "name": "Ноутбук", "price": 500000, "stock": 10, "version": 1}
        self.assertEqual(product(PRIMARY), expected)
        self.assertEqual(product(REPLICA), expected)

    def test_async_stale_then_converges(self):
        r = put({"price": 450000}, "async")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "SUCCESS")
        self.assertEqual(product(PRIMARY)["version"], 2)
        self.assertEqual(product(REPLICA)["price"], 500000)          # stale read
        self.assertEqual(order("replica").json()["price"], 500000)
        self.assertEqual(order("primary").json()["price"], 450000)
        time.sleep(DELAY + 0.5)
        self.assertEqual(product(REPLICA)["price"], 450000)
        self.assertEqual(product(REPLICA)["version"], 2)
        self.assertEqual(order("replica").json()["price"], 450000)

    def test_sync_ack_before_success(self):
        r = put({"stock": 5}, "sync")
        body = r.json()
        self.assertEqual(body["status"], "SUCCESS")
        self.assertEqual(body["ack"]["status"], "ACK")
        self.assertEqual(body["ack"]["version"], 2)
        # без ожидания: реплика уже обновлена
        self.assertEqual(product(REPLICA)["stock"], 5)
        o = order("replica").json()
        self.assertEqual((o["stock"], o["version"]), (5, 2))

    def test_versions_increment(self):
        put({"price": 1}, "sync")
        put({"price": 2}, "sync")
        r = put({"stock": 3}, "sync")
        self.assertEqual(r.json()["product"]["version"], 4)
        self.assertEqual(product(REPLICA)["version"], 4)

    def test_replica_is_read_only(self):
        r = requests.put(REPLICA + "/products/1", json={"price": 1}, timeout=3)
        self.assertEqual(r.status_code, 403)

    def test_sync_fails_without_replica(self):
        self.procs[1].kill()
        self.procs[1].wait()
        r = put({"price": 300000}, "sync")
        self.assertEqual(r.status_code, 504)
        self.assertEqual(r.json()["status"], "FAILED")

    def test_bad_requests(self):
        self.assertEqual(put({"price": -5}, "sync").status_code, 400)
        self.assertEqual(put({"price": 5}, "fast").status_code, 400)
        self.assertEqual(put({"color": "red"}, "async").status_code, 400)
        self.assertEqual(order("backup").status_code, 400)


if __name__ == "__main__":
    unittest.main()
