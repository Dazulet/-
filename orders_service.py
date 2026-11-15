import argparse
import logging
import sys
import threading
import time

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)
app.json.ensure_ascii = False
app.json.sort_keys = False

PORT = 5003
CATALOGS = {
    "primary": "http://127.0.0.1:5001",
    "replica": "http://127.0.0.1:5002",
}
PRIMARY_TIMEOUT = 1.0
REPLICA_TIMEOUT = 2.0

orders = {}
next_id = 101
lock = threading.Lock()
log = logging.getLogger("ORDERS")


class CatalogError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def error(status, message, **extra):
    body = {"error": message}
    body.update(extra)
    return jsonify(body), status


def is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def fetch_product(source, product_id, timeout):
    url = "%s/products/%d" % (CATALOGS[source], product_id)
    started = time.perf_counter()
    try:
        response = requests.get(url, timeout=timeout)
    except requests.exceptions.ConnectTimeout:
        raise CatalogError("connect_timeout", "не удалось подключиться за %.1f с" % timeout)
    except requests.exceptions.ReadTimeout:
        raise CatalogError("read_timeout", "подключился, но ответа нет за %.1f с" % timeout)
    except requests.exceptions.ConnectionError:
        raise CatalogError("connection_refused", "соединение отклонено")
    elapsed_ms = (time.perf_counter() - started) * 1000
    if response.status_code == 404:
        return None, elapsed_ms
    if response.status_code != 200:
        raise CatalogError("http_%d" % response.status_code,
                           "ответил кодом %d" % response.status_code)
    return response.json(), elapsed_ms


@app.get("/")
def info():
    with lock:
        count = len(orders)
    return jsonify({"service": "orders", "port": PORT, "catalogs": CATALOGS,
                    "primary_timeout": PRIMARY_TIMEOUT, "orders": count})


@app.get("/health")
def health():
    return jsonify({"status": "ok", "role": "orders", "port": PORT,
                    "primary_timeout": PRIMARY_TIMEOUT})


@app.post("/orders")
def create_order():
    global next_id
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error(400, "Тело запроса должно быть JSON-объектом")

    product_id = data.get("product_id")
    quantity = data.get("quantity", 1)
    if not is_positive_int(product_id):
        return error(400, "Поле product_id обязательно и должно быть целым числом больше 0")
    if not is_positive_int(quantity):
        return error(400, "Поле quantity должно быть целым числом больше 0")

    started = time.perf_counter()
    source = "primary"
    primary_error = None
    try:
        product, _ = fetch_product("primary", product_id, PRIMARY_TIMEOUT)
    except CatalogError as exc:
        primary_error = {"kind": exc.kind, "message": str(exc)}
        log.warning("primary: %s -> считаю подозрительным, читаю с реплики", exc)
        source = "replica"
        try:
            product, _ = fetch_product("replica", product_id, REPLICA_TIMEOUT)
        except CatalogError as exc2:
            log.error("replica: %s -> оба каталога недоступны", exc2)
            return error(503, "Каталог недоступен: primary — %s, replica — %s" % (exc, exc2),
                         primary_error=primary_error)

    if product is None:
        return error(404, "Товар с id=%d не найден в каталоге %s" % (product_id, source))
    if quantity > product["stock"]:
        return error(409, "Недостаточно товара: запрошено %d, в каталоге %s есть %d"
                     % (quantity, source, product["stock"]))

    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    with lock:
        order = {
            "order_id": next_id,
            "catalog_source": source,
            "catalog_version": product["version"],
            "product_id": product_id,
            "name": product["name"],
            "price": product["price"],
            "quantity": quantity,
            "total": round(product["price"] * quantity, 2),
            "fallback": source == "replica",
            "primary_error": primary_error,
            "elapsed_ms": elapsed_ms,
        }
        orders[next_id] = order
        next_id += 1

    log.info("Заказ %d: источник %s, v%d, цена %s, %.0f мс",
             order["order_id"], source, order["catalog_version"], order["price"], elapsed_ms)
    return jsonify(order), 201


@app.get("/orders/<int:order_id>")
def get_order(order_id):
    with lock:
        order = orders.get(order_id)
    if order is None:
        return error(404, "Заказ с id=%d не найден" % order_id)
    return jsonify(order)


@app.errorhandler(404)
def not_found(e):
    return error(404, "Адрес не найден: %s" % request.path)


@app.errorhandler(405)
def method_not_allowed(e):
    return error(405, "Метод %s не поддерживается для %s" % (request.method, request.path))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Служба заказов с резервным чтением с реплики")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--primary-url", default=CATALOGS["primary"])
    parser.add_argument("--replica-url", default=CATALOGS["replica"])
    parser.add_argument("--timeout", type=float, default=PRIMARY_TIMEOUT,
                        help="таймаут запроса к основному каталогу, с")
    args = parser.parse_args()
    PORT = args.port
    CATALOGS["primary"] = args.primary_url.rstrip("/")
    CATALOGS["replica"] = args.replica_url.rstrip("/")
    PRIMARY_TIMEOUT = args.timeout

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d [%(name)s] %(message)s",
                                           datefmt="%H:%M:%S"))
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    log.info("Служба заказов запущена на %s:%d, primary %s (таймаут %.1f с), replica %s",
             args.host, PORT, CATALOGS["primary"], PRIMARY_TIMEOUT, CATALOGS["replica"])
    app.run(host=args.host, port=PORT, threaded=True)
