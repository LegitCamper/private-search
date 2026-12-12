# Compiled upstream parser experiment

This builds unmodified SearXNG engine code and its imported SearXNG helpers as
a Nuitka native Python extension. It does not run the SearXNG web application,
rewrite engine logic, or change the production Rust application.

A native candidate replaces `searx.utils.js_find_matching_bracket` and adds a
conservative fast path for `searx.utils.js_obj_str_to_json_str` through PyO3.
Engine files still come directly from the pinned upstream checkout. Interpreted
and compiled code use the same helpers; scanner-only remains a benchmark control.

## Run

Prerequisites: Linux, Git, `uv`, and a C compiler. Setup downloads the pinned
upstream source and Python dependencies; benchmark workers make no upstream
search requests. Build output and the isolated environment stay under `target/`.

```sh
bash benchmarks/searxng/run.sh --rounds 9 --seconds 1
```

Pins: SearXNG `41017942909eb759cf3f0ed820d7b8001582ef0a`, CPython 3.13.12,
Nuitka 4.4.2. `requirements.lock` pins all installed Python dependencies.

The script compiles `engine_runtime.py`, including the original Brave and GitHub
engine modules and their SearXNG dependencies. Runtime checks require those engine
modules, `searx.utils`, and `searx.extended_types` to be compiled in the candidate
and interpreted in the baseline. A build manifest detects changed source,
dependencies, build settings, or extension bytes before benchmarking.

To rerun measurements without rebuilding:

```sh
target/searxng-bench/venv/bin/python benchmarks/searxng/benchmark.py \
  --upstream target/searxng-bench/upstream \
  --compiled-dir target/searxng-bench/compiled --rounds 9 --seconds 1
```

Harness self-check, without dependencies or downloads:

```sh
python3 benchmarks/searxng/benchmark.py --self-test
```

## Rust helper experiment

Requires Rust/Cargo in addition to the prerequisites above. The isolated crate
under `../../searxng/native/` pins PyO3 0.28.2 and its own Cargo lockfile; it adds no dependency
to the production Rust workspace. All native builds use the release profile.

```sh
bash benchmarks/searxng/run-native.sh --rounds 10 --seconds 1 \
  --output target/searxng-bench/native-converter-results.json
```

The script reuses the validated Nuitka build, or creates it on first run. It
runs Rust tests and differential checks, then compares five fresh-process modes:
CPython, Nuitka, CPython with only the scanner, CPython with both helpers, and
Nuitka with both helpers. Ten rounds balance execution positions and
forward/reverse ordering. No compilation, network or parsed-output cache is timed.

Repeat measurements without rebuilding:

```sh
target/searxng-bench/venv/bin/python benchmarks/searxng/benchmark.py \
  --upstream target/searxng-bench/upstream \
  --compiled-dir target/searxng-bench/compiled \
  --native-dir target/searxng-bench/native \
  --output target/searxng-bench/native-converter-results.json --rounds 10 --seconds 1
```

### Compact-object converter results

Local run: December 12, 2026; same machine, upstream revision, CPython and Nuitka
versions as the historical runs below. A post-scanner profile identified
`js_obj_str_to_json_str` and its per-fragment regex calls as the remaining Brave
hotspot. The new Rust converter handles compact generated payloads and falls
back to the original helper for every unsupported case. No new dependencies.

Ten fresh-process paired rounds, five modes, three warmups and at least one
second/ten iterations per case. Execution order rotates and reverses. These
figures are from one run; do not compare absolute timings with older runs under
different host load. Columns all parse identical bytes and return identical
ordered results, including 36/30 Brave web results and 200 images.

| Captured response | CPython | Nuitka | Scanner only | Scanner + converter | Nuitka + both |
| --- | ---: | ---: | ---: | ---: | ---: |
| Brave web, first page | 50.778 ms | 34.750 ms | 17.862 ms | 7.158 ms | 7.210 ms |
| Brave web, second page | 24.057 ms | 16.874 ms | 8.120 ms | 2.006 ms | 2.020 ms |
| Brave images | 118.680 ms | 78.698 ms | 36.144 ms | 13.149 ms | 13.032 ms |
| GitHub repositories JSON | 0.983 ms | 1.001 ms | 0.984 ms | 0.990 ms | 1.002 ms |

