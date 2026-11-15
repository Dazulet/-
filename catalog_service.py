import argparse
import json
import logging
import os
import sys
import threading
import time

import requests
from flask import Flask, jsonify, request

INITIAL_PRODUCTS = [
    {"id": 1, "name": "Ноутбук", "price": 500000, "stock": 10, "version": 1},
]

app = Flask(__name__)
app.json.ensure_ascii = False
app.json.sort_keys = False

ROLE = "primary"
PORT = 5001
REPLICA_URL = "http://127.0.0.1:5002"
REPLICATION_DELAY = 5.0
REPLICA_TIMEOUT = 3.0
ASYNC_RETRIES = 3
DATA_FILE = None
STARTED_AT = time.time()

response_delay = 0.0
products = {p["id"]: dict(p) for p in INITIAL_PRODUCTS}
lock = threading.Lock()
log = logging.getLogger("CATALOG")


class ReplicationError(Exception):
    pass


def error(status, message):
    return jsonify({"error": message}), status


def short(product):
    return "price=%s, stock=%s, v%d" % (product["price"], product["stock"], product["version"])


def load_data():
    global products
    if DATA_FILE and os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            products = {p["id"]: p for p in json.load(f)}
        return True
    return False


def save_data():
    if not DATA_FILE:
        return
    folder = os.path.dirname(DATA_FILE)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(list(products.values()), f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)


def slow_down():
    delay = response_delay
    if delay > 0:
        time.sleep(delay)
    return delay


@app.get("/")
def info():
    with lock:
        versions = {pid: p["version"] for pid, p in products.items()}
    body = {"service": "catalog", "role": ROLE, "port": PORT, "versions": versions,
            "response_delay": response_delay}
    if ROLE == "primary":
        body["replica_url"] = REPLICA_URL
        body["replication_delay"] = REPLICATION_DELAY
    return jsonify(body)


@app.get("/health")
def health():
    delay = slow_down()
    with lock:
        versions = {pid: p["version"] for pid, p in products.items()}
    if delay:
        log.info("HEALTH -> ok (ответ задержан на %.1f с)", delay)
    else:
        log.info("HEALTH -> ok")
    return jsonify({"status": "ok", "role": ROLE, "port": PORT,
                    "uptime_s": round(time.time() - STARTED_AT, 1),
                    "versions": versions, "response_delay": delay})


@app.get("/products/<int:product_id>")
def get_product(product_id):
    delay = slow_down()
    with lock:
        product = products.get(product_id)
        product = dict(product) if product else None
    if product is None:
        return error(404, "Товар с id=%d не найден" % product_id)
    if delay:
        log.info("GET товар %d -> %s (ответ задержан на %.1f с)", product_id, short(product), delay)
    else:
        log.info("GET товар %d -> %s", product_id, short(product))
    response = jsonify(product)
    response.headers["X-Catalog-Role"] = ROLE
    return response


@app.post("/admin/delay")
def set_delay():
    global response_delay
    data = request.get_json(silent=True)
    seconds = data.get("seconds") if isinstance(data, dict) else None
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
        return error(400, "Ожидается {\"seconds\": число >= 0}")
    response_delay = float(seconds)
    log.info("ADMIN: задержка ответов на чтение = %.1f с", response_delay)
    return jsonify({"role": ROLE, "response_delay": response_delay})


@app.post("/admin/shutdown")
def shutdown():
    log.warning("ADMIN: процесс %s останавливается", ROLE)
    threading.Timer(0.2, os._exit, args=(0,)).start()
    return jsonify({"role": ROLE, "status": "stopping"})


