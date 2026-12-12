"""Guarded native helper fast paths; engine files remain unmodified."""

import ast
import hashlib
from pathlib import Path
import sys

HELPER_SHA256 = "f26125631fd39107c97b8df01c1d778781754a225c5b436efc96594b6b751870"


CONVERTER_SHA256 = "d4e7f9c2aaee4602b799fe8d37b521e4bb0a6efca7cf4d510c6c2e50cdbc39d0"
CONVERTER_NAMES = (
    "_JS_STRING_DELIMITERS", "_JS_QUOTE_KEYS_RE", "_JS_VOID_OR_UNDEFINED_RE",
    "_JS_DECIMAL_RE", "_JS_DECIMAL2_RE", "_JS_EXTRA_COMA_RE", "_JS_STRING_ESCAPE_RE",
    "_JSON_PASSTHROUGH_ESCAPES", "_j2p_process_escape", "_j2p_decimal", "_j2p_decimal2",
    "js_obj_str_to_json_str",
)


def verify_source(source):
    segments = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef):
            name = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        else:
            continue
        if name == "js_find_matching_bracket" or name in CONVERTER_NAMES:
            segments[name] = ast.get_source_segment(source, node)
    actual = hashlib.sha256(segments.get("js_find_matching_bracket", "").encode()).hexdigest()
    if actual != HELPER_SHA256:
        raise RuntimeError("Upstream bracket helper changed; review native parity before enabling")
    actual = hashlib.sha256("\n".join(segments.get(name, "") for name in CONVERTER_NAMES).encode()).hexdigest()
    if actual != CONVERTER_SHA256:
        raise RuntimeError("Upstream object converter changed; review native parity before enabling")


def install(runtime, *, convert_objects=True):
    import searxng_native

    verify_source(Path(runtime.utils.__file__).read_text())
    original = runtime.utils.js_find_matching_bracket
    original_converter = runtime.utils.js_obj_str_to_json_str
    if any(getattr(helper, "__native_bridge__", False) for helper in (original, original_converter)):
        raise RuntimeError("Native helper already installed")
    counts = {"native_calls": 0, "fallback_calls": 0, "json_native_calls": 0, "json_fallback_calls": 0}

    def object_to_json(js_obj_str):
        if type(js_obj_str) is str:
            try:
                result = searxng_native.compact_object_to_json(js_obj_str)
            except UnicodeEncodeError:
                result = None
            if result is not None:
                counts["json_native_calls"] += 1
                return result
        counts["json_fallback_calls"] += 1
        return original_converter(js_obj_str)

    def matching_bracket(text, start, open_char="{", close_char="}"):
        # ponytail: uncommon Python inputs use upstream; widen native support only after parity tests.
        if (
            type(text) is not str or type(start) is not int
            or type(open_char) is not str or len(open_char) != 1
            or type(close_char) is not str or len(close_char) != 1
            or not 0 <= start < len(text)
        ):
            counts["fallback_calls"] += 1
            return original(text, start, open_char, close_char)
        try:
            result = searxng_native.find_matching_bracket(text, start, open_char, close_char)
        except UnicodeEncodeError:
            counts["fallback_calls"] += 1
            return original(text, start, open_char, close_char)
        counts["native_calls"] += 1
        if result is None:
            raise ValueError(f"unbalanced {open_char}{close_char} starting at {start}")
        return result

    matching_bracket.__native_bridge__ = True
    object_to_json.__native_bridge__ = True
    aliases = []
    for name, module in tuple(sys.modules.items()):
        if name == "searx" or name.startswith("searx."):
            for attribute, value in tuple(vars(module).items()):
                if value is original:
                    setattr(module, attribute, matching_bracket)
                    aliases.append(f"{name}.{attribute}")
                elif convert_objects and value is original_converter:
                    setattr(module, attribute, object_to_json)
                    aliases.append(f"{name}.{attribute}")
    if "searx.utils.js_find_matching_bracket" not in aliases:
        raise RuntimeError("Upstream helper binding not found")
    return {"counts": counts, "aliases": sorted(aliases), "helper_sha256": HELPER_SHA256, "converter_sha256": CONVERTER_SHA256}