Both helpers together are 7.12x, 11.95x and 9.06x faster than CPython alone
on these Brave cases (median paired ratios). GitHub uses neither helper and
shows no useful gain. Nuitka adds no consistent improvement after both helpers.
This does not measure HTTP/IPC, worker scheduling, ranking, frontend latency or
live provider time, and does not establish parity with the old Rust engines,
which extract different results from these fixtures.

Both Python modes pass 57,251 differential checks each: 28,470 scanner and 28,781
converter cases, including generated/malformed input, Unicode, escapes, nesting,
unsupported numeric syntax, types, source drift and exact fixture conversions.
All measured Brave conversions take the native path with zero fallbacks.
Installed-image integration also confirms converter execution inside workers.
The final image passes offline/non-root/read-only integration, supervisor,
healthcheck and matching-source-archive checks. Build artifacts were removed
from isolated Podman storage without touching existing host storage.

Full paired data and provenance: `target/native-next/final-results.json`.
Validation logs: `target/native-next/`. Earlier benchmark reports are preserved.
The runnable differential check remains `test_native.py`; `run-native.sh`
builds and tests both helpers before benchmarking.

### Historical scanner-only results

Local run: December 10, 2026; Linux x86_64, Ryzen 9 7900X; Rust 1.100.0.
Same four captured responses, three warmups, minimum ten iterations and one
second per case per round. Times include the Python bridge and native-call
counters, not just the Rust scanning loop. No parsed-output cache is used.

| Captured response | CPython | Nuitka | CPython + Rust | Nuitka + Rust | Rust vs CPython |
| --- | ---: | ---: | ---: | ---: | ---: |
| Brave web, first page | 39.211 ms | 25.561 ms | 12.388 ms | 12.755 ms | 3.17x |
| Brave web, second page | 18.491 ms | 12.216 ms | 5.854 ms | 5.968 ms | 3.19x |
| Brave images | 92.925 ms | 58.113 ms | 24.798 ms | 24.558 ms | 3.72x |
| GitHub repositories JSON | 0.666 ms | 0.686 ms | 0.661 ms | 0.684 ms | 1.01x |

Times are medians of round medians; speedups are medians of paired ratios.
The native helper is 2.05x, 2.12x, and 2.35x faster than Nuitka alone on the
three Brave cases. GitHub does not call this helper and has no useful gain.
Adding Nuitka after the Rust helper gives no consistent additional benefit on
these fixtures. Prefer CPython plus the narrow Rust helper for the next runtime
integration experiment; this result does not establish that compilation is
unhelpful for other engines or other request-processing stages.

All eight rounds pass ordered output-hash, result-type, result-count, and error
parity across all four modes. Each Python runtime also passes 28,470 deterministic
helper differential checks (56,940 total): quotes, escapes, nesting, malformed
input, Unicode character indices, lone surrogates, unusual delimiters, negative
and oversized offsets, and nonstandard Python argument types. Source-drift and
duplicate-installation guards are tested. Rust unit tests and Clippy pass.

Every measured Brave case records actual native calls with zero fallback calls.
The full report retains every round, CPU timings, observed variation, helper
calls, hashes, and build identities: `target/searxng-bench/native-results.json`.
Paired native speedups vary from 2.97-4.47x, 2.98-4.33x, and 3.58-4.19x on
the Brave cases; no rounds are discarded. CPU-time gains track wall-time gains.

### Compatibility boundary

- `../../searxng/native_bridge.py` refuses installation if either upstream helper
  changes. The converter fingerprint includes its regexes and callbacks. Review
  changes and rerun parity tests before accepting a new hash.
- The bridge replaces loaded aliases by function identity, including Brave's
  imported alias. Later imports from `searx.utils` see the replacement.
- Normal strings and nonnegative offsets use Rust. Negative offsets, subclasses,
  lone surrogates, and other unusual arguments retain upstream Python behavior.
  Native scanning uses Unicode character indices, not UTF-8 byte offsets.
