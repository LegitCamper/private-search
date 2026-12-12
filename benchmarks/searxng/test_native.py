"""Deterministic differential checks against the pinned upstream implementation."""

import argparse
import itertools
import json
from pathlib import Path
import random
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "searxng"))
from native_bridge import CONVERTER_NAMES, install, verify_source


def outcome(function, arguments):
    try:
        result = function(*arguments)
        return (type(result).__name__, result)
    except Exception as error:
        return (type(error).__name__, str(error))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-dir", type=Path, required=True)
    parser.add_argument("--compiled-dir", type=Path)
    arguments = parser.parse_args()
    sys.path.insert(0, str(arguments.native_dir.resolve()))
    if arguments.compiled_dir:
        sys.path.insert(0, str(arguments.compiled_dir.resolve()))
    import engine_runtime as runtime

    assert all(value == bool(arguments.compiled_dir) for value in runtime.compilation_status().values())
    original = runtime.utils.js_find_matching_bracket
    original_converter = runtime.utils.js_obj_str_to_json_str
    source = Path(runtime.utils.__file__).read_text()
    try:
        verify_source(source.replace('depth = 0', 'depth = 1'))
    except RuntimeError:
        pass
    else:
        raise AssertionError("Changed upstream helper accepted")
    for name in CONVERTER_NAMES:
        try:
            verify_source(source.replace(name, name + "_changed"))
        except RuntimeError:
            pass
        else:
            raise AssertionError(f"Changed converter dependency accepted: {name}")
    binding = install(runtime)
    accelerated = runtime.utils.js_find_matching_bracket
    assert accelerated is runtime.brave.js_find_matching_bracket
    assert runtime.utils.js_obj_str_to_json_str is runtime.brave.js_obj_str_to_json_str
    checked = 0

    def compare(*values):
        nonlocal checked
        expected = outcome(original, values)
        actual = outcome(accelerated, values)
        assert actual == expected, (values, expected, actual)
        checked += 1

    for size in range(6):
        for characters in itertools.product('{}"\\x', repeat=size):
            text = ''.join(characters)
            compare(text, 0)
            compare(text, -1)
    randomizer = random.Random(417)
    alphabet = '{}[]()\'"`\\,: xyz\n\x00\u00e9\u4e2d\U0001f980'
    delimiters = (("{", "}"), ("[", "]"), ("(", ")"), ("x", "y"), ("\u00e9", "\u4e2d"), ("x", "x"))
    for _ in range(20000):
        text = ''.join(randomizer.choices(alphabet, k=randomizer.randrange(128)))
        start = randomizer.randrange(-len(text) - 2, len(text) + 3)
        compare(text, start, *randomizer.choice(delimiters))
    for text in ("", "{}", "prefix {\"}\\\"\": {}} tail", "\u00e9\U0001f980 {\"\u4e2d\":{}}", "{\ud800}", "\udfff{}"):
        for start in (-10**100, -len(text) - 1, -len(text), -1, 0, 1, len(text), 10**100, True, False, 0.0, None):
            for opening, closing in (*delimiters, ("", "}"), ("{{", "}}"), ("\ud800", "}")):
                compare(text, start, opening, closing)
    for text in (None, b"{}", ["{", "}"], 42):
        compare(text, 0)
    for opening in (None, 42, b"{", ["{"]):
        compare("{}", 0, opening, "}")

    class Text(str):
        pass

    compare(Text("{}"), 0)
    compare("{}", 0, Text("{"), "}")
    assert binding["counts"]["native_calls"] > 1000
    assert binding["counts"]["fallback_calls"] > 1000
    converter_checked = 0

    def compare_converter(value):
        nonlocal converter_checked
        expected = outcome(original_converter, (value,))
        actual = outcome(runtime.utils.js_obj_str_to_json_str, (value,))
        assert actual == expected, (value, expected, actual)
        converter_checked += 1

    atoms = [
        'null', 'true', 'false', 'undefined', 'void 0', 'void(0)', 'void  12',
        '0', '-0', '-123', '1.25', '1e-2', '1E+3', '1_000', '.5', '-.5',
        '0.5', '01', '0xFF', '1.', '1e', '1e+', '-', 'NaN', 'Infinity',
        '"plain"', '"a:b"', '"single\'quote"', '"back`tick"', '"{key:2}"',
        r'"quote\"end"', r'"\uD800"', r'"\u12ZZ"', r'"\x41"', r'"\\"',
        r'"escaped\/slash"', r'"\v\a"', '"\u0001"', '"\ud800"', '"\U0001f980"',
        "'single'", '`template`', "{a:1}", "[true,false]", "{}", "[]",
    ]
    for value in atoms + [None, b'{}', 42, [], Text('{a:1}'), '', '  ', '[', '"unterminated']:
        compare_converter(value)
    for atom in atoms:
        for prefix, suffix in (('', ''), ('{value:', '}'), ('[', ']'), ('[', ',]')):
            for whitespace in ('', ' ', '\t\n', '\u00a0', '\x1c'):
                compare_converter(whitespace + prefix + atom + suffix + whitespace)
    for _ in range(10000):
        values = [randomizer.choice(atoms) for _ in range(randomizer.randrange(1, 7))]
        text = '[' + ','.join(values) + ']'
        key = randomizer.choice(('key', '_id', '$id', 'undefinedKey', '7', '\u00e9', 'null'))
        compare_converter('{' + key + ':' + text + '}')
        compare_converter(json.dumps({'text': ''.join(randomizer.choices(alphabet, k=24))}, separators=(',', ':'), ensure_ascii=bool(randomizer.randrange(2))))
    for _ in range(5000):
        compare_converter(''.join(randomizer.choices(alphabet, k=randomizer.randrange(128))))
    for size in range(5):
        for characters in itertools.product('{}[]:"\\', repeat=size):
            compare_converter(''.join(characters))
    compare_converter('[' * 70 + '0' + ']' * 70)
    compare_converter('"' + 'x' * (8 * 1024 * 1024) + '"')
    assert runtime.utils.js_obj_str_to_json_str(js_obj_str='{key:1}') == '{"key":1}'
    for fixture in ('search_p0.html', 'search_p1.html', 'images_p0.html'):
        body = (Path(__file__).resolve().parents[2] / 'search-engines/tests/fixtures/brave' / fixture).read_bytes()
        captured = []

        def capture(value):
            captured.append(value)
            return original_converter(value)

        runtime.brave.js_obj_str_to_json_str = capture
        try:
            runtime.parse('brave', 'images' if fixture.startswith('images') else 'search', body)
        finally:
            runtime.brave.js_obj_str_to_json_str = runtime.utils.js_obj_str_to_json_str
        before = binding['counts']['json_native_calls']
        for value in captured:
            compare_converter(value)
        assert captured and binding['counts']['json_native_calls'] == before + len(captured), fixture
    assert binding['counts']['json_native_calls'] > 1000
    assert binding['counts']['json_fallback_calls'] > 1000
    try:
        install(runtime)
    except RuntimeError:
        pass
    else:
        raise AssertionError("Repeated installation accepted")
    print(f"native differential checks: {checked} scanner, {converter_checked} converter; {binding['counts']}")


if __name__ == "__main__":
    main()
