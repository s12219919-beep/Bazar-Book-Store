from flask import Flask, request, jsonify
from database import get_connection, initialize_database
import logging
import os
import requests
import math
import json
import threading
from functools import wraps




app = Flask(__name__)

REPLICA_ID = os.getenv("REPLICA_ID", "1")

PRIMARY_URL = os.getenv(
    "CATALOG_PRIMARY_URL", "http://catalog1:5001"
)

SECONDARY_URL = os.getenv(
    "CATALOG_SECONDARY_URL", "http://catalog2:5001"
)


FRONTEND_URL = os.getenv(
    "FRONTEND_URL", "http://frontend:5000"

)
# Display service logs in the terminal
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("CatalogService")
write_lock = threading.RLock()


# Initialize the database
initialize_database()
def invalidate_frontend_cache(item_id, phase, version):
    try:
        response = requests.post(
            f"{FRONTEND_URL}/invalidate/{item_id}",
            json={"phase": phase, "version": version},
            timeout=5
        )

        if response.status_code != 200:
            logger.error(
                "Cache invalidation failed for book %d",
                item_id
            )
            return False

        logger.info(
            "Cache invalidated for book %d",
            item_id
        )
        return True

    except requests.RequestException:
        logger.exception("Frontend cache service is unavailable")
        return False


# Receive updates from the primary replica
@app.route("/internal/replicate/<int:item_id>", methods=["PUT"])
def apply_replication(item_id):
    if REPLICA_ID != "2":
        return jsonify({
            "error": "Only the backup accepts replication"
        }), 403

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "Invalid data"}), 400

    quantity = data.get("quantity")
    price = data.get("price")
    version = data.get("version")

    if type(quantity) is not int or quantity < 0:
        return jsonify({"error": "Invalid quantity"}), 400

    if type(version) is not int or version < 1:
        return jsonify({"error": "Invalid version"}), 400

    if type(price) not in (int, float):
        return jsonify({"error": "Invalid price"}), 400

    if not math.isfinite(price) or price < 0:
        return jsonify({"error": "Invalid price"}), 400

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        state = conn.execute(
            "SELECT version FROM replication_state WHERE item_id = ?",
            (item_id,)
        ).fetchone()

        book = conn.execute(
            "SELECT quantity, price FROM books WHERE id = ?",
            (item_id,)
        ).fetchone()

        if state is None or book is None:
            return jsonify({"error": "Book not found"}), 404

        current_version = state["version"]

        # Repeated requests must not apply an update twice
        if version == current_version:
            if book["quantity"] == quantity and book["price"] == price:
                return jsonify({
                    "message": "Update already replicated",
                    "version": version
                }), 200

            return jsonify({
                "error": "Conflicting data for the same version"
            }), 409

        if version != current_version + 1:
            return jsonify({
                "error": "Unexpected replication version",
                "current_version": current_version
            }), 409

        conn.execute(
            "UPDATE books SET quantity = ?, price = ? WHERE id = ?",
            (quantity, price, item_id)
        )

        conn.execute(
            """UPDATE replication_state
               SET version = ?, pending = 0
               WHERE item_id = ?""",
            (version, item_id)
        )

        conn.commit()

        logger.info(
            "Replica %s synchronized book %d, version %d",
            REPLICA_ID, item_id, version
        )

        return jsonify({
            "message": "Replication successful",
            "version": version
        }), 200

    except Exception:
        conn.rollback()
        logger.exception("Replication failed")

        return jsonify({
            "error": "Replication failed"
        }), 500

    finally:
        conn.close()



# Read the replication versions from the local database
def get_replication_state():
    conn = get_connection()

    try:
        rows = conn.execute(
            "SELECT item_id, version, pending FROM replication_state"
        ).fetchall()

        versions = {
            str(row["item_id"]): row["version"]
            for row in rows
        }

        pending = any(row["pending"] for row in rows)

        return versions, pending

    finally:
        conn.close()


# Report committed versions from the primary
@app.route("/internal/versions", methods=["GET"])
def replication_versions():
    if REPLICA_ID != "1":
        return jsonify({"error": "Primary required"}), 403

    with write_lock:
        versions, pending = get_replication_state()

        if pending:
            return jsonify({
                "error": "Replication is pending"
            }), 503

        return jsonify({"versions": versions}), 200


# Prevent reads of inconsistent replica data
def consistent_read(function):
    @wraps(function)
    def wrapper(*args, **kwargs):

        if REPLICA_ID == "1":
            with write_lock:
                versions, pending = get_replication_state()

                if pending:
                    return jsonify({
                        "error": "Replication is pending"
                    }), 503

                return function(*args, **kwargs)

        before, pending = get_replication_state()

        result = function(*args, **kwargs)

        after, pending_after = get_replication_state()

        if pending or pending_after or before != after:
            return jsonify({
                "error": "Replica changed during read"
            }), 503

        try:
            response = requests.get(
                f"{PRIMARY_URL}/internal/versions",
                timeout=5
            )

            if response.status_code != 200:
                return jsonify({
                    "error": "Primary consistency check failed"
                }), 503

            if response.json().get("versions") != after:
                return jsonify({
                    "error": "Replica is not synchronized"
                }), 503

            return result

        except requests.RequestException:
            return jsonify({
                "error": "Cannot verify replica consistency"
            }), 503

    return wrapper