def validate_changes(data):
    allowed = ("name", "price", "stock")
    unknown = [k for k in data if k not in allowed]
    if unknown:
        return None, "Неизвестные поля: %s. Можно менять: %s" % (", ".join(unknown), ", ".join(allowed))
    if not data:
        return None, "Нужно передать хотя бы одно поле: %s" % ", ".join(allowed)
    if "name" in data and (not isinstance(data["name"], str) or not data["name"].strip()):
        return None, "Поле name должно быть непустой строкой"
    if "price" in data:
        price = data["price"]
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
            return None, "Поле price должно быть положительным числом"
    if "stock" in data:
        stock = data["stock"]
        if isinstance(stock, bool) or not isinstance(stock, int) or stock < 0:
            return None, "Поле stock должно быть целым числом >= 0"
    return data, None


def send_to_replica(product):
    url = REPLICA_URL + "/replicate"
    try:
        response = requests.post(url, json=product, timeout=REPLICA_TIMEOUT)
    except requests.exceptions.RequestException as exc:
        raise ReplicationError("реплика недоступна (%s)" % exc.__class__.__name__)
    try:
        ack = response.json()
    except ValueError:
        ack = None
    if response.status_code != 200 or not isinstance(ack, dict) or ack.get("status") != "ACK":
        raise ReplicationError("реплика ответила %d без ACK" % response.status_code)
    return ack


def replicate_async(product):
    for attempt in range(1, ASYNC_RETRIES + 1):
        log.info("ASYNC: прошло %.0f с, отправляю v%d на реплику (попытка %d)",
                 REPLICATION_DELAY, product["version"], attempt)
        try:
            ack = send_to_replica(product)
        except ReplicationError as exc:
            log.warning("ASYNC: v%d не доставлена: %s", product["version"], exc)
            time.sleep(1)
            continue
        log.info("ASYNC: реплика подтвердила v%d: %s", product["version"], ack)
        return
    log.error("ASYNC: v%d так и не доставлена на реплику за %d попытки",
              product["version"], ASYNC_RETRIES)


def catch_up_replica():
    time.sleep(0.5)
    with lock:
        snapshot = [dict(p) for p in products.values()]
    for product in snapshot:
        for _ in range(5):
            try:
                ack = send_to_replica(product)
            except ReplicationError:
                time.sleep(1)
                continue
            if ack.get("applied"):
                log.info("CATCH-UP: реплика догнала товар %d до v%d", product["id"], product["version"])
            else:
                log.info("CATCH-UP: у реплики уже v%d для товара %d", ack.get("version"), product["id"])
            break


@app.put("/products/<int:product_id>")
def update_product(product_id):
    if ROLE != "primary":
        return error(403, "Реплика только для чтения: обновляйте основной каталог")

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error(400, "Тело запроса должно быть JSON-объектом")
    data = dict(data)
    mode = request.args.get("mode") or data.pop("mode", None) or "async"
    data.pop("mode", None)
    if mode not in ("async", "sync"):
        return error(400, "Параметр mode должен быть async или sync")
    changes, problem = validate_changes(data)
    if problem:
        return error(400, problem)

    with lock:
        product = products.get(product_id)
        if product is None:
            return error(404, "Товар с id=%d не найден" % product_id)
        product.update(changes)
        product["version"] += 1
        snapshot = dict(product)
        save_data()
    log.info("PUT товар %d %s, режим %s -> сохранено у себя: %s",
             product_id, changes, mode, short(snapshot))

    if mode == "async":
        timer = threading.Timer(REPLICATION_DELAY, replicate_async, args=(snapshot,))
        timer.daemon = True
        timer.start()
        log.info("ASYNC: отвечаю SUCCESS сразу, v%d уйдёт на реплику через %.0f с",
                 snapshot["version"], REPLICATION_DELAY)
        return jsonify({"status": "SUCCESS", "mode": "async", "replicated": False,
                        "product": snapshot})

    log.info("SYNC: отправляю v%d на реплику и жду ACK...", snapshot["version"])
    started = time.perf_counter()
    try:
        ack = send_to_replica(snapshot)
    except ReplicationError as exc:
        log.warning("SYNC: ACK для v%d не получен: %s -> FAILED", snapshot["version"], exc)
        return jsonify({"status": "FAILED", "mode": "sync", "replicated": False,
                        "error": "Реплика не подтвердила обновление: %s. "
                                 "Изменение сохранено только на основном каталоге" % exc,
                        "product": snapshot}), 504
    waited_ms = (time.perf_counter() - started) * 1000
    log.info("SYNC: получен ACK v%d за %.1f мс -> отвечаю SUCCESS", snapshot["version"], waited_ms)
    return jsonify({"status": "SUCCESS", "mode": "sync", "replicated": True,
                    "ack": ack, "product": snapshot})


