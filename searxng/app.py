"""Private engine-only API. Upstream owns engine loading, HTTP and parsing."""

import json
import logging
import math
import os
from pathlib import Path
import secrets
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from flask import Flask, jsonify, request
from flask_babel import Babel
from config import load_config, TIME_RANGES

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("SEARXNG_SETTINGS_PATH", str(ROOT / "settings.yml"))

import searx

searx.init_settings()
logging.disable(logging.CRITICAL)
searx.settings["server"]["secret_key"] = os.environ.get("SEARXNG_SECRET") or secrets.token_hex(32)

from searx import utils
from native_bridge import install

NATIVE = install(SimpleNamespace(utils=utils))

from searx.data import get_cache
from searx.enginelib import ENGINES_CACHE, EngineCache
from searx.engines import engines
from searx.search import Search, initialize
from searx.search.models import EngineRef, SearchQuery
from searx.search.processors import PROCESSORS
from searx.settings_defaults import SXNG_LOCALE_TAGS

CONFIG = load_config()
SEARCH = CONFIG["search"]
if any(language not in SXNG_LOCALE_TAGS for language in SEARCH["languages"]):
    raise RuntimeError("Configured language missing from upstream locale tags")
ALLOWED = {kind: {name for category in CONFIG["category"] if category["kind"] == kind for name in category["engines"]}
           for kind in ("text", "images")}
SELECTED = ALLOWED["text"] | ALLOWED["images"]
ENGINE_SETTINGS = [entry for entry in searx.settings["engines"] if entry["name"] in SELECTED]
if {entry["name"] for entry in ENGINE_SETTINGS} != SELECTED:
    raise RuntimeError("Configured engine missing from upstream settings")
for database in (get_cache(), ENGINES_CACHE):
    database.connect().close()
initialize(ENGINE_SETTINGS, check_network=False, enable_metrics=False)
if set(engines) != SELECTED:
    raise RuntimeError("Configured engine failed to load")
for name in ALLOWED["images"]:
    if "images" not in engines[name].categories:
        raise RuntimeError("Image profile requires image engines")

TOKEN = os.environ.get("SEARXNG_TOKEN", "")
if len(TOKEN) < 32:
    raise RuntimeError("SEARXNG_TOKEN must contain at least 32 characters")
SLOTS = threading.BoundedSemaphore(8)
# ponytail: 30-minute cursors precede bundled token expiry; add per-engine TTLs only if needed.
CURSORS = EngineCache("private_search_cursors", expire=1800)
app = Flask(__name__)
Babel(app)
app.config["MAX_CONTENT_LENGTH"] = 16384


def safe_url(value):
    if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return None


@app.before_request
def authorize():
    supplied = request.headers.get("Authorization", "")
    if not secrets.compare_digest(supplied.encode(), ("Bearer " + TOKEN).encode()):
        return jsonify(error="unauthorized"), 401


@app.get("/healthz")
def health():
    pending = sorted(SELECTED - PROCESSORS.keys())
    return jsonify(
        ready=not pending, pending=pending, native=NATIVE["counts"],
        revision=os.environ.get("SEARXNG_REVISION", "development"),
        helper_sha256=NATIVE["helper_sha256"],
        converter_sha256=NATIVE["converter_sha256"],
    ), 503 if pending else 200


def unavailable(code, status, retry_after=0):
    response = jsonify(error="search source unavailable", code=code)
    response.status_code = status
    response.headers["X-Search-Error"] = code
    if retry_after > 0:
        response.headers["Retry-After"] = str(math.ceil(retry_after))
    return response


@app.post("/search")
def search():
    values = request.get_json(silent=True)
    if not isinstance(values, dict):
        return jsonify(error="invalid request"), 400
    query, engine, page, kind = (values.get(key) for key in ("query", "engine", "page", "kind"))
    language = values.get("language", SEARCH["language"])
    safesearch = values.get("safesearch", SEARCH["safe_search"])
    time_range = values.get("time_range", SEARCH["time_range"])
    try:
        query_bytes = len(query.encode("utf-8")) if isinstance(query, str) else 0
    except UnicodeEncodeError:
        return jsonify(error="invalid request"), 400
    if (
        not isinstance(query, str) or not query.strip() or query_bytes > 8192
        or not isinstance(engine, str) or engine not in SELECTED
        or type(page) is not int or not 1 <= page <= 10001
        or kind not in ("text", "images")
        or language not in SEARCH["languages"]
        or type(safesearch) is not int or safesearch not in range(3)
        or time_range not in TIME_RANGES
    ):
        return jsonify(error="invalid request"), 400
    if engine not in ALLOWED[kind]:
        return jsonify(error="engine category mismatch"), 400
    if engine not in PROCESSORS:
        return unavailable("busy", 503, 5)
    module = engines[engine]
    maximum = module.max_page or searx.settings["search"]["max_page"]
    if page > 1 and (not module.paging or (maximum and page > maximum)):
        return jsonify(results=[], exhausted=True)
    if not SLOTS.acquire(blocking=False):
        return unavailable("busy", 503, 5)
    try:
        category = "images" if kind == "images" else module.categories[0]
        cursor_identity = [os.environ.get("SEARXNG_CACHE_EPOCH", ""), engine, kind, query, language, safesearch, time_range]
        cursor_key = CURSORS.secret_hash(json.dumps([*cursor_identity, page]))
        engine_data = {} if page == 1 else CURSORS.get(cursor_key)
        if engine_data is None:
            return jsonify(error="pagination expired"), 409
        search_query = SearchQuery(query, [EngineRef(engine, category)], lang=language, safesearch=safesearch,
                                   time_range=time_range or None, pageno=page, timeout_limit=6, engine_data=engine_data)
        started = time.perf_counter()
        searcher = Search(search_query)
        searcher.start_time = started
        # ponytail: engine results only; add plugins/answerers only with an explicit API contract.
        searcher.search_standard()
        result = searcher.result_container
        if result.unresponsive_engines:
            errors = {entry.error_type for entry in result.unresponsive_engines}
            state = PROCESSORS[engine].suspended_status
            with state.lock:
                retry_after = max(0, state.suspend_end_time - time.perf_counter())
            if all(entry.suspended for entry in result.unresponsive_engines):
                return unavailable("suspended", 503, max(1, retry_after))
            for exception, code in (
                ("SearxEngineCaptchaException", "captcha"),
                ("SearxEngineTooManyRequestsException", "rate_limited"),
                ("SearxEngineAccessDeniedException", "access_denied"),
            ):
                if "searx.exceptions." + exception in errors:
                    return unavailable(code, 502, retry_after)
            return unavailable("timeout" if "timeout" in errors else "upstream_error",
                               504 if "timeout" in errors else 502, retry_after)
        rows = []
        ordered = result.get_ordered_results()
        for entry in ordered:
            row = entry.as_dict()
            url = safe_url((row.get("thumbnail_src") or row.get("img_src")) if kind == "images" else row.get("url"))
            if url:
                rows.append({"url": url, "title": str(row.get("title") or ""), "description": str(row.get("content") or "")})
        if ordered and not rows:
            return jsonify(error="unsupported result shape"), 502
        exhausted = not rows or not module.paging or bool(maximum and page >= maximum)
        if not exhausted:
            next_key = CURSORS.secret_hash(json.dumps([*cursor_identity, page + 1]))
            if not CURSORS.set(next_key, dict(result.engine_data)):
                return jsonify(error="cannot save pagination"), 503
        return jsonify(results=rows, exhausted=exhausted)
    except Exception:
        return jsonify(error="engine execution failed"), 502
    finally:
        SLOTS.release()