- Object conversion accepts compact JSON-shaped values with ASCII unquoted keys
  and `undefined`/`void 0`. Uncommon escapes, whitespace, single quotes/backticks,
  malformed values, deep nesting and inputs over 8 MiB use the original helper.
  Fallback preserves upstream quirks and regex performance limitations; it is
  not a hard CPU-time bound on malformed payloads.
- The scanner deliberately matches upstream behavior rather than implementing
  a new JavaScript grammar: comments, regex literals, and template interpolation
  receive exactly the existing helper's treatment.
- The implementation uses safe Rust and keeps the GIL while borrowing text.
  It does not claim parallel Python execution or release the GIL during parsing.
- A separate native build manifest binds the binary to source, lockfile, bridge,
  build script, Python version, and Rust toolchain. Changed builds fail closed.

## Measured result

Local run: December 10, 2026; Linux x86_64, Ryzen 9 7900X; GCC 16.2.1.
Nine paired rounds; each case gets three warmups, then at least ten parses and
one second of sampling per process. CPython and compiled process order alternates.
Both use the same interpreted benchmark loop and the same dependency environment.

| Captured response | Results | CPython median | Compiled median | Paired speedup |
| --- | ---: | ---: | ---: | ---: |
| Brave web, first page | 36 | 38.681 ms | 24.525 ms | 1.59x |
| Brave web, second page | 30 | 18.145 ms | 11.944 ms | 1.52x |
| Brave images | 200 | 90.777 ms | 56.602 ms | 1.61x |
| GitHub repositories JSON | 20 | 0.645 ms | 0.655 ms | 0.99x |

Medians are medians of round medians. Speedup is the median of paired ratios,
not the ratio of the displayed medians. Brave speedup ranges across rounds:
1.56-1.62x, 1.50-1.56x, and 1.58-1.66x, respectively. GitHub ranges from
0.97-1.02x: no useful gain. CPU-time speedups agree with wall-time speedups.

All four captured responses match in ordered output hashes, result counts,
and result types. Eight additional controls match: empty Brave/GitHub responses,
malformed/truncated payloads, unsupported engines/categories, and oversized input.
Outputs are checked before and after timing and between rounds. All checks pass.

Inputs reuse committed fixtures under `search-engines/tests/fixtures/`.
Every invocation constructs a fresh upstream `SXNG_Response`; decoding,
parser execution, and result construction are timed. Disk reads, imports,
network, output serialization, frontend work, and result caching are excluded.
Garbage collection remains enabled. No performance threshold is asserted.

Full measurements and provenance: `target/searxng-bench/results.json`.
Compiler log and module inventory: `compile.log` and `compilation-report.xml`
in the same directory. Native extension: `compiled/engine_runtime*.so`.

## Limits and next step

- These are offline parser benchmarks, not end-to-end backend measurements.
  The production integration is documented in `../../searxng/README.md`.
- Two engine modules and four captured responses do not establish all-engine
  compatibility, current live markup compatibility, or end-to-end search speed.
- Request construction, transport, locale selection, engine initialization,
  pagination state, concurrency, and IPC costs are not covered by this benchmark.
- Native extension still requires the pinned CPython environment and upstream
  data/source tree. Original file paths are retained for SearXNG data loading;
  the extension is not a portable standalone distribution.
- Brave category selection changes module state. The harness is sequential;
  concurrent serving needs isolated engine instances or processes.
- A separate diagnostic profile identified `searx.utils.js_find_matching_bracket`
  as the Python hotspot that motivated the Rust candidate. Profiled timings are
  not used in either results table.
- Production uses bounded, persistent SearXNG workers behind Rust. Separate
  integration tests cover lifecycle, IPC, concurrent searches and pagination;
  none of those costs are included in these parser-only timings.

For an upstream upgrade, review the new revision and dependency changes, update
the revision in `run.sh` and regenerate `requirements.lock`. Run with a fresh
`SEARXNG_BENCH_DIR`, for example `target/searxng-bench-candidate`. Do not patch
engine files to make the benchmark pass. Review changed fixture counts or outputs
as upstream semantic changes before accepting them. Keep the previous build and
report for comparison and rollback.
