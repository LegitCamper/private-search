"""Offline paired parser benchmark. Orchestrator and timing loop stay interpreted."""

import argparse
import gc
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import sysconfig
import time


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "searxng"))
CASES = (
    ("brave_web_p0", "brave", "search", "brave/search_p0.html", 36),
    ("brave_web_p1", "brave", "search", "brave/search_p1.html", 30),
    ("brave_images", "brave", "images", "brave/images_p0.html", 200),
    ("github_json", "github", "search", "sites/github.json", 20),
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def normalized(value):
    import msgspec

    return json.dumps(
        json.loads(msgspec.json.encode(value)), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()


def outcome(runtime, engine, category, body):
    try:
        results = runtime.parse(engine, category, body)
        return {
            "result_count": len(results),
            "result_sha256": digest(normalized(results)),
            "result_types": [type(result).__module__ + "." + type(result).__qualname__ for result in results],
        }
    except Exception as error:
        return {"error_type": type(error).__module__ + "." + type(error).__qualname__, "message": str(error)}


def percentile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)]


def measure(runtime, engine, category, body, seconds):
    for _ in range(3):
        runtime.parse(engine, category, body)
    wall_samples = []
    cpu_samples = []
    started = time.perf_counter()
    while len(wall_samples) < 10 or time.perf_counter() - started < seconds:
        cpu_start = time.process_time_ns()
        wall_start = time.perf_counter_ns()
        results = runtime.parse(engine, category, body)
        wall_elapsed = time.perf_counter_ns() - wall_start
        cpu_elapsed = time.process_time_ns() - cpu_start
        wall_samples.append(wall_elapsed / 1_000_000)
        cpu_samples.append(cpu_elapsed / 1_000_000)
        del results
    return {
        "iterations": len(wall_samples),
        "wall_median_ms": statistics.median(wall_samples),
        "wall_p95_ms": percentile(wall_samples, 0.95),
        "cpu_median_ms": statistics.median(cpu_samples),
    }


def worker(arguments):
    import engine_runtime as runtime

    compiled = runtime.compilation_status()
    expected_compiled = arguments.worker in ("compiled", "hybrid")
    if any(value != expected_compiled for value in compiled.values()):
        raise RuntimeError(f"Wrong runtime loaded: {compiled}")
    native = None
    if arguments.worker in ("scanner", "rust", "hybrid"):
        from native_bridge import install

        native = install(runtime, convert_objects=arguments.worker != "scanner")
    cases = {}
    for name, engine, category, fixture, expected_count in CASES:
        body = (ROOT / "search-engines/tests/fixtures" / fixture).read_bytes()
        before = dict(native["counts"]) if native else None
        expected = outcome(runtime, engine, category, body)
        if expected.get("result_count") != expected_count:
            raise RuntimeError(f"Fixture changed or upstream incompatible: {name}: {expected}")
        if outcome(runtime, engine, category, body) != expected:
            raise RuntimeError(f"Nondeterministic parser: {name}")
        gc.collect()
        timing = measure(runtime, engine, category, body, arguments.seconds)
        if outcome(runtime, engine, category, body) != expected:
            raise RuntimeError(f"Parser output changed during benchmark: {name}")
        calls = {key: value - before[key] for key, value in native["counts"].items()} if native else None
        if calls and engine == "brave" and (calls["native_calls"] == 0 or calls["fallback_calls"] != 0):
            raise RuntimeError(f"Native helper bypassed or unexpectedly fell back: {name}: {calls}")
        if calls and engine == "brave" and arguments.worker != "scanner" and (calls["json_native_calls"] == 0 or calls["json_fallback_calls"] != 0):
            raise RuntimeError(f"Native converter bypassed or unexpectedly fell back: {name}: {calls}")
        cases[name] = {"fixture_sha256": digest(body), "bytes": len(body), "output": expected, "helper_calls": calls, **timing}
    controls = {
        "brave_empty": ("brave", "search", b'data: [{type:"data",data:{}},{type:"data",data:{noResults:true}}]'),
        "brave_malformed": ("brave", "search", b"<html>not a Brave response</html>"),
        "brave_truncated": ("brave", "search", b'data: [{type:"data",data:{'),
        "github_empty": ("github", "search", b'{"items":[]}'),
        "github_malformed": ("github", "search", b'{"items":['),
        "unsupported_engine": ("unknown", "search", b""),
        "unsupported_category": ("github", "images", b"{}"),
        "oversize": ("brave", "search", b" " * (runtime.MAX_BODY_BYTES + 1)),
    }
    checked = {name: outcome(runtime, *values) for name, values in controls.items()}
    for name, result in checked.items():
        if name.endswith("_empty"):
            if result.get("result_count") != 0:
                raise RuntimeError(f"Expected empty success: {name}: {result}")
        elif "error_type" not in result:
            raise RuntimeError(f"Expected explicit failure: {name}: {result}")
    print(json.dumps({"compiled_modules": compiled, "native_helper": native, "cases": cases, "controls": checked}))


