import argparse
import logging
import sys
import threading

from flask import Flask, jsonify, request

app = Flask(__name__)
app.json.ensure_ascii = False
app.json.sort_keys = False

PORT = 5001
products = {1: {"id": 1, "name": "Клавиатура", "price": 10000, "stock": 10}}
transactions = {}
lock = threading.Lock()
log = logging.getLogger("CATALOG")


def error(status, message):
    return jsonify({"error": message}), status


def is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def reserved(product_id):
    return sum(t["quantity"] for t in transactions.values()
               if t["product_id"] == product_id and t["state"] == "PREPARED")


def product_view(product_id):
    product = products[product_id]
    held = reserved(product_id)
    return dict(product, reserved=held, available=product["stock"] - held)


def tx_id_from(data):
    tx = data.get("transaction_id") if isinstance(data, dict) else None
    return tx if isinstance(tx, str) and tx.strip() else None


@app.get("/")
@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "catalog", "role": "participant", "port": PORT})


@app.get("/products/<int:product_id>")
def get_product(product_id):
    with lock:
        if product_id not in products:
            return error(404, "Товар с id=%d не найден" % product_id)
        return jsonify(product_view(product_id))


@app.get("/transactions")
def get_transactions():
    with lock:
        return jsonify(transactions)


@app.post("/prepare")
def prepare():
    data = request.get_json(silent=True)
    tx = tx_id_from(data)
    if tx is None:
        return error(400, "Нужен transaction_id")
    product_id = data.get("product_id")
    quantity = data.get("quantity")
    if not is_positive_int(product_id) or not is_positive_int(quantity):
        return error(400, "product_id и quantity должны быть целыми числами больше 0")

    with lock:
        if tx in transactions:
            t = transactions[tx]
            vote = "YES" if t["state"] in ("PREPARED", "COMMITTED") else "NO"
            log.info("%s PREPARE повторно -> %s (состояние %s)", tx, vote, t["state"])
            return jsonify({"transaction_id": tx, "vote": vote, "state": t["state"]})

        if product_id not in products:
            transactions[tx] = {"product_id": product_id, "quantity": quantity, "state": "VOTED_NO"}
            reason = "товара с id=%d нет" % product_id
            log.info("%s PREPARE product=%d quantity=%d -> NO (%s)", tx, product_id, quantity, reason)
            return jsonify({"transaction_id": tx, "vote": "NO", "reason": reason})

        before = product_view(product_id)
        if before["available"] < quantity:
            transactions[tx] = {"product_id": product_id, "quantity": quantity, "state": "VOTED_NO"}
            reason = "нужно %d, доступно %d" % (quantity, before["available"])
            log.info("%s PREPARE product=%d quantity=%d -> NO (%s)", tx, product_id, quantity, reason)
            return jsonify({"transaction_id": tx, "vote": "NO", "reason": reason,
                            "product": before})

        transactions[tx] = {"product_id": product_id, "quantity": quantity, "state": "PREPARED"}
        after = product_view(product_id)
    log.info("%s PREPARE product=%d quantity=%d -> YES, резерв %d шт. (stock=%d не меняется, reserved=%d, available=%d)",
             tx, product_id, quantity, quantity, after["stock"], after["reserved"], after["available"])
    return jsonify({"transaction_id": tx, "vote": "YES", "product": after})


@app.post("/commit")
def commit():
    tx = tx_id_from(request.get_json(silent=True))
    if tx is None:
        return error(400, "Нужен transaction_id")
    with lock:
        t = transactions.get(tx)
        if t is None or t["state"] not in ("PREPARED", "COMMITTED"):
            state = t["state"] if t else "нет"
            log.warning("%s COMMIT отклонён: нет подготовленного резерва (состояние %s)", tx, state)
            return error(409, "Нет подготовленного резерва для %s (состояние %s)" % (tx, state))
        if t["state"] == "COMMITTED":
            log.info("%s COMMIT повторно -> ACK, уже применено", tx)
            return jsonify({"transaction_id": tx, "status": "ACK", "state": "COMMITTED"})
        product = products[t["product_id"]]
        old_stock = product["stock"]
        product["stock"] -= t["quantity"]
        t["state"] = "COMMITTED"
        view = product_view(t["product_id"])
    log.info("%s COMMIT -> резерв применён: stock %d -> %d, reserved=%d -> ACK",
             tx, old_stock, view["stock"], view["reserved"])
    return jsonify({"transaction_id": tx, "status": "ACK", "state": "COMMITTED", "product": view})


@app.post("/abort")
def abort():
    tx = tx_id_from(request.get_json(silent=True))
    if tx is None:
        return error(400, "Нужен transaction_id")
    with lock:
        t = transactions.get(tx)
        if t is not None and t["state"] == "COMMITTED":
            log.warning("%s ABORT отклонён: транзакция уже COMMITTED", tx)
            return error(409, "Транзакция %s уже зафиксирована" % tx)
        if t is not None and t["state"] == "PREPARED":
            t["state"] = "ABORTED"
            view = product_view(t["product_id"])
            log.info("%s ABORT -> резерв %d шт. снят: stock=%d, reserved=%d, available=%d -> ACK",
                     tx, t["quantity"], view["stock"], view["reserved"], view["available"])
            return jsonify({"transaction_id": tx, "status": "ACK", "state": "ABORTED",
                            "released": t["quantity"], "product": view})
        if t is None:
            transactions[tx] = {"product_id": None, "quantity": 0, "state": "ABORTED"}
        else:
            t["state"] = "ABORTED"
    log.info("%s ABORT -> резерва не было, снимать нечего -> ACK", tx)
    return jsonify({"transaction_id": tx, "status": "ACK", "state": "ABORTED", "released": 0})


@app.errorhandler(404)
def not_found(e):
    return error(404, "Адрес не найден: %s" % request.path)


@app.errorhandler(405)
def method_not_allowed(e):
    return error(405, "Метод %s не поддерживается для %s" % (request.method, request.path))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Catalog Service — участник 2PC")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    PORT = args.port

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d [%(name)s] %(message)s",
                                           datefmt="%H:%M:%S"))
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    log.info("Catalog (участник 1) запущен на %s:%d, товар: %s", args.host, PORT, products[1])
    app.run(host=args.host, port=PORT, threaded=True)
