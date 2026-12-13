"""Shared TOML contract; upstream validates engine names and locale tags."""

import os
from pathlib import Path
import re
import tomllib
import unicodedata

TIME_RANGES = ("", "day", "week", "month", "year")
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "private-search.toml"


def valid_text(value, maximum):
    return (isinstance(value, str) and bool(value.strip())
            and len(value.encode("utf-8")) <= maximum
            and not any(unicodedata.category(char) == "Cc" for char in value))


def parse_config(source):
    config = tomllib.loads(source)
    if set(config) != {"search", "category"}:
        raise ValueError("Configure search and category tables")
    settings, categories = config["search"], config["category"]
    if not isinstance(settings, dict) or set(settings) - {"language", "languages", "safe_search", "time_range"}:
        raise ValueError("Invalid search settings")
    languages = settings.get("languages")
    settings.setdefault("time_range", "")
    if (not isinstance(languages, list) or not 1 <= len(languages) <= 32
            or any(not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,35}", tag) or tag == "auto" for tag in languages)
            or len(set(languages)) != len(languages)
            or settings.get("language") not in languages
            or type(settings.get("safe_search")) is not int or settings["safe_search"] not in range(3)
            or settings["time_range"] not in TIME_RANGES):
        raise ValueError("Invalid search defaults or language allowlist")
    if not isinstance(categories, list) or not 1 <= len(categories) <= 16:
        raise ValueError("Configure 1..16 categories")
    ids, labels = set(), set()
    for category in categories:
        if not isinstance(category, dict) or set(category) - {"id", "label", "kind", "programmer_boost", "engines"}:
            raise ValueError("Invalid category fields")
        category.setdefault("kind", "text")
        category.setdefault("programmer_boost", False)
        names = category.get("engines")
        if (not isinstance(category.get("id"), str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", category["id"])
                or category["id"] in ids or not valid_text(category.get("label"), 64) or category["label"] in labels
                or category["kind"] not in ("text", "images") or type(category["programmer_boost"]) is not bool
                or (category["kind"] == "images" and category["programmer_boost"])
                or not isinstance(names, list) or not 1 <= len(names) <= 16
                or any(not valid_text(name, 128) for name in names) or len(set(names)) != len(names)):
            raise ValueError("Invalid category: use unique IDs, labels and 1..16 engine names")
        ids.add(category["id"])
        labels.add(category["label"])
    if not any(category["id"] == "general" and category["kind"] == "text" for category in categories):
        raise ValueError("A general text category is required")
    return config


def load_config():
    if "SEARXNG_PROFILES" in os.environ:
        raise ValueError("SEARXNG_PROFILES was replaced by PRIVATE_SEARCH_CONFIG (TOML)")
    return parse_config(Path(os.environ.get("PRIVATE_SEARCH_CONFIG", DEFAULT_PATH)).read_text(encoding="utf-8"))