@app.post("/replicate")
def replicate():
    if ROLE != "replica":
        return error(403, "Основной каталог не принимает репликацию")
    incoming = request.get_json(silent=True)
    if (not isinstance(incoming, dict)
            or not isinstance(incoming.get("id"), int)
            or not isinstance(incoming.get("version"), int)):
        return error(400, "Ожидается товар с целыми полями id и version")

    product_id = incoming["id"]
    version = incoming["version"]
    with lock:
        current = products.get(product_id)
        if current is not None and current["version"] >= version:
            log.info("REPLICATE: v%d для товара %d уже не новее моей v%d -> пропускаю, ACK",
                     version, product_id, current["version"])
            return jsonify({"status": "ACK", "applied": False, "id": product_id,
                            "version": current["version"]})
        old = short(current) if current else "нет"
        products[product_id] = dict(incoming)
        save_data()
    log.info("REPLICATE: применил товар %d: было %s -> стало %s; отправляю ACK",
             product_id, old, short(incoming))
    return jsonify({"status": "ACK", "applied": True, "id": product_id, "version": version})


@app.errorhandler(404)
def not_found(e):
    return error(404, "Адрес не найден: %s" % request.path)


@app.errorhandler(405)
def method_not_allowed(e):
    return error(405, "Метод %s не поддерживается для %s" % (request.method, request.path))


def setup_logging(name):
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d [%(name)s] %(message)s",
                                           datefmt="%H:%M:%S"))
    log.name = name
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    logging.getLogger("werkzeug").setLevel(logging.ERROR)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Сервис «Каталог»: основной или реплика")
    parser.add_argument("--role", choices=["primary", "replica"], default="primary")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None,
                        help="порт (по умолчанию 5001 для primary, 5002 для replica)")
    parser.add_argument("--replica-url", default=REPLICA_URL,
                        help="адрес реплики (только для primary)")
    parser.add_argument("--replication-delay", type=float, default=REPLICATION_DELAY,
                        help="задержка асинхронной репликации, с (только для primary)")
    parser.add_argument("--response-delay", type=float, default=0.0,
                        help="искусственная задержка ответов на чтение, с")
    parser.add_argument("--data-file", default=None,
                        help="JSON-файл, где хранятся товары между перезапусками")
    args = parser.parse_args()

    ROLE = args.role
    PORT = args.port or (5001 if ROLE == "primary" else 5002)
    REPLICA_URL = args.replica_url.rstrip("/")
    REPLICATION_DELAY = args.replication_delay
    DATA_FILE = args.data_file
    response_delay = args.response_delay

    setup_logging(ROLE.upper())
    loaded = load_data()
    if ROLE == "primary":
        log.info("Основной каталог запущен на %s:%d, реплика %s, задержка async %.0f с",
                 args.host, PORT, REPLICA_URL, REPLICATION_DELAY)
    else:
        log.info("Реплика каталога запущена на %s:%d (только чтение + /replicate)",
                 args.host, PORT)
    if response_delay:
        log.info("Задержка ответов на чтение: %.1f с", response_delay)
    log.info("%s: %s", "Данные из " + DATA_FILE if loaded else "Начальные данные", products[1])
    if ROLE == "primary":
        threading.Thread(target=catch_up_replica, daemon=True).start()
    app.run(host=args.host, port=PORT, threaded=True)
