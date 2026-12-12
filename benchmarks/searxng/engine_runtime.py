"""Unmodified SearXNG response parsers, optionally compiled by Nuitka."""

import searx

searx.init_settings()

from searx import extended_types, utils
from searx.engines import brave, github


ENGINES = {"brave": brave, "github": github}
MAX_BODY_BYTES = 8 * 1024 * 1024


def compilation_status():
    return {
        module.__name__: hasattr(module, "__compiled__")
        for module in (searx, utils, extended_types, brave, github)
    }


def parse(engine, category, body):
    if engine not in ENGINES:
        raise ValueError(f"Unsupported engine: {engine}")
    if not isinstance(body, bytes) or len(body) > MAX_BODY_BYTES:
        raise ValueError("Response must be bytes, at most 8 MiB")
    if category not in ("search", "images") or (engine == "github" and category != "search"):
        raise ValueError(f"Unsupported category: {category}")
    response = extended_types.SXNG_Response()
    response.content = body
    response.status_code = 200
    response.encoding = "utf-8"
    response.url = (
        f"https://search.brave.com/{category}?q=fixture"
        if engine == "brave"
        else "https://api.github.com/search/repositories?q=fixture"
    )
    # ponytail: single-threaded benchmark; use isolated engine instances before concurrent serving.
    if engine == "brave":
        brave.brave_category = category
    return ENGINES[engine].response(response)
