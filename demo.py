"""
Сценарий экспериментов ЛР4: асинхронная и синхронная репликация каталога.

    python demo.py            оба эксперимента подряд (сервисы уже запущены)
    python demo.py async      только эксперимент 1
    python demo.py sync       только эксперимент 2
    python demo.py --spawn    сам запустит три сервиса, логи пишет в logs/,
                              в конце печатает общий журнал сервисов

Скрипт только отправляет HTTP-запросы и печатает, что видит каждый узел.
Код завершения: 0 — все ожидаемые результаты совпали, 1 — есть расхождения.
"""

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PRODUCT_ID = 1

PRIMARY = "http://127.0.0.1:5001"
REPLICA = "http://127.0.0.1:5002"
ORDERS = "http://127.0.0.1:5003"

failures = []
t0 = None   # момент PUT, от него считаем время


def stamp():
    if t0 is None:
        return "          "
    return "[+%5.2f с]" % (time.perf_counter() - t0)


def say(text=""):
    print("%s %s" % (stamp(), text) if text else "", flush=True)


def check(condition, text):
    mark = "OK  " if condition else "FAIL"
    if not condition:
        failures.append(text)
    say("   %s %s" % (mark, text))


def read(url):
    return requests.get("%s/products/%d" % (url, PRODUCT_ID), timeout=3).json()


def fmt(p):
    return "%s, цена %s, stock %s, v%d" % (p["name"], p["price"], p["stock"], p["version"])


def show_catalogs():
    primary, replica = read(PRIMARY), read(REPLICA)
    say("   Catalog Primary : " + fmt(primary))
    say("   Catalog Replica : " + fmt(replica))
    return primary, replica


def order(source):
    r = requests.post(ORDERS + "/orders",
                      json={"product_id": PRODUCT_ID, "quantity": 1, "catalog_source": source},
                      timeout=5)
    o = r.json()
    if r.status_code != 201:
        say("   Заказ через %s: HTTP %d %s" % (source, r.status_code, o))
        return o
    say("   Заказ #%d (catalog_source=%s): цена %s, stock %s, v%d"
        % (o["id"], source, o["price"], o["stock"], o["version"]))
    return o


def put(changes, mode):
    started = time.perf_counter()
    r = requests.put("%s/products/%d" % (PRIMARY, PRODUCT_ID), params={"mode": mode},
                     json=changes, timeout=10)
    ms = (time.perf_counter() - started) * 1000
    return r, r.json(), ms


def experiment_async(delay):
    global t0
    t0 = None
    print("\n=== Эксперимент 1. Асинхронная репликация (задержка %.0f с) ===" % delay)
    say("Шаг 1. Перед обновлением")
    p1, r1 = show_catalogs()
    o1 = order("replica")
    check(p1["price"] == r1["price"] and p1["version"] == r1["version"],
          "primary и replica совпадают (цена %s, v%d)" % (p1["price"], p1["version"]))
    new_price = 450000 if p1["price"] != 450000 else 400000

    print()
    t0 = time.perf_counter()
    r, body, ms = put({"price": new_price}, "async")
    say("Шаг 2. PUT /products/1 price=%d mode=async -> HTTP %d %s за %.1f мс"
        % (new_price, r.status_code, body.get("status"), ms))
    check(body.get("status") == "SUCCESS", "primary вернул SUCCESS, не дожидаясь реплики")

    say("Шаг 3. Сразу после асинхронного PUT")
    p2, r2 = show_catalogs()
    o2 = order("replica")
    check(p2["price"] == new_price and p2["version"] == p1["version"] + 1,
          "primary уже новая: %s, v%d" % (p2["price"], p2["version"]))
    check(r2["price"] == p1["price"] and r2["version"] == p1["version"],
          "replica ещё старая: %s, v%d -> устаревшее чтение (stale read)"
          % (r2["price"], r2["version"]))
    check(o2.get("price") == p1["price"], "заказ через replica получил СТАРУЮ цену %s" % o2.get("price"))

    wait = delay + 0.5 - (time.perf_counter() - t0)
    say("Шаг 4. Жду %.1f с, пока primary отправит v%d на реплику..." % (wait, p2["version"]))
    time.sleep(max(wait, 0))

    say("Шаг 5. Через %.0f с повторяю чтение и заказ" % delay)
    p3, r3 = show_catalogs()
    o3 = order("replica")
    check(r3["price"] == new_price and r3["version"] == p2["version"],
          "replica догнала primary: %s, v%d" % (r3["price"], r3["version"]))
    check(o3.get("price") == new_price, "заказ через replica получил НОВУЮ цену %s" % o3.get("price"))

    print("\nИтог эксперимента 1:")
    print("  %-26s | %-16s | %-16s | %s" % ("Время", "Catalog Primary", "Catalog Replica", "Order видит"))
    print("  " + "-" * 84)
    rows = [("Перед обновлением", p1, r1, o1), ("Сразу после async PUT", p2, r2, o2),
            ("Через %.0f с" % delay, p3, r3, o3)]
    for title, p, rp, o in rows:
        print("  %-26s | %-16s | %-16s | %s" % (
            title, "%s, v%d" % (p["price"], p["version"]),
            "%s, v%d" % (rp["price"], rp["version"]), o.get("price")))


