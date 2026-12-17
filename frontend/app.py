
from flask import Flask, jsonify, request
import requests
import uuid
import os
import logging
import threading

app = Flask(__name__)

CATALOG_URLS = [
    url.strip()
    for url in os.getenv(
        "CATALOG_URLS",
        os.getenv("CATALOG_URL", "http://localhost:5001")
    ).split(",")
    if url.strip()
]

ORDER_URLS = [
    url.strip()
    for url in os.getenv(
        "ORDER_URLS",
        os.getenv("ORDER_URL", "http://localhost:5002")
    ).split(",")
    if url.strip()
]

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("FrontendService")

catalog_index = 0
order_index = 0

catalog_lock = threading.Lock()
order_lock = threading.Lock()
cache_lock = threading.Lock()

book_cache = {}
cache_versions = {}
blocked_books = {}
cache_epoch = 0

cache_stats = {
    "hits": 0,
    "misses": 0,
    "invalidations": 0
}


def get_catalog_url():
    global catalog_index

    with catalog_lock:
        url = CATALOG_URLS[catalog_index]
        catalog_index = (catalog_index + 1) % len(CATALOG_URLS)

    return url


def get_order_url():
    global order_index

    with order_lock:
        url = ORDER_URLS[order_index]
        order_index = (order_index + 1) % len(ORDER_URLS)

    return url


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "service": "Frontend Service",
        "status": "running"
    }), 200


@app.route("/search/<topic>", methods=["GET"])
def search(topic):
    try:
        url = get_catalog_url()
        response = requests.get(
            f"{url}/search/{topic}",
            timeout=5
        )

        return jsonify(response.json()), response.status_code

    except requests.RequestException:
        logger.exception("Catalog Service is unavailable")
        return jsonify({
            "error": "Catalog Service is unavailable"
        }), 503



@app.route("/info/<int:item_id>", methods=["GET"])
def info(item_id):

    with cache_lock:
        if item_id in blocked_books:
            return jsonify({
                "error": "Book update in progress"
            }), 503

        version = cache_versions.get(item_id, 0)
        epoch = cache_epoch

        if item_id in book_cache:
            cache_stats["hits"] += 1
            logger.info("Cache HIT: book_id=%d", item_id)
            return jsonify(book_cache[item_id]), 200

        cache_stats["misses"] += 1
        logger.info("Cache MISS: book_id=%d", item_id)

    try:
        url = get_catalog_url()

        response = requests.get(
            f"{url}/info/{item_id}",
            timeout=5
        )

        if response.status_code != 200:
            return jsonify(response.json()), response.status_code

        result = response.json()

        with cache_lock:
            if (
                item_id in blocked_books
                or cache_versions.get(item_id, 0) != version
                or cache_epoch != epoch
            ):
                return jsonify({
                    "error": "Book changed during read. Retry."
                }), 503

            book_cache[item_id] = result

            return jsonify(result), 200

    except requests.RequestException:
        return jsonify({
            "error": "Catalog Service is unavailable"
        }), 503


@app.route("/invalidate/<int:item_id>", methods=["POST"])
def invalidate(item_id):
    data = request.get_json(silent=True)

    if data is None:
        data = {}

    if not isinstance(data, dict):
        return jsonify({"error": "Invalid data"}), 400

    phase = data.get("phase", "manual")
    version = data.get("version")

    if phase not in ("manual", "begin", "end"):
        return jsonify({"error": "Invalid phase"}), 400

    if phase != "manual":
        if type(version) is not int or version < 1:
            return jsonify({"error": "Invalid version"}), 400

    with cache_lock:
        if phase == "begin":
            active = blocked_books.get(item_id)

            if active is not None and active > version:
                return jsonify({"error": "Older update version"}), 409

            if active != version:
                blocked_books[item_id] = version
                cache_stats["invalidations"] += 1

        elif phase == "end":
            active = blocked_books.get(item_id)

            if active is not None and active != version:
                return jsonify({"error": "Version mismatch"}), 409

            blocked_books.pop(item_id, None)

        else:
            cache_stats["invalidations"] += 1

        book_cache.pop(item_id, None)
        cache_versions[item_id] = cache_versions.get(item_id, 0) + 1

    logger.info(
        "Cache invalidation: book=%d phase=%s",
        item_id, phase
    )

    return jsonify({
        "message": "Cache invalidated successfully",
        "book_id": item_id,
        "phase": phase
    }), 200


@app.route("/cache/stats", methods=["GET"])
def cache_statistics():
    with cache_lock:
        return jsonify({
            "cached_books": len(book_cache),
            "hits": cache_stats["hits"],
            "misses": cache_stats["misses"],
            "invalidations": cache_stats["invalidations"]
        }), 200


@app.route("/cache/clear", methods=["POST"])
def clear_cache():
    global cache_epoch
    with cache_lock:
        cache_epoch += 1
        book_cache.clear()
        cache_stats["hits"] = 0
        cache_stats["misses"] = 0
        cache_stats["invalidations"] = 0

    logger.info("Cache cleared")

    return jsonify({
        "message": "Cache cleared successfully"
    }), 200



@app.route("/purchase/<int:item_id>", methods=["POST"])
def purchase(item_id):
    request_id = request.headers.get("Idempotency-Key") or uuid.uuid4().hex

    try:
        url = get_order_url()

        logger.info("Forwarding purchase to %s", url)

        response = requests.post(
            f"{url}/purchase/{item_id}",
            headers={"Idempotency-Key": request_id},
            timeout=75
        )

        result = response.json()
        result["request_id"] = request_id

        return jsonify(result), response.status_code

    except requests.RequestException:
        logger.exception("Purchase outcome unknown")

        return jsonify({
            "error": "Purchase outcome unknown. Retry with the same request ID.",
            "request_id": request_id
        }), 503


if __name__ == "__main__":
    logger.info("Frontend Service is starting...")
    app.run(host="0.0.0.0", port=5000, threaded=True)