# Health check endpoint
@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "service": "Catalog Service",
        "status": "running"
    }), 200


# Search books by topic
@app.route("/search/<string:topic>", methods=["GET"])
@consistent_read
def search_books(topic):
    conn = get_connection()

    books = conn.execute(
        """
        SELECT id, title
        FROM books
        WHERE LOWER(topic) = LOWER(?)
        ORDER BY id
        """,
        (topic,)
    ).fetchall()

    conn.close()

    results = [
        {"id": book["id"], "title": book["title"]}
        for book in books
    ]

    logger.info("Search request: topic=%s, results=%d",
                topic, len(results))

    return jsonify(results), 200


# Get complete information about one book
@app.route("/info/<int:item_id>", methods=["GET"])
@consistent_read
def book_info(item_id):
    conn = get_connection()

    book = conn.execute(
        """
        SELECT id, title, topic, quantity, price
        FROM books
        WHERE id = ?
        """,
        (item_id,)
    ).fetchone()

    conn.close()

    if book is None:
        return jsonify({"error": "Book not found"}), 404

    result = {
        "id": book["id"],
        "title": book["title"],
        "topic": book["topic"],
        "quantity": book["quantity"],
        "price": book["price"]
    }

    logger.info("Info request: item_id=%d", item_id)

    return jsonify(result), 200


# Query catalog by topic or item
@app.route("/query", methods=["GET"])
@consistent_read
def query_catalog():
    topic = request.args.get("topic")
    item_id = request.args.get("item")

    if topic and item_id:
        return jsonify({
            "error": "Provide topic or item, not both"
        }), 400

    if topic:
        conn = get_connection()

        books = conn.execute(
            """
            SELECT id, title, topic, quantity, price
            FROM books
            WHERE LOWER(topic) = LOWER(?)
            ORDER BY id
            """,
            (topic,)
        ).fetchall()

        conn.close()

        return jsonify([dict(book) for book in books]), 200

    if item_id:
        try:
            item_id = int(item_id)
        except ValueError:
            return jsonify({
                "error": "Invalid item number"
            }), 400

        conn = get_connection()

        book = conn.execute(
            "SELECT * FROM books WHERE id = ?",
            (item_id,)
        ).fetchone()

        conn.close()

        if book is None:
            return jsonify({
                "error": "Book not found"
            }), 404

        return jsonify(dict(book)), 200

    return jsonify({
        "error": "Provide a topic or item parameter"
    }), 400



# Complete a pending synchronous replication
def finish_replication(conn, item_id, quantity, price, version):
    try:
        response = requests.put(
            f"{SECONDARY_URL}/internal/replicate/{item_id}",
            json={
                "quantity": quantity,
                "price": price,
                "version": version
            },
            timeout=5
        )

        if response.status_code != 200:
            logger.error("Backup replication failed")
            return False

        if response.json().get("version") != version:
            return False

        if not invalidate_frontend_cache(item_id, "end", version):
            return False

        conn.execute(
            """UPDATE replication_state
               SET pending = 0
               WHERE item_id = ? AND version = ?""",
            (item_id, version)
        )

        conn.commit()

        logger.info(
            "Replication completed: book=%d version=%d",
            item_id, version
        )

        return True

    except (requests.RequestException, ValueError):
        logger.exception("Replication unavailable")
        return False