def experiment_sync():
    global t0
    t0 = None
    print("\n=== Эксперимент 2. Синхронная репликация ===")
    say("Шаг 0. Перед обновлением")
    p0, r0 = show_catalogs()
    new_stock = 5 if p0["stock"] != 5 else 4

    print()
    t0 = time.perf_counter()
    r, body, ms = put({"stock": new_stock}, "sync")
    say("Шаг 1. PUT /products/1 stock=%d mode=sync -> HTTP %d %s за %.1f мс"
        % (new_stock, r.status_code, body.get("status"), ms))
    say("   ACK от реплики в ответе primary: %s" % body.get("ack"))
    check(body.get("status") == "SUCCESS" and (body.get("ack") or {}).get("status") == "ACK",
          "SUCCESS пришёл вместе с ACK реплики")

    say("Шаг 2. Сразу после SUCCESS читаю оба каталога")
    p1, r1 = show_catalogs()
    expected_v = p0["version"] + 1
    check(p1["stock"] == new_stock and p1["version"] == expected_v,
          "primary: stock %s, v%d" % (p1["stock"], p1["version"]))
    check(r1["stock"] == new_stock and r1["version"] == expected_v,
          "replica: stock %s, v%d — без всякого ожидания" % (r1["stock"], r1["version"]))

    say("Шаг 3. Заказ через replica")
    o = order("replica")
    check(o.get("stock") == new_stock and o.get("version") == expected_v,
          "служба заказов получила stock %s и v%s" % (o.get("stock"), o.get("version")))

    print("\nИтог эксперимента 2:")
    print("  %-24s | %s" % ("Узел", "После SUCCESS"))
    print("  " + "-" * 50)
    print("  %-24s | stock %s, version %d" % ("Catalog Primary", p1["stock"], p1["version"]))
    print("  %-24s | stock %s, version %d" % ("Catalog Replica", r1["stock"], r1["version"]))
    print("  %-24s | stock %s, version %s" % ("Order Service", o.get("stock"), o.get("version")))


# ---------------------------------------------------------------- запуск сервисов (--spawn)

def spawn_services(delay):
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    commands = {
        "primary": ["catalog_service.py", "--role", "primary", "--port", "5001",
                    "--replica-url", REPLICA, "--replication-delay", str(delay)],
        "replica": ["catalog_service.py", "--role", "replica", "--port", "5002"],
        "orders": ["orders_service.py", "--port", "5003",
                   "--primary-url", PRIMARY, "--replica-url", REPLICA],
    }
    procs = []
    for name, cmd in commands.items():
        out = open(os.path.join(HERE, "logs", name + ".log"), "w", encoding="utf-8")
        procs.append((subprocess.Popen([sys.executable] + cmd, cwd=HERE, env=env,
                                       stdout=out, stderr=subprocess.STDOUT), out))
    for url in (PRIMARY, REPLICA, ORDERS):
        for _ in range(100):
            try:
                requests.get(url + "/", timeout=1)
                break
            except requests.exceptions.RequestException:
                time.sleep(0.1)
        else:
            raise SystemExit("Сервис %s не запустился, см. logs/" % url)
    return procs


def print_service_logs(since):
    """Общий журнал трёх сервисов, отсортированный по времени."""
    lines = []
    for name in ("primary", "replica", "orders"):
        path = os.path.join(HERE, "logs", name + ".log")
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip()
                if len(line) > 12 and line[2] == ":" and line[8] == ".":
                    lines.append(line)
    lines = [l for l in lines if l[:12] >= since]
    lines.sort(key=lambda l: l[:12])   # sort стабильный: порядок внутри файла сохраняется
    print("\n=== Журнал сервисов (logs/*.log) ===")
    for line in lines:
        print(line)


def main():
    global PRIMARY, REPLICA, ORDERS
    parser = argparse.ArgumentParser(description="Эксперименты ЛР4 с репликацией каталога")
    parser.add_argument("experiment", nargs="?", choices=["async", "sync", "all"], default="all")
    parser.add_argument("--spawn", action="store_true",
                        help="самому запустить три сервиса (логи в logs/)")
    parser.add_argument("--delay", type=float, default=5.0,
                        help="задержка async-репликации; должна совпадать с --replication-delay primary")
    parser.add_argument("--primary-url", default=PRIMARY)
    parser.add_argument("--replica-url", default=REPLICA)
    parser.add_argument("--orders-url", default=ORDERS)
    args = parser.parse_args()
    PRIMARY, REPLICA, ORDERS = (args.primary_url.rstrip("/"), args.replica_url.rstrip("/"),
                                args.orders_url.rstrip("/"))

    procs = spawn_services(args.delay) if args.spawn else []
    try:
        print("Сервисы: primary %s, replica %s, orders %s" % (PRIMARY, REPLICA, ORDERS))
        for url in (PRIMARY, REPLICA, ORDERS):
            print("   GET %s/ -> %s" % (url, requests.get(url + "/", timeout=3).json()))
        experiments = []
        if args.experiment in ("async", "all"):
            experiments.append(lambda: experiment_async(args.delay))
        if args.experiment in ("sync", "all"):
            experiments.append(experiment_sync)
        for run in experiments:
            since = datetime.now().strftime("%H:%M:%S.%f")[:12]
            run()
            if procs:
                time.sleep(0.3)   # дать логам дописаться
                print_service_logs(since)
    except requests.exceptions.ConnectionError as exc:
        raise SystemExit("Не удалось подключиться к сервису: %s\n"
                         "Запустите три сервиса (см. README) или используйте --spawn" % exc)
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
