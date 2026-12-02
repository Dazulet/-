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
PARTICIPANTS = {
    "catalog": "http://127.0.0.1:5001",
    "payment": "http://127.0.0.1:5004",
}
PARTICIPANT_TIMEOUT = 2.0
DECISION_DELAY = 0.0

orders = {}
next_order_id = 1
next_tx = 1
lock = threading.Lock()
log = logging.getLogger("ORDERS")


def error(status, message):
    return jsonify({"error": message}), status


def is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def is_positive_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def call(participant, action, body):
    url = "%s/%s" % (PARTICIPANTS[participant], action)
    try:
        response = requests.post(url, json=body, timeout=PARTICIPANT_TIMEOUT)
    except requests.exceptions.RequestException as exc:
        return None, "нет ответа (%s)" % exc.__class__.__name__
    try:
        data = response.json()
    except ValueError:
        return None, "ответ не JSON, HTTP %d" % response.status_code
    if response.status_code != 200:
        return data, "HTTP %d: %s" % (response.status_code, data.get("error"))
    return data, None


def ask_vote(participant, body):
    tx = body["transaction_id"]
    log.info("%s -> %s: PREPARE %s", tx, participant, {k: v for k, v in body.items() if k != "transaction_id"})
    data, problem = call(participant, "prepare", body)
    if problem:
        log.warning("%s <- %s: %s -> считаю голосом NO", tx, participant, problem)
        return {"vote": "NO", "reason": problem}
    vote = data.get("vote") if data.get("vote") in ("YES", "NO") else "NO"
    reason = data.get("reason")
    log.info("%s <- %s: %s%s", tx, participant, vote, " (%s)" % reason if reason else "")
    return {"vote": vote, "reason": reason}


def send_decision(participant, tx, decision):
    action = "commit" if decision == "COMMIT" else "abort"
    log.info("%s -> %s: %s", tx, participant, decision)
    data, problem = call(participant, action, {"transaction_id": tx})
    if problem:
        log.error("%s <- %s: %s не доставлен: %s", tx, participant, decision, problem)
        return {"status": "NOT_DELIVERED", "error": problem}
    log.info("%s <- %s: %s", tx, participant, data.get("status"))
    return {"status": data.get("status"), "state": data.get("state")}


@app.get("/")
@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "orders", "role": "coordinator", "port": PORT,
                    "participants": PARTICIPANTS, "decision_delay": DECISION_DELAY})


@app.get("/orders")
def list_orders():
    with lock:
        return jsonify(list(orders.values()))


@app.get("/orders/<int:order_id>")
def get_order(order_id):
    with lock:
        order = orders.get(order_id)
        if order is None:
            return error(404, "Заказ с id=%d не найден" % order_id)
        return jsonify(order)


@app.post("/orders")
def create_order():
    global next_order_id, next_tx
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error(400, "Тело запроса должно быть JSON-объектом")
    user_id = data.get("user_id", 1)
    product_id = data.get("product_id")
    quantity = data.get("quantity")
    amount = data.get("amount")
    if not is_positive_int(user_id) or not is_positive_int(product_id) or not is_positive_int(quantity):
        return error(400, "user_id, product_id и quantity должны быть целыми числами больше 0")
    if not is_positive_number(amount):
        return error(400, "amount должен быть положительным числом")

    with lock:
        tx = "tx%d" % next_tx
        next_tx += 1
        order = {
            "order_id": next_order_id,
            "transaction_id": tx,
            "status": "NEW",
            "user_id": user_id,
            "product_id": product_id,
            "quantity": quantity,
            "amount": amount,
            "votes": {},
            "decision": None,
            "acks": {},
        }
        orders[next_order_id] = order
        next_order_id += 1
    log.info("%s заказ %d создан со статусом NEW: product=%d quantity=%d user=%d amount=%s",
             tx, order["order_id"], product_id, quantity, user_id, amount)

    log.info("%s === Фаза 1: PREPARE ===", tx)
    votes = {
        "catalog": ask_vote("catalog", {"transaction_id": tx, "product_id": product_id,
                                        "quantity": quantity}),
        "payment": ask_vote("payment", {"transaction_id": tx, "user_id": user_id,
                                        "amount": amount}),
    }
    with lock:
        order["votes"] = votes

    all_yes = all(v["vote"] == "YES" for v in votes.values())
    decision = "COMMIT" if all_yes else "ABORT"
    log.info("%s голоса: catalog=%s, payment=%s -> решение %s",
             tx, votes["catalog"]["vote"], votes["payment"]["vote"], decision)
    if DECISION_DELAY > 0:
        log.info("%s пауза %.1f с перед фазой 2 (резервы держатся, данные ещё не изменены)",
                 tx, DECISION_DELAY)
        time.sleep(DECISION_DELAY)

    log.info("%s === Фаза 2: %s ===", tx, decision)
    acks = {p: send_decision(p, tx, decision) for p in ("catalog", "payment")}
    status = "COMMITTED" if decision == "COMMIT" else "ABORTED"
    with lock:
        order["decision"] = decision
        order["acks"] = acks
        order["status"] = status
        result = dict(order)
    log.info("%s заказ %d: NEW -> %s", tx, order["order_id"], status)
    return jsonify(result), 201 if status == "COMMITTED" else 409


@app.errorhandler(404)
def not_found(e):
    return error(404, "Адрес не найден: %s" % request.path)


@app.errorhandler(405)
def method_not_allowed(e):
    return error(405, "Метод %s не поддерживается для %s" % (request.method, request.path))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Order Service — координатор 2PC")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--catalog-url", default=PARTICIPANTS["catalog"])
    parser.add_argument("--payment-url", default=PARTICIPANTS["payment"])
    parser.add_argument("--timeout", type=float, default=PARTICIPANT_TIMEOUT,
                        help="сколько ждать ответа участника, с")
    parser.add_argument("--decision-delay", type=float, default=DECISION_DELAY,
                        help="пауза между фазой 1 и фазой 2, с (чтобы увидеть резервы)")
    args = parser.parse_args()
    PORT = args.port
    PARTICIPANTS["catalog"] = args.catalog_url.rstrip("/")
    PARTICIPANTS["payment"] = args.payment_url.rstrip("/")
    PARTICIPANT_TIMEOUT = args.timeout
    DECISION_DELAY = args.decision_delay

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d [%(name)s] %(message)s",
                                           datefmt="%H:%M:%S"))
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    log.info("Order (координатор) запущен на %s:%d, catalog %s, payment %s, пауза перед фазой 2 %.1f с",
             args.host, PORT, PARTICIPANTS["catalog"], PARTICIPANTS["payment"], DECISION_DELAY)
    app.run(host=args.host, port=PORT, threaded=True)
