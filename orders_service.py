"""
Служба заказов (порт 5003).

    POST /orders        создать заказ -> 201
         {"product_id": 1, "quantity": 1, "catalog_source": "replica"}
         catalog_source = primary | replica (по умолчанию primary);
         можно передать и в строке запроса: POST /orders?catalog_source=replica
    GET  /orders/<id>   получить сохранённый заказ -> 200 / 404
    GET  /              роль, порт и адреса каталогов

При создании заказа служба читает товар из выбранного каталога и сохраняет в
заказе цену, остаток (stock) и версию товара, которые она увидела. Поэтому по
заказу видно, получил ли он свежие данные или устаревшие (stale read).

Запуск:
    python orders_service.py --port 5003 --primary-url http://127.0.0.1:5001 --replica-url http://127.0.0.1:5002
"""

import argparse
import logging
import sys
import threading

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
CATALOG_TIMEOUT = 2.0

orders = {}
next_id = 1
lock = threading.Lock()
log = logging.getLogger("ORDERS")


def error(status, message):
    """Ошибка в едином JSON-формате."""
    return jsonify({"error": message}), status


def is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@app.get("/")
def info():
    with lock:
        count = len(orders)
    return jsonify({"service": "orders", "port": PORT, "catalogs": CATALOGS, "orders": count})


@app.post("/orders")
def create_order():
    global next_id
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error(400, "Тело запроса должно быть JSON-объектом")

    product_id = data.get("product_id")
    quantity = data.get("quantity", 1)
    source = request.args.get("catalog_source") or data.get("catalog_source") or "primary"
    if not is_positive_int(product_id):
        return error(400, "Поле product_id обязательно и должно быть целым числом больше 0")
    if not is_positive_int(quantity):
        return error(400, "Поле quantity должно быть целым числом больше 0")
    if source not in CATALOGS:
        return error(400, "catalog_source должен быть primary или replica")

    url = "%s/products/%d" % (CATALOGS[source], product_id)
    try:
        response = requests.get(url, timeout=CATALOG_TIMEOUT)
    except requests.exceptions.ConnectionError:
        log.warning("Каталог %s недоступен: %s", source, url)
        return error(503, "Каталог %s недоступен, попробуйте позже" % source)
    except requests.exceptions.Timeout:
        log.warning("Каталог %s не ответил за %.1f с: %s", source, CATALOG_TIMEOUT, url)
        return error(503, "Каталог %s не ответил вовремя" % source)

    if response.status_code == 404:
        return error(404, "Товар с id=%d не найден в каталоге %s" % (product_id, source))
    if response.status_code != 200:
        return error(502, "Каталог %s вернул ошибку %d" % (source, response.status_code))

    product = response.json()
    if quantity > product["stock"]:
        return error(409, "Недостаточно товара: запрошено %d, в каталоге %s есть %d"
                     % (quantity, source, product["stock"]))

    with lock:
        order = {
            "id": next_id,
            "product_id": product_id,
            "name": product["name"],
            "quantity": quantity,
            "price": product["price"],
            "total": round(product["price"] * quantity, 2),
            "catalog_source": source,
            "stock": product["stock"],
            "version": product["version"],
        }
        orders[next_id] = order
        next_id += 1

    log.info("Заказ #%d: товар %d прочитан из %s -> price=%s, stock=%s, v%d",
             order["id"], product_id, source, order["price"], order["stock"], order["version"])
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
    parser = argparse.ArgumentParser(description="Служба заказов")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--primary-url", default=CATALOGS["primary"], help="адрес основного каталога")
    parser.add_argument("--replica-url", default=CATALOGS["replica"], help="адрес реплики каталога")
    args = parser.parse_args()
    PORT = args.port
    CATALOGS["primary"] = args.primary_url.rstrip("/")
    CATALOGS["replica"] = args.replica_url.rstrip("/")

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d [%(name)s] %(message)s",
                                           datefmt="%H:%M:%S"))
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    log.info("Служба заказов запущена на %s:%d, primary %s, replica %s",
             args.host, PORT, CATALOGS["primary"], CATALOGS["replica"])
    app.run(host=args.host, port=PORT, threaded=True)
