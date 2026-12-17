from flask import Flask, jsonify, request
import requests
import os
import logging
import threading
import json
import uuid
import hashlib
import re

from datetime import datetime, timezone
from database import initialize_database, get_connection

app = Flask(__name__)

REPLICA_ID = os.getenv("REPLICA_ID", "1")

CATALOG_URL = os.getenv(
    "CATALOG_URL", "http://catalog1:5001"
)

PRIMARY_URL = os.getenv(
    "ORDER_PRIMARY_URL", "http://order1:5002"
)

SECONDARY_URL = os.getenv(
    "ORDER_SECONDARY_URL", "http://order2:5002"
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("OrderService")

order_lock = threading.RLock()

initialize_database()


def error_response(message, request_id, status=503):
    return jsonify({
        "error": message,
        "request_id": request_id
    }), status


def backup_available():
    try:
        response = requests.get(
            f"{SECONDARY_URL}/health",
            timeout=3
        )

        return response.status_code == 200

    except requests.RequestException:
        return False


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "service": "Order Service",
        "replica": REPLICA_ID,
        "status": "running"
    }), 200


# Receive an order from the primary
@app.route("/internal/replicate-order", methods=["POST"])
def replicate_order():
    if REPLICA_ID != "2":
        return jsonify({
            "error": "Backup replica required"
        }), 403

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "Invalid data"}), 400

    order = data.get("order")
    request_id = data.get("request_id")
    result = data.get("result")

    fields = {
        "id", "book_id", "book_title",
        "price", "created_at"
    }

    if (
        not isinstance(order, dict)
        or set(order) != fields
        or not isinstance(request_id, str)
        or not isinstance(result, dict)
    ):
        return jsonify({"error": "Invalid order data"}), 400

    if (
        result.get("order_id") != order["id"]
        or result.get("request_id") != request_id
    ):
        return jsonify({"error": "Invalid order identity"}), 400

    result_json = json.dumps(result, sort_keys=True)

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        existing_order = conn.execute(
            "SELECT * FROM orders WHERE id = ?",
            (order["id"],)
        ).fetchone()

        existing_request = conn.execute(
            """SELECT * FROM purchase_requests
               WHERE request_id = ?""",
            (request_id,)
        ).fetchone()

        if existing_order or existing_request:
            if (
                existing_order is not None
                and existing_request is not None
                and dict(existing_order) == order
                and existing_request["order_id"] == order["id"]
                and existing_request["stage"] == "completed"
                and existing_request["response_json"] == result_json
            ):
                return jsonify({
                    "message": "Order already replicated",
                    "order_id": order["id"]
                }), 200

            return jsonify({
                "error": "Conflicting replicated order"
            }), 409

        conn.execute(
            """INSERT INTO orders
               (id, book_id, book_title, price, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                order["id"],
                order["book_id"],
                order["book_title"],
                order["price"],
                order["created_at"]
            )
        )

        conn.execute(
            """INSERT INTO purchase_requests
               (request_id, book_id, stage, order_id,
                response_json, status_code)
               VALUES (?, ?, 'completed', ?, ?, 200)""",
            (
                request_id,
                order["book_id"],
                order["id"],
                result_json
            )
        )

        conn.commit()

        logger.info(
            "Order replicated: order_id=%d",
            order["id"]
        )

        return jsonify({
            "message": "Order replicated successfully",
            "order_id": order["id"]
        }), 200

    except Exception:
        conn.rollback()
        logger.exception("Order replication failed")

        return jsonify({
            "error": "Order replication failed"
        }), 500

    finally:
        conn.close()


# Process or resume a purchase on Order 1
def process_purchase(item_id, request_id):
    with order_lock:
        conn = get_connection()

        try:
            operation = conn.execute(
                """SELECT * FROM purchase_requests
                   WHERE request_id = ?""",
                (request_id,)
            ).fetchone()

            if operation is not None:
                if operation["book_id"] != item_id:
                    return error_response(
                        "Request ID already used",
                        request_id,
                        409
                    )

                if operation["stage"] in ("completed", "failed"):
                    return jsonify(
                        json.loads(operation["response_json"])
                    ), operation["status_code"]

            else:
                pending = conn.execute(
                    """SELECT request_id
                       FROM purchase_requests
                       WHERE stage IN
                       ('stock_pending', 'replica_pending')
                       LIMIT 1"""
                ).fetchone()

                if pending:
                    return jsonify({
                        "error": "Previous purchase requires recovery",
                        "request_id": request_id,
                        "pending_request_id": pending["request_id"]
                    }), 503

                if not backup_available():
                    return error_response(
                        "Order backup unavailable. Stock unchanged.",
                        request_id
                    )

                conn.execute(
                    """INSERT INTO purchase_requests
                       (request_id, book_id, stage)
                       VALUES (?, ?, 'stock_pending')""",
                    (request_id, item_id)
                )

                conn.commit()

            operation = conn.execute(
                """SELECT * FROM purchase_requests
                   WHERE request_id = ?""",
                (request_id,)
            ).fetchone()

            # Update stock exactly once per request ID
            if operation["stage"] == "stock_pending":

                if not backup_available():
                    return error_response(
                        "Order backup unavailable",
                        request_id
                    )

                response = requests.put(
                    f"{CATALOG_URL}/update/{item_id}",
                    json={"quantity_change": -1},
                    headers={
                        "Idempotency-Key": f"order:{request_id}"
                    },
                    timeout=30
                )

                if response.status_code in (404, 409):
                    result = response.json()
                    result["request_id"] = request_id

                    conn.execute(
                        """UPDATE purchase_requests
                           SET stage = 'failed',
                               response_json = ?,
                               status_code = ?
                           WHERE request_id = ?""",
                        (
                            json.dumps(result, sort_keys=True),
                            response.status_code,
                            request_id
                        )
                    )

                    conn.commit()

                    return jsonify(result), response.status_code

                if response.status_code != 200:
                    return error_response(
                        "Catalog update pending or unavailable",
                        request_id
                    )

                book = response.json()["book"]

                created_at = datetime.now(
                    timezone.utc
                ).isoformat(timespec="seconds")

                cursor = conn.execute(
                    """INSERT INTO orders
                       (book_id, book_title, price, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (
                        book["id"],
                        book["title"],
                        book["price"],
                        created_at
                    )
                )

                order_id = cursor.lastrowid

                result = {
                    "message": "Purchase successful",
                    "request_id": request_id,
                    "order_id": order_id,
                    "book": book["title"],
                    "price": book["price"],
                    "remaining_quantity": book["quantity"]
                }

                conn.execute(
                    """UPDATE purchase_requests
                       SET stage = 'replica_pending',
                           order_id = ?,
                           response_json = ?
                       WHERE request_id = ?""",
                    (
                        order_id,
                        json.dumps(result, sort_keys=True),
                        request_id
                    )
                )

                conn.commit()

            # Replicate the saved order
            operation = conn.execute(
                """SELECT * FROM purchase_requests
                   WHERE request_id = ?""",
                (request_id,)
            ).fetchone()

            order = conn.execute(
                "SELECT * FROM orders WHERE id = ?",
                (operation["order_id"],)
            ).fetchone()

            result = json.loads(operation["response_json"])

            response = requests.post(
                f"{SECONDARY_URL}/internal/replicate-order",
                json={
                    "request_id": request_id,
                    "order": dict(order),
                    "result": result
                },
                timeout=5
            )

            if (
                response.status_code != 200
                or response.json().get("order_id") != order["id"]
            ):
                return error_response(
                    "Order saved but replication pending",
                    request_id
                )

            conn.execute(
                """UPDATE purchase_requests
                   SET stage = 'completed',
                       status_code = 200
                   WHERE request_id = ?""",
                (request_id,)
            )

            conn.commit()

            logger.info(
                "Purchase completed: order_id=%d",
                order["id"]
            )

            return jsonify(result), 200

        except Exception:
            conn.rollback()
            logger.exception("Purchase pending or failed")

            return error_response(
                "Purchase outcome pending. Reuse the same request ID.",
                request_id
            )

        finally:
            conn.close()


@app.route("/purchase/<int:item_id>", methods=["POST"])
def purchase(item_id):

    request_id = (
        request.headers.get("Idempotency-Key")
        or uuid.uuid4().hex
    )

    if not re.fullmatch(
        r"[A-Za-z0-9._-]{1,100}", request_id
    ):
        return error_response(
            "Invalid request ID",
            request_id,
            400
        )

    logger.info(
        "Purchase received by replica %s: request_id=%s",
        REPLICA_ID, request_id
    )

    if REPLICA_ID == "2":
        try:
            response = requests.post(
                f"{PRIMARY_URL}/purchase/{item_id}",
                headers={"Idempotency-Key": request_id},
                timeout=60
            )

            return jsonify(response.json()), response.status_code

        except requests.RequestException:
            return error_response(
                "Primary order service unavailable",
                request_id
            )

    return process_purchase(item_id, request_id)


# Resume without creating another purchase
@app.route("/internal/recover-order/<request_id>", methods=["POST"])
def recover_order(request_id):
    if REPLICA_ID != "1":
        return jsonify({
            "error": "Primary required"
        }), 403

    conn = get_connection()

    try:
        operation = conn.execute(
            """SELECT book_id FROM purchase_requests
               WHERE request_id = ?""",
            (request_id,)
        ).fetchone()

    finally:
        conn.close()

    if operation is None:
        return jsonify({"error": "Request not found"}), 404

    return process_purchase(
        operation["book_id"], request_id
    )


def read_orders():
    conn = get_connection()

    try:
        rows = conn.execute(
            "SELECT * FROM orders ORDER BY id"
        ).fetchall()

        pending = conn.execute(
            """SELECT 1 FROM purchase_requests
               WHERE stage IN
               ('stock_pending', 'replica_pending')
               LIMIT 1"""
        ).fetchone()

        return [dict(row) for row in rows], pending is not None

    finally:
        conn.close()


def orders_digest(orders):
    content = json.dumps(
        orders, sort_keys=True
    ).encode()

    return hashlib.sha256(content).hexdigest()


@app.route("/internal/orders-digest", methods=["GET"])
def primary_digest():
    if REPLICA_ID != "1":
        return jsonify({"error": "Primary required"}), 403

    with order_lock:
        orders, pending = read_orders()

        if pending:
            return jsonify({
                "error": "Purchase pending"
            }), 503

        return jsonify({
            "digest": orders_digest(orders)
        }), 200


@app.route("/orders", methods=["GET"])
def list_orders():
    if REPLICA_ID == "1":
        with order_lock:
            orders, pending = read_orders()

            if pending:
                return jsonify({
                    "error": "Purchase pending"
                }), 503

            return jsonify(orders), 200

    orders, pending = read_orders()

    if pending:
        return jsonify({
            "error": "Purchase pending"
        }), 503

    try:
        response = requests.get(
            f"{PRIMARY_URL}/internal/orders-digest",
            timeout=5
        )

        if (
            response.status_code != 200
            or response.json().get("digest")
            != orders_digest(orders)
        ):
            return jsonify({
                "error": "Orders are not synchronized"
            }), 503

        return jsonify(orders), 200

    except requests.RequestException:
        return jsonify({
            "error": "Cannot verify order consistency"
        }), 503


if __name__ == "__main__":
    logger.info("Order Replica %s starting", REPLICA_ID)
    app.run(host="0.0.0.0", port=5002, threaded=True)
