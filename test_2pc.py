import os
import subprocess
import sys
import time
import unittest

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = "http://127.0.0.1:6001"
ORDERS = "http://127.0.0.1:6003"
PAYMENT = "http://127.0.0.1:6004"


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


def product():
    return requests.get(CATALOG + "/products/1", timeout=3).json()


def account():
    return requests.get(PAYMENT + "/accounts/1", timeout=3).json()


def order(quantity, amount):
    return requests.post(ORDERS + "/orders", timeout=10,
                         json={"user_id": 1, "product_id": 1, "quantity": quantity, "amount": amount})


class TwoPhaseCommitTest(unittest.TestCase):
    def setUp(self):
        self.catalog = start("catalog_service.py", "--port", "6001")
        self.payment = start("payment_service.py", "--port", "6004")
        self.orders = start("orders_service.py", "--port", "6003", "--catalog-url", CATALOG,
                            "--payment-url", PAYMENT, "--timeout", "1")
        for url in (CATALOG, PAYMENT, ORDERS):
            wait_ready(url)

    def tearDown(self):
        for p in (self.catalog, self.payment, self.orders):
            if p.poll() is None:
                p.kill()
            p.wait()

    def test_initial_data(self):
        self.assertEqual((product()["stock"], product()["price"]), (10, 10000))
        self.assertEqual(account()["balance"], 50000)

    def test_prepare_reserves_without_changing_final_data(self):
        r = requests.post(CATALOG + "/prepare", timeout=3,
                          json={"transaction_id": "t1", "product_id": 1, "quantity": 2}).json()
        self.assertEqual(r["vote"], "YES")
        r = requests.post(PAYMENT + "/prepare", timeout=3,
                          json={"transaction_id": "t1", "user_id": 1, "amount": 20000}).json()
        self.assertEqual(r["vote"], "YES")
        self.assertEqual((product()["stock"], product()["reserved"]), (10, 2))
        self.assertEqual((account()["balance"], account()["reserved"]), (50000, 20000))

    def test_successful_order_commits(self):
        r = order(2, 20000)
        self.assertEqual(r.status_code, 201)
        o = r.json()
        self.assertEqual(o["transaction_id"], "tx1")
        self.assertEqual((o["votes"]["catalog"]["vote"], o["votes"]["payment"]["vote"]), ("YES", "YES"))
        self.assertEqual((o["decision"], o["status"]), ("COMMIT", "COMMITTED"))
        self.assertEqual((product()["stock"], product()["reserved"]), (8, 0))
        self.assertEqual((account()["balance"], account()["reserved"]), (30000, 0))

    def test_no_stock_aborts_and_releases_payment(self):
        o = order(20, 20000).json()
        self.assertEqual((o["votes"]["catalog"]["vote"], o["votes"]["payment"]["vote"]), ("NO", "YES"))
        self.assertEqual((o["decision"], o["status"]), ("ABORT", "ABORTED"))
        self.assertEqual((product()["stock"], product()["reserved"]), (10, 0))
        self.assertEqual((account()["balance"], account()["reserved"]), (50000, 0))

    def test_no_money_aborts_and_releases_catalog(self):
        o = order(2, 60000).json()
        self.assertEqual((o["votes"]["catalog"]["vote"], o["votes"]["payment"]["vote"]), ("YES", "NO"))
        self.assertEqual(o["decision"], "ABORT")
        self.assertEqual((product()["stock"], product()["reserved"]), (10, 0))
        self.assertEqual((account()["balance"], account()["reserved"]), (50000, 0))

    def test_participant_down_counts_as_no(self):
        self.payment.kill()
        self.payment.wait()
        o = order(2, 20000).json()
        self.assertEqual(o["votes"]["payment"]["vote"], "NO")
        self.assertEqual(o["decision"], "ABORT")
        self.assertEqual((product()["stock"], product()["reserved"]), (10, 0))

    def test_commit_is_applied_once(self):
        body = {"transaction_id": "t9", "product_id": 1, "quantity": 3}
        requests.post(CATALOG + "/prepare", json=body, timeout=3)
        requests.post(CATALOG + "/commit", json={"transaction_id": "t9"}, timeout=3)
        r = requests.post(CATALOG + "/commit", json={"transaction_id": "t9"}, timeout=3).json()
        self.assertEqual(r["status"], "ACK")
        self.assertEqual(product()["stock"], 7)
        r = requests.post(CATALOG + "/abort", json={"transaction_id": "t9"}, timeout=3)
        self.assertEqual(r.status_code, 409)

    def test_bad_requests(self):
        self.assertEqual(order(0, 20000).status_code, 400)
        self.assertEqual(order(2, -1).status_code, 400)
        r = requests.post(CATALOG + "/prepare", json={"product_id": 1, "quantity": 1}, timeout=3)
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
