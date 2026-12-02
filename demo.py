import argparse
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")

CATALOG = "http://127.0.0.1:5001"
ORDERS = "http://127.0.0.1:5003"
PAYMENT = "http://127.0.0.1:5004"

journal = []
failures = []
results = []


def now():
    return datetime.now().strftime("%H:%M:%S.%f")[:12]


def say(text=""):
    line = "%s [DEMO] %s" % (now(), text)
    journal.append(line)
    print(line, flush=True)


def header(text):
    print(flush=True)
    say("=" * 3 + " " + text + " " + "=" * 3)


def check(condition, text):
    if not condition:
        failures.append(text)
    say("   %s %s" % ("OK  " if condition else "FAIL", text))


def state():
    p = requests.get(CATALOG + "/products/1", timeout=3).json()
    a = requests.get(PAYMENT + "/accounts/1", timeout=3).json()
    return p, a


def show(title, p, a):
    say("   %s: catalog stock=%d reserved=%d | payment balance=%s reserved=%s"
        % (title, p["stock"], p["reserved"], a["balance"], a["reserved"]))


def wait_for_votes(order_holder, stop):
    while not stop.is_set():
        try:
            listing = requests.get(ORDERS + "/orders", timeout=2).json()
        except requests.exceptions.RequestException:
            listing = []
        if listing and listing[-1]["votes"] and listing[-1]["decision"] is None:
            order_holder.append(listing[-1])
            return
        time.sleep(0.05)


def run_scenario(number, title, quantity, amount, expect):
    header("Сценарий %d. %s: product=1, quantity=%d, amount=%d" % (number, title, quantity, amount))
    p0, a0 = state()
    show("до заказа", p0, a0)

    response = {}

    def send():
        r = requests.post(ORDERS + "/orders", timeout=30,
                          json={"user_id": 1, "product_id": 1, "quantity": quantity, "amount": amount})
        response["code"] = r.status_code
        response["body"] = r.json()

    worker = threading.Thread(target=send)
    worker.start()

    mid_order = []
    stop = threading.Event()
    waiter = threading.Thread(target=wait_for_votes, args=(mid_order, stop))
    waiter.start()
    waiter.join(timeout=10)
    stop.set()
    mid = None
    if mid_order:
        o = mid_order[0]
        say("   после PREPARE, до решения: заказ %d, %s, статус %s, голоса catalog=%s, payment=%s"
            % (o["order_id"], o["transaction_id"], o["status"],
               o["votes"]["catalog"]["vote"], o["votes"]["payment"]["vote"]))
        mid = state()
        show("между фазами", *mid)

    worker.join()
    o = response["body"]
    tx = o["transaction_id"]
    say("   ответ Order: HTTP %d, %s, решение %s, статус %s"
        % (response["code"], tx, o["decision"], o["status"]))
    for name in ("catalog", "payment"):
        v = o["votes"][name]
        say("      %s: голос %s%s, ответ на %s: %s"
            % (name, v["vote"], " (%s)" % v["reason"] if v.get("reason") else "",
               o["decision"], o["acks"][name]["status"]))
    p1, a1 = state()
    show("после решения", p1, a1)

    votes = (o["votes"]["catalog"]["vote"], o["votes"]["payment"]["vote"])
    check(votes == expect["votes"], "голоса catalog=%s, payment=%s" % votes)
    check(o["decision"] == expect["decision"] and o["status"] == expect["status"],
          "координатор выбрал %s, заказ %s" % (o["decision"], o["status"]))
    if mid:
        pm, am = mid
        check(pm["stock"] == p0["stock"] and am["balance"] == a0["balance"],
              "во время PREPARE stock и balance не изменились (%d, %s)" % (pm["stock"], am["balance"]))
    check(p1["stock"] == p0["stock"] - expect["stock_delta"]
          and a1["balance"] == a0["balance"] - expect["balance_delta"],
          "после решения stock %d -> %d, balance %s -> %s"
          % (p0["stock"], p1["stock"], a0["balance"], a1["balance"]))
    check(p1["reserved"] == 0 and a1["reserved"] == 0, "резервов не осталось")

    results.append({
        "title": title, "tx": tx, "catalog": votes[0], "payment": votes[1],
        "decision": o["decision"], "status": o["status"],
        "mid": "stock %d/res %d, bal %s/res %s" % (mid[0]["stock"], mid[0]["reserved"],
                                                    mid[1]["balance"], mid[1]["reserved"]) if mid else "-",
        "stock": "%d -> %d" % (p0["stock"], p1["stock"]),
        "balance": "%s -> %s" % (a0["balance"], a1["balance"]),
    })