# Update price or stock through the primary
@app.route("/update/<int:item_id>", methods=["PUT"])
def update_book(item_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required"}), 400

    request_id = request.headers.get("Idempotency-Key")

    if request_id and len(request_id) > 128:
        return jsonify({"error": "Invalid request ID"}), 400

    payload = json.dumps(data, sort_keys=True)

    # Forward writes received by Catalog 2 to Catalog 1
    if REPLICA_ID == "2":
        try:
            response = requests.put(
                f"{PRIMARY_URL}/update/{item_id}",
                json=data,
                headers={"Idempotency-Key": request_id}
                if request_id else {},
                timeout=25
            )

            return jsonify(response.json()), response.status_code

        except requests.RequestException:
            return jsonify({
                "error": "Primary unavailable or update outcome unknown"
            }), 503

    with write_lock:
        conn = get_connection()
        frozen = False
        committed = False

        try:
            conn.execute("BEGIN IMMEDIATE")

            book = conn.execute(
                "SELECT * FROM books WHERE id = ?",
                (item_id,)
            ).fetchone()

            state = conn.execute(
                "SELECT * FROM replication_state WHERE item_id = ?",
                (item_id,)
            ).fetchone()

            if book is None or state is None:
                return jsonify({"error": "Book not found"}), 404

            if request_id:
                operation = conn.execute(
                    """SELECT * FROM catalog_operations
                       WHERE request_id = ?""",
                    (request_id,)
                ).fetchone()

                if operation is not None:
                    if (
                        operation["item_id"] != item_id
                        or operation["payload"] != payload
                    ):
                        return jsonify({
                            "error": "Request ID already used"
                        }), 409

                    previous = json.loads(
                        operation["result_json"]
                    )

                    previous_version = operation["version"]

                    if state["version"] < previous_version:
                        return jsonify({
                            "error": "Invalid replication state"
                        }), 503

                    if (
                        state["pending"]
                        and state["version"] == previous_version
                    ):
                        conn.rollback()

                        if not invalidate_frontend_cache(
                            item_id, "begin", previous_version
                        ):
                            return jsonify({
                                "error": "Recovery invalidation failed"
                            }), 503

                        if not finish_replication(
                            conn,
                            item_id,
                            previous["quantity"],
                            previous["price"],
                            previous_version
                        ):
                            return jsonify({
                                "error": "Replication still pending"
                            }), 503

                    return jsonify({
                        "message": "Book updated successfully",
                        "book": previous
                    }), 200

            if state["pending"]:
                return jsonify({
                    "error": "Previous update requires recovery"
                }), 503

            quantity = book["quantity"]
            price = book["price"]

            if set(data) == {"price"}:
                try:
                    price = float(data["price"])
                except (ValueError, TypeError, OverflowError):
                    return jsonify({"error": "Invalid price"}), 400

                if not math.isfinite(price) or price < 0:
                    return jsonify({"error": "Invalid price"}), 400

            elif set(data) == {"quantity_change"}:
                change = data["quantity_change"]

                if type(change) is not int:
                    return jsonify({
                        "error": "Quantity change must be an integer"
                    }), 400

                quantity += change

                if quantity < 0:
                    return jsonify({
                        "error": "Book is out of stock",
                        "message": "Purchase failed"
                    }), 409

            else:
                return jsonify({
                    "error": "Provide price or quantity_change"
                }), 400

            version = state["version"] + 1

            # Invalidate and block cached data before writing
            if not invalidate_frontend_cache(item_id, "begin", version):
                invalidate_frontend_cache(item_id, "end", version)
                return jsonify({
                    "error": "Invalidation failed. No database update."
                }), 503

            frozen = True

            # Persist the local update and pending replication together
            conn.execute(
                "UPDATE books SET quantity = ?, price = ? WHERE id = ?",
                (quantity, price, item_id)
            )

            conn.execute(
                """UPDATE replication_state
                   SET version = ?, pending = 1
                   WHERE item_id = ?""",
                (version, item_id)
            )

            result = dict(book)
            result["quantity"] = quantity
            result["price"] = price

            if request_id:
                conn.execute(
                    """INSERT INTO catalog_operations
                       (request_id, item_id, payload, result_json, version)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        request_id,
                        item_id,
                        payload,
                        json.dumps(result),
                        version
                    )
                )

            conn.commit()
            committed = True

            # Wait for the backup acknowledgement
            if not finish_replication(
                conn, item_id, quantity, price, version
            ):
                return jsonify({
                    "error": "Update pending replication. Do not retry purchase.",
                    "version": version
                }), 503

            return jsonify({
                "message": "Book updated successfully",
                "book": result
            }), 200

        except Exception:
            conn.rollback()

            if frozen and not committed:
                invalidate_frontend_cache(item_id, "end", version)

            logger.exception("Database update failed")

            return jsonify({
                "error": "Database update failed or outcome uncertain"
            }), 500

        finally:
            conn.close()


# Retry a pending replication without repeating the purchase
@app.route("/internal/recover/<int:item_id>", methods=["POST"])
def recover_replication(item_id):
    if REPLICA_ID != "1":
        return jsonify({"error": "Recovery requires primary"}), 403

    with write_lock:
        conn = get_connection()

        try:
            state = conn.execute(
                "SELECT * FROM replication_state WHERE item_id = ?",
                (item_id,)
            ).fetchone()

            book = conn.execute(
                "SELECT * FROM books WHERE id = ?",
                (item_id,)
            ).fetchone()

            if state is None or book is None:
                return jsonify({"error": "Book not found"}), 404

            if not state["pending"]:
                return jsonify({"message": "No pending replication"}), 200

            version = state["version"]

            if not invalidate_frontend_cache(item_id, "begin", version):
                return jsonify({"error": "Invalidation failed"}), 503

            if not finish_replication(
                conn,
                item_id,
                book["quantity"],
                book["price"],
                version
            ):
                return jsonify({"error": "Recovery unsuccessful"}), 503

            return jsonify({
                "message": "Replication recovered",
                "version": version
            }), 200

        finally:
            conn.close()


if __name__ == "__main__":
    logger.info("Catalog Service is starting...")
    app.run(host="0.0.0.0", port=5001, threaded=True)
