import argparse
import os
import subprocess
import sys
import time
from datetime import datetime

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
DATA_DIR = os.path.join(HERE, "data")
PRODUCT_ID = 1

PRIMARY = "http://127.0.0.1:5001"
REPLICA = "http://127.0.0.1:5002"
ORDERS = "http://127.0.0.1:5003"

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


def health(url, timeout=1.0):
    started = time.perf_counter()
    try:
        body = requests.get(url + "/health", timeout=timeout).json()
    except requests.exceptions.ConnectTimeout:
        return None, "нет соединения за %.1f с" % timeout
    except requests.exceptions.ReadTimeout:
        return None, "нет ответа за %.1f с" % timeout
    except requests.exceptions.ConnectionError:
        return None, "соединение отклонено"
    ms = (time.perf_counter() - started) * 1000
    return body, "ok, versions=%s, ответ за %.0f мс" % (body.get("versions"), ms)


def show_health():
    for name, url in (("primary", PRIMARY), ("replica", REPLICA)):
        _, text = health(url)
        say("   GET %s/health (таймаут 1 с): %s" % (name, text))


def read(url):
    return requests.get("%s/products/%d" % (url, PRODUCT_ID), timeout=3).json()


def order():
    r = requests.post(ORDERS + "/orders", json={"product_id": PRODUCT_ID, "quantity": 1}, timeout=10)
    o = r.json()
    if r.status_code != 201:
        say("   POST /orders -> HTTP %d %s" % (r.status_code, o))
        return o
    brief = {k: o[k] for k in ("order_id", "catalog_source", "catalog_version")}
    say("   POST /orders -> %s" % brief)
    if o["primary_error"]:
        say("      ошибка primary: %s (%s)" % (o["primary_error"]["message"], o["primary_error"]["kind"]))
    say("      цена %s, fallback=%s, заказ создан за %.0f мс" % (o["price"], o["fallback"], o["elapsed_ms"]))
    return o


class Services:
    def __init__(self, spawn, delay):
        self.spawn = spawn
        self.delay = delay
        self.procs = {}
        self.files = []
        self.env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self.commands = {
            "primary": ["catalog_service.py", "--role", "primary", "--port", "5001",
                        "--replica-url", REPLICA, "--replication-delay", str(delay),
                        "--data-file", os.path.join("data", "primary.json")],
            "replica": ["catalog_service.py", "--role", "replica", "--port", "5002"],
            "orders": ["orders_service.py", "--port", "5003", "--timeout", "1",
                       "--primary-url", PRIMARY, "--replica-url", REPLICA],
        }

    def start(self, name, mode="w"):
        out = open(os.path.join(LOG_DIR, name + ".log"), mode, encoding="utf-8")
        self.files.append(out)
        self.procs[name] = subprocess.Popen([sys.executable] + self.commands[name], cwd=HERE,
                                            env=self.env, stdout=out, stderr=subprocess.STDOUT)

    def start_all(self):
        os.makedirs(LOG_DIR, exist_ok=True)
        os.makedirs(DATA_DIR, exist_ok=True)
        data_file = os.path.join(DATA_DIR, "primary.json")
        if os.path.exists(data_file):
            os.remove(data_file)
        for name in ("replica", "primary", "orders"):
            self.start(name)
        for url in (REPLICA, PRIMARY, ORDERS):
            wait_up(url)

    def stop_primary(self):
        if self.spawn:
            self.procs["primary"].kill()
            self.procs["primary"].wait()
            say("   процесс primary (pid %d) убит" % self.procs["primary"].pid)
        else:
            requests.post(PRIMARY + "/admin/shutdown", timeout=3)
            time.sleep(0.5)
            say("   primary остановлен через POST /admin/shutdown")

    def restart_primary(self):
        if self.spawn:
            self.start("primary", mode="a")
            say("   процесс primary запущен заново (pid %d)" % self.procs["primary"].pid)
        else:
            say("   запустите primary снова той же командой, жду /health ...")
        wait_up(PRIMARY, attempts=600 if not self.spawn else 100)

    def stop_all(self):
        for proc in self.procs.values():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        for f in self.files:
            f.close()


def wait_up(url, attempts=100):
    for _ in range(attempts):
        try:
            requests.get(url + "/health", timeout=1)
            return
        except requests.exceptions.RequestException:
            time.sleep(0.1)
    raise SystemExit("Сервис %s не отвечает" % url)


def prepare():
    header("Подготовка: цена 450000 через sync, как после ЛР4")
    r = requests.put("%s/products/%d" % (PRIMARY, PRODUCT_ID), params={"mode": "sync"},
                     json={"price": 450000}, timeout=10).json()
    say("   PUT price=450000 mode=sync -> %s, v%d" % (r["status"], r["product"]["version"]))
    p, rp = read(PRIMARY), read(REPLICA)
    say("   primary: %s, v%d | replica: %s, v%d" % (p["price"], p["version"], rp["price"], rp["version"]))
    return p["version"]


def experiment_1(version):
    header("Эксперимент 1. Нормальная работа")
    show_health()
    o = order()
    check(o.get("catalog_source") == "primary" and o.get("catalog_version") == version,
          "товар прочитан из primary, v%d" % version)
    results.append(("1. Нормальная работа", "работает", o, "текущие данные"))


def experiment_2(services, version):
    header("Эксперимент 2. Остановка primary")
    services.stop_primary()
    show_health()
    o = order()
    check(o.get("catalog_source") == "replica" and o.get("catalog_version") == version,
          "primary не ответил, заказ прочитал реплику, v%d" % version)
    results.append(("2. Остановка primary", "нет ответа", o, "работа продолжается"))