def verify_pair(baseline, candidate):
    if baseline["controls"] != candidate["controls"]:
        raise RuntimeError("Error/empty-response behavior differs")
    if baseline["cases"].keys() != candidate["cases"].keys():
        raise RuntimeError("Fixture inventories differ")
    for name, original in baseline["cases"].items():
        for field in ("output", "fixture_sha256", "bytes"):
            if original[field] != candidate["cases"][name][field]:
                raise RuntimeError(f"Parity failed: {name}: {field}")


def build_identity(upstream, compiled_dir):
    binary = compiled_dir / ("engine_runtime" + sysconfig.get_config_var("EXT_SUFFIX"))
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=upstream, text=True).strip()
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=upstream, text=True).strip():
        raise RuntimeError("Upstream source has modifications")
    return {
        "upstream_revision": revision,
        "upstream_path": str(upstream),
        "python": sys.version,
        "binary_sha256": digest(binary.read_bytes()),
        "runtime_sha256": digest(Path(__file__).with_name("engine_runtime.py").read_bytes()),
        "lock_sha256": digest(Path(__file__).with_name("requirements.lock").read_bytes()),
        "build_script_sha256": digest(Path(__file__).with_name("run.sh").read_bytes()),
        "dependencies": {distribution.metadata["Name"]: distribution.version for distribution in importlib.metadata.distributions()},
    }


def native_identity(native_dir):
    source_dir = Path(__file__).parent
    binary = native_dir / ("searxng_native" + sysconfig.get_config_var("EXT_SUFFIX"))
    sources = ("../../searxng/native/Cargo.toml", "../../searxng/native/Cargo.lock", "../../searxng/native/src/lib.rs", "../../searxng/native_bridge.py", "run-native.sh")
    return {
        "python": sys.version,
        "binary_sha256": digest(binary.read_bytes()),
        "sources": {name: digest((source_dir / name).read_bytes()) for name in sources},
        "rustc": subprocess.check_output(["rustc", "--version"], text=True).strip(),
        "cargo": subprocess.check_output(["cargo", "--version"], text=True).strip(),
    }


