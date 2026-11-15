"""
Сервис «Каталог» — один и тот же код для основного каталога и для реплики.

    python catalog_service.py --role primary --port 5001 --replica-url http://127.0.0.1:5002
    python catalog_service.py --role replica --port 5002

Основной каталог (primary, 5001):
    GET  /products/<id>               прочитать товар
    PUT  /products/<id>?mode=async    обновить товар; mode = async | sync
         тело: {"price": 450000} или {"stock": 5} (можно несколько полей)
         Каждое обновление увеличивает version на 1, после чего новая версия
         отправляется на реплику:
           async — сохранить у себя, СРАЗУ ответить SUCCESS, отправить на реплику
                   через --replication-delay секунд (по умолчанию 5);
           sync  — сохранить у себя, отправить на реплику, ДОЖДАТЬСЯ ACK
                   и только потом ответить SUCCESS.

Реплика (replica, 5002):
    GET  /products/<id>               прочитать товар (только чтение)
    POST /replicate                   принять новую версию от основного и вернуть ACK
    PUT  /products/<id>               403 — реплика не принимает обновления от клиентов

Оба: GET / — роль, порт и состояние сервиса.
Данные хранятся в памяти процесса. При запуске в обоих каталогах один и тот же
товар версии 1.
"""

import argparse
import logging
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
REPLICATION_DELAY = 5.0   # задержка асинхронной репликации, с
REPLICA_TIMEOUT = 3.0     # сколько ждать ACK от реплики, с
ASYNC_RETRIES = 3         # попыток доставить асинхронное обновление

products = {p["id"]: dict(p) for p in INITIAL_PRODUCTS}
lock = threading.Lock()   # защищает products и порядок версий
log = logging.getLogger("CATALOG")


class ReplicationError(Exception):
    """Реплика не подтвердила обновление."""


def error(status, message):
    """Ошибка в едином JSON-формате."""
    return jsonify({"error": message}), status


def short(product):
    return "price=%s, stock=%s, v%d" % (product["price"], product["stock"], product["version"])


# ---------------------------------------------------------------- чтение

@app.get("/")
def info():
    with lock:
        versions = {pid: p["version"] for pid, p in products.items()}
    body = {"service": "catalog", "role": ROLE, "port": PORT, "versions": versions}
    if ROLE == "primary":
        body["replica_url"] = REPLICA_URL
        body["replication_delay"] = REPLICATION_DELAY
    return jsonify(body)


@app.get("/products/<int:product_id>")
def get_product(product_id):
    with lock:
        product = products.get(product_id)
        product = dict(product) if product else None
    if product is None:
        return error(404, "Товар с id=%d не найден" % product_id)
    log.info("GET товар %d -> %s", product_id, short(product))
    response = jsonify(product)
    response.headers["X-Catalog-Role"] = ROLE
    return response


# ---------------------------------------------------------------- обновление (primary)

def validate_changes(data):
    """Проверяет тело PUT. Возвращает (changes, текст ошибки)."""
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
    """Отправляет версию товара на реплику и возвращает её ACK."""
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
    """Фоновая доставка: вызывается таймером через REPLICATION_DELAY секунд."""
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

    # sync: SUCCESS только после ACK от реплики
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


# ---------------------------------------------------------------- приём обновлений (replica)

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
    logging.getLogger("werkzeug").setLevel(logging.ERROR)  # без access-логов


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
    args = parser.parse_args()

    ROLE = args.role
    PORT = args.port or (5001 if ROLE == "primary" else 5002)
    REPLICA_URL = args.replica_url.rstrip("/")
    REPLICATION_DELAY = args.replication_delay

    setup_logging(ROLE.upper())
    if ROLE == "primary":
        log.info("Основной каталог запущен на %s:%d, реплика %s, задержка async %.0f с",
                 args.host, PORT, REPLICA_URL, REPLICATION_DELAY)
    else:
        log.info("Реплика каталога запущена на %s:%d (только чтение + /replicate)",
                 args.host, PORT)
    log.info("Начальные данные: %s", products[1])
    app.run(host=args.host, port=PORT, threaded=True)
