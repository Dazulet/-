import argparse
import logging
import sys
import threading

from flask import Flask, jsonify, request

app = Flask(__name__)
app.json.ensure_ascii = False
app.json.sort_keys = False

PORT = 5004
accounts = {1: {"user_id": 1, "balance": 50000}}
transactions = {}
lock = threading.Lock()
log = logging.getLogger("PAYMENT")


def error(status, message):
    return jsonify({"error": message}), status


def is_positive_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def reserved(user_id):
    return sum(t["amount"] for t in transactions.values()
               if t["user_id"] == user_id and t["state"] == "PREPARED")


def account_view(user_id):
    account = accounts[user_id]
    held = reserved(user_id)
    return dict(account, reserved=held, available=account["balance"] - held)


def tx_id_from(data):
    tx = data.get("transaction_id") if isinstance(data, dict) else None
    return tx if isinstance(tx, str) and tx.strip() else None


@app.get("/")
@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "payment", "role": "participant", "port": PORT})


@app.get("/accounts/<int:user_id>")
def get_account(user_id):
    with lock:
        if user_id not in accounts:
            return error(404, "Счёт пользователя %d не найден" % user_id)
        return jsonify(account_view(user_id))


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
    user_id = data.get("user_id")
    amount = data.get("amount")
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return error(400, "user_id должен быть целым числом больше 0")
    if not is_positive_number(amount):
        return error(400, "amount должен быть положительным числом")

    with lock:
        if tx in transactions:
            t = transactions[tx]
            vote = "YES" if t["state"] in ("PREPARED", "COMMITTED") else "NO"
            log.info("%s PREPARE повторно -> %s (состояние %s)", tx, vote, t["state"])
            return jsonify({"transaction_id": tx, "vote": vote, "state": t["state"]})

        if user_id not in accounts:
            transactions[tx] = {"user_id": user_id, "amount": amount, "state": "VOTED_NO"}
            reason = "счёта пользователя %d нет" % user_id
            log.info("%s PREPARE user=%d amount=%s -> NO (%s)", tx, user_id, amount, reason)
            return jsonify({"transaction_id": tx, "vote": "NO", "reason": reason})

        before = account_view(user_id)
        if before["available"] < amount:
            transactions[tx] = {"user_id": user_id, "amount": amount, "state": "VOTED_NO"}
            reason = "нужно %s, доступно %s" % (amount, before["available"])
            log.info("%s PREPARE user=%d amount=%s -> NO (%s)", tx, user_id, amount, reason)
            return jsonify({"transaction_id": tx, "vote": "NO", "reason": reason,
                            "account": before})

        transactions[tx] = {"user_id": user_id, "amount": amount, "state": "PREPARED"}
        after = account_view(user_id)
    log.info("%s PREPARE user=%d amount=%s -> YES, резерв %s (balance=%s не меняется, reserved=%s, available=%s)",
             tx, user_id, amount, amount, after["balance"], after["reserved"], after["available"])
    return jsonify({"transaction_id": tx, "vote": "YES", "account": after})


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
        account = accounts[t["user_id"]]
        old_balance = account["balance"]
        account["balance"] -= t["amount"]
        t["state"] = "COMMITTED"
        view = account_view(t["user_id"])
    log.info("%s COMMIT -> резерв применён: balance %s -> %s, reserved=%s -> ACK",
             tx, old_balance, view["balance"], view["reserved"])
    return jsonify({"transaction_id": tx, "status": "ACK", "state": "COMMITTED", "account": view})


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
            view = account_view(t["user_id"])
            log.info("%s ABORT -> резерв %s снят: balance=%s, reserved=%s, available=%s -> ACK",
                     tx, t["amount"], view["balance"], view["reserved"], view["available"])
            return jsonify({"transaction_id": tx, "status": "ACK", "state": "ABORTED",
                            "released": t["amount"], "account": view})
        if t is None:
            transactions[tx] = {"user_id": None, "amount": 0, "state": "ABORTED"}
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
    parser = argparse.ArgumentParser(description="Payment Service — участник 2PC")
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

    log.info("Payment (участник 2) запущен на %s:%d, счёт: %s", args.host, PORT, accounts[1])
    app.run(host=args.host, port=PORT, threaded=True)