def self_test():
    sample = {"controls": {"empty": 0}, "cases": {"fixture": {"output": [1], "fixture_sha256": "abc", "bytes": 3}}}
    verify_pair(sample, sample)
    for section, key, value in (("controls", "empty", 1), ("cases", "fixture", {"output": [2], "fixture_sha256": "abc", "bytes": 3})):
        changed = json.loads(json.dumps(sample))
        changed[section][key] = value
        try:
            verify_pair(sample, changed)
        except RuntimeError:
            pass
        else:
            raise AssertionError("Parity mismatch accepted")
    assert percentile([1, 2, 3, 4], 0.95) == 4
    print("self-test: passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=("baseline", "compiled", "scanner", "rust", "hybrid"))
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--record-build", action="store_true")
    parser.add_argument("--record-native-build", action="store_true")
    parser.add_argument("--native-dir", type=Path)
    parser.add_argument("--compiled-dir", type=Path)
    parser.add_argument("--upstream", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "target/searxng-bench/results.json")
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--seconds", type=float, default=0.5)
    arguments = parser.parse_args()
    if arguments.self_test:
        self_test()
        return
    if not 1 <= arguments.rounds <= 100 or not math.isfinite(arguments.seconds) or not 0 < arguments.seconds <= 60:
        parser.error("rounds must be 1..100; seconds must be >0 and <=60")
    if arguments.worker:
        if arguments.worker in ("scanner", "rust", "hybrid"):
            if arguments.native_dir is None:
                parser.error("--native-dir is required")
            sys.path.insert(0, str(arguments.native_dir.resolve()))
        if arguments.worker in ("compiled", "hybrid"):
            if arguments.compiled_dir is None:
                parser.error("--compiled-dir is required")
            sys.path.insert(0, str(arguments.compiled_dir.resolve()))
        worker(arguments)
        return
    if arguments.upstream is None or arguments.compiled_dir is None:
        parser.error("--upstream and --compiled-dir are required")
    upstream = arguments.upstream.resolve()
    identity = build_identity(upstream, arguments.compiled_dir.resolve())
    manifest = arguments.compiled_dir / "build.json"
    if arguments.record_build:
        manifest.write_text(json.dumps(identity, indent=2, sort_keys=True) + "\n")
        return
    if json.loads(manifest.read_text()) != identity:
        raise RuntimeError("Stale build, changed dependencies, or source drift; rebuild before benchmarking")
    native_build = None
    if arguments.record_native_build and arguments.native_dir is None:
        parser.error("--native-dir is required")
    if arguments.native_dir:
        native_build = native_identity(arguments.native_dir.resolve())
        native_manifest = arguments.native_dir / "build.json"
        if arguments.record_native_build:
            native_manifest.write_text(json.dumps(native_build, indent=2, sort_keys=True) + "\n")
            return
        if json.loads(native_manifest.read_text()) != native_build:
            raise RuntimeError("Stale native helper; rebuild before benchmarking")
    environment = dict(os.environ, PYTHONPATH=str(upstream), SEARXNG_SETTINGS_PATH=str(upstream / "searx/settings.yml"), PYTHONHASHSEED="0", GITHUB_REPOSITORY="searxng/searxng", GITHUB_REF_NAME=identity["upstream_revision"])
    pairs = []
    modes = ("baseline", "compiled", "scanner", "rust", "hybrid") if native_build else ("baseline", "compiled")
    for round_index in range(arguments.rounds):
        pair = {}
        offset = round_index % len(modes)
        order = modes[offset:] + modes[:offset]
        if (round_index // len(modes)) % 2:
            order = tuple(reversed(order))
        for mode in order:
            command = [sys.executable, str(Path(__file__).resolve()), "--worker", mode, "--compiled-dir", str(arguments.compiled_dir.resolve()), "--seconds", str(arguments.seconds)]
            if arguments.native_dir:
                command.extend(["--native-dir", str(arguments.native_dir.resolve())])
            completed = subprocess.run(command, cwd=upstream, env=environment, check=True, capture_output=True, text=True)
            pair[mode] = json.loads(completed.stdout)
        for mode in modes[1:]:
            verify_pair(pair["baseline"], pair[mode])
        if pairs:
            verify_pair(pairs[0]["baseline"], pair["baseline"])
        pairs.append(pair)
        print(f"round {round_index + 1}/{arguments.rounds}: parity passed", flush=True)
    summary = {}
    for name, *_ in CASES:
        baseline = [pair["baseline"]["cases"][name] for pair in pairs]
        compiled = [pair["compiled"]["cases"][name] for pair in pairs]
        ratio = [original["wall_median_ms"] / candidate["wall_median_ms"] for original, candidate in zip(baseline, compiled)]
        summary[name] = {
            "baseline_ms": statistics.median(item["wall_median_ms"] for item in baseline),
            "compiled_ms": statistics.median(item["wall_median_ms"] for item in compiled),
            "paired_speedup_median": statistics.median(ratio),
            "paired_speedup_min": min(ratio),
            "paired_speedup_max": max(ratio),
            "paired_cpu_speedup_median": statistics.median(original["cpu_median_ms"] / candidate["cpu_median_ms"] for original, candidate in zip(baseline, compiled)),
        }
        result = summary[name]
        print(f"{name}: {result['baseline_ms']:.3f} ms vs {result['compiled_ms']:.3f} ms; {result['paired_speedup_median']:.2f}x", flush=True)
        if native_build:
            result["native_variants"] = {}
            for mode in ("scanner", "rust", "hybrid"):
                candidates = [pair[mode]["cases"][name] for pair in pairs]
                variants = result["native_variants"][mode] = {
                    "median_ms": statistics.median(item["wall_median_ms"] for item in candidates),
                    "comparisons": {},
                }
                for reference in ("baseline", "compiled", "scanner"):
                    ratios = [pair[reference]["cases"][name]["wall_median_ms"] / pair[mode]["cases"][name]["wall_median_ms"] for pair in pairs]
                    variants["comparisons"][reference] = {
                        "speedup_median": statistics.median(ratios),
                        "speedup_min": min(ratios),
                        "speedup_max": max(ratios),
                        "cpu_speedup_median": statistics.median(pair[reference]["cases"][name]["cpu_median_ms"] / pair[mode]["cases"][name]["cpu_median_ms"] for pair in pairs),
                    }
                print(f"  {mode}: {variants['median_ms']:.3f} ms; {variants['comparisons']['baseline']['speedup_median']:.2f}x baseline", flush=True)
    report = {
        "build": identity,
        "native_build": native_build,
        "python": sys.version,
        "platform": platform.platform(),
        "dependencies": {package: importlib.metadata.version(package) for package in ("Nuitka", "lxml", "msgspec", "curl_cffi")},
        "method": "Fresh response per call; parsing and UTF-8 decoding included; disk/network/imports/serialization excluded; GC enabled; 3 warmups; rotated/reversed fresh processes; identical interpreted harness; native variants include bridge overhead and call counters.",
        "modes": modes,
        "rounds": arguments.rounds,
        "minimum_seconds_per_case": arguments.seconds,
        "harness_sha256": digest(Path(__file__).read_bytes()),
        "summary": summary,
        "pairs": pairs,
    }
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = arguments.output.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n")
    temporary.replace(arguments.output)
    print(f"report: {arguments.output}")


if __name__ == "__main__":
    main()