def experiment_3(services, version):
    header("Эксперимент 3. Восстановление primary")
    services.restart_primary()
    show_health()
    o = order()
    check(o.get("catalog_source") == "primary" and o.get("catalog_version") == version,
          "заказ снова читает primary, v%d (данные пережили перезапуск)" % version)
    results.append(("3. Primary восстановлен", "работает", o, "возврат к primary"))


def experiment_4():
    header("Эксперимент 4. Медленный primary (задержка 3 с, таймаут заказа 1 с)")
    requests.post(PRIMARY + "/admin/delay", json={"seconds": 3}, timeout=3)
    say("   POST primary/admin/delay {\"seconds\": 3}")
    o = order()
    check(o.get("catalog_source") == "replica", "заказ ушёл на реплику по таймауту")
    say("   проверяю, жив ли primary: GET /health с таймаутом 5 с ...")
    body, text = health(PRIMARY, timeout=5)
    say("   primary/health: %s, uptime %s с" % (text, body and body.get("uptime_s")))
    check(body is not None and body.get("status") == "ok",
          "primary жив и отвечает, просто медленно -> подозрение было ложным")
    requests.post(PRIMARY + "/admin/delay", json={"seconds": 0}, timeout=10)
    say("   задержка primary снята")
    results.append(("4. Медленный primary", "задержка 3 с", o, "ложное подозрение"))


def experiment_5(services, delay):
    header("Эксперимент 5. Отстающая реплика (async, задержка %.0f с)" % delay)
    before = read(REPLICA)
    started = time.perf_counter()
    r = requests.put("%s/products/%d" % (PRIMARY, PRODUCT_ID), params={"mode": "async"},
                     json={"price": 400000}, timeout=10).json()
    say("   PUT price=400000 mode=async -> %s, primary v%d" % (r["status"], r["product"]["version"]))
    services.stop_primary()
    say("   primary остановлен через %.2f с после PUT, до отправки на реплику"
        % (time.perf_counter() - started))
    rp = read(REPLICA)
    say("   replica: %s, v%d" % (rp["price"], rp["version"]))
    o = order()
    check(o.get("catalog_source") == "replica" and o.get("price") == before["price"],
          "заказ получил с реплики СТАРУЮ цену %s (v%s), хотя primary успел записать 400000"
          % (o.get("price"), o.get("catalog_version")))
    results.append(("5. Отставание реплики", "остановлен", o, "старая цена"))
    return r["product"]["version"]


def epilogue(services, version):
    header("После эксперимента 5: primary перезапущен")
    services.restart_primary()
    time.sleep(1.5)
    rp = read(REPLICA)
    say("   replica после перезапуска primary: %s, v%d" % (rp["price"], rp["version"]))
    o = order()
    check(o.get("catalog_source") == "primary" and o.get("price") == 400000
          and o.get("catalog_version") == version,
          "primary вернулся с 400000, v%d" % version)


def print_table():
    print()
    print("Итоговая таблица:")
    row = "  %-26s | %-13s | %-8s | %-9s | %-6s | %-7s | %-7s | %s"
    print(row % ("Эксперимент", "Primary", "Источник", "order_id", "версия", "цена",
                 "время", "Результат"))
    print("  " + "-" * 108)
    for title, state, o, outcome in results:
        print(row % (title, state, o.get("catalog_source"), o.get("order_id"),
                     "v%s" % o.get("catalog_version"), o.get("price"),
                     "%.0f мс" % o.get("elapsed_ms", 0), outcome))


def print_journal():
    lines = list(journal)
    for name in ("primary", "replica", "orders"):
        with open(os.path.join(LOG_DIR, name + ".log"), encoding="utf-8") as f:
            for line in f:
                line = line.rstrip()
                if len(line) > 12 and line[2] == ":" and line[8] == ".":
                    lines.append(line)
    lines.sort(key=lambda l: l[:12])
    print()
    print("Сводный журнал (DEMO + logs/primary.log, replica.log, orders.log):")
    for line in lines:
        print(line)


def main():
    global PRIMARY, REPLICA, ORDERS
    parser = argparse.ArgumentParser(description="Пять экспериментов ЛР5: отказ primary и чтение с реплики")
    parser.add_argument("--spawn", action="store_true",
                        help="самому запустить сервисы, убивать и перезапускать primary")
    parser.add_argument("--delay", type=float, default=5.0, help="задержка async-репликации")
    parser.add_argument("--primary-url", default=PRIMARY)
    parser.add_argument("--replica-url", default=REPLICA)
    parser.add_argument("--orders-url", default=ORDERS)
    args = parser.parse_args()
    PRIMARY, REPLICA, ORDERS = (args.primary_url.rstrip("/"), args.replica_url.rstrip("/"),
                                args.orders_url.rstrip("/"))

    services = Services(args.spawn, args.delay)
    if args.spawn:
        services.start_all()
    try:
        version = prepare()
        experiment_1(version)
        experiment_2(services, version)
        experiment_3(services, version)
        experiment_4()
        new_version = experiment_5(services, args.delay)
        epilogue(services, new_version)
        time.sleep(0.3)
        print_table()
        if args.spawn:
            print_journal()
    except requests.exceptions.ConnectionError as exc:
        raise SystemExit("Нет связи с сервисом: %s\nЗапустите три сервиса (README) или используйте --spawn" % exc)
    finally:
        services.stop_all()

    print()
    if failures:
        print("Расхождения с ожидаемым результатом: %d" % len(failures))
        for text in failures:
            print("  - " + text)
        sys.exit(1)
    print("Все ожидаемые результаты подтверждены.")


if __name__ == "__main__":
    main()