def print_table():
    print()
    print("Итоговая таблица:")
    row = "  %-18s | %-4s | %-7s | %-7s | %-6s | %-9s | %-36s | %-8s | %s"
    print(row % ("Сценарий", "tx", "Catalog", "Payment", "Order", "Статус",
                 "Между фазами (резервы)", "stock", "balance"))
    print("  " + "-" * 132)
    for r in results:
        print(row % (r["title"], r["tx"], r["catalog"], r["payment"], r["decision"], r["status"],
                     r["mid"], r["stock"], r["balance"]))


def print_journal():
    lines = list(journal)
    for name in ("catalog", "payment", "orders"):
        with open(os.path.join(LOG_DIR, name + ".log"), encoding="utf-8") as f:
            for line in f:
                line = line.rstrip()
                if len(line) > 12 and line[2] == ":" and line[8] == ".":
                    lines.append(line)
    lines.sort(key=lambda l: l[:12])
    print()
    print("Сводный журнал (DEMO + logs/catalog.log, payment.log, orders.log):")
    for line in lines:
        print(line)


def spawn(delay):
    os.makedirs(LOG_DIR, exist_ok=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    commands = {
        "catalog": ["catalog_service.py", "--port", "5001"],
        "payment": ["payment_service.py", "--port", "5004"],
        "orders": ["orders_service.py", "--port", "5003", "--catalog-url", CATALOG,
                   "--payment-url", PAYMENT, "--decision-delay", str(delay)],
    }
    procs = []
    for name, cmd in commands.items():
        out = open(os.path.join(LOG_DIR, name + ".log"), "w", encoding="utf-8")
        procs.append((subprocess.Popen([sys.executable] + cmd, cwd=HERE, env=env,
                                       stdout=out, stderr=subprocess.STDOUT), out))
    for url in (CATALOG, PAYMENT, ORDERS):
        for _ in range(100):
            try:
                requests.get(url + "/health", timeout=1)
                break
            except requests.exceptions.RequestException:
                time.sleep(0.1)
        else:
            raise SystemExit("Сервис %s не запустился, см. logs/" % url)
    return procs


def main():
    global CATALOG, ORDERS, PAYMENT
    parser = argparse.ArgumentParser(description="Три сценария ЛР6: двухфазная фиксация заказа")
    parser.add_argument("--spawn", action="store_true", help="самому запустить три сервиса")
    parser.add_argument("--decision-delay", type=float, default=1.5,
                        help="пауза координатора между фазами при --spawn, с")
    parser.add_argument("--catalog-url", default=CATALOG)
    parser.add_argument("--orders-url", default=ORDERS)
    parser.add_argument("--payment-url", default=PAYMENT)
    args = parser.parse_args()
    CATALOG, ORDERS, PAYMENT = (args.catalog_url.rstrip("/"), args.orders_url.rstrip("/"),
                                args.payment_url.rstrip("/"))

    procs = spawn(args.decision_delay) if args.spawn else []
    try:
        header("Три сервиса")
        for url in (CATALOG, ORDERS, PAYMENT):
            h = requests.get(url + "/health", timeout=3).json()
            say("   %s/health -> %s, роль %s" % (url, h["status"], h["role"]))
        if not requests.get(ORDERS + "/health", timeout=3).json().get("decision_delay"):
            say("   у Order нет паузы между фазами (--decision-delay), состояние между фазами не покажу")

        run_scenario(1, "Успешный заказ", 2, 20000,
                     {"votes": ("YES", "YES"), "decision": "COMMIT", "status": "COMMITTED",
                      "stock_delta": 2, "balance_delta": 20000})
        run_scenario(2, "Нет товара", 20, 20000,
                     {"votes": ("NO", "YES"), "decision": "ABORT", "status": "ABORTED",
                      "stock_delta": 0, "balance_delta": 0})
        run_scenario(3, "Нет денег", 2, 60000,
                     {"votes": ("YES", "NO"), "decision": "ABORT", "status": "ABORTED",
                      "stock_delta": 0, "balance_delta": 0})
        time.sleep(0.3)
        print_table()
        if procs:
            print_journal()
    except requests.exceptions.ConnectionError as exc:
        raise SystemExit("Нет связи с сервисом: %s\nЗапустите три сервиса (README) или используйте --spawn" % exc)
    finally:
        for proc, out in procs:
            proc.kill()
            proc.wait()
            out.close()

    print()
    if failures:
        print("Расхождения с ожидаемым результатом: %d" % len(failures))
        for text in failures:
            print("  - " + text)
        sys.exit(1)
    print("Все ожидаемые результаты подтверждены.")


if __name__ == "__main__":
    main()
