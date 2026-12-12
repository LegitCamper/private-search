#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
work="${SEARXNG_BENCH_DIR:-$root/target/searxng-bench}"
if [[ ! -f "$work/compiled/build.json" ]]; then
    bash "$root/benchmarks/searxng/run.sh" --rounds 1 --seconds 0.1
fi
work=$(cd -- "$work" && pwd)
python="$work/venv/bin/python"
export PYO3_PYTHON="$python"
export CARGO_TARGET_DIR="$work/rust-target"
export PYTHONPATH="$work/upstream"
export SEARXNG_SETTINGS_PATH="$work/upstream/searx/settings.yml"
export PYTHONHASHSEED=0
export PYTHONDONTWRITEBYTECODE=1
export GITHUB_REPOSITORY=searxng/searxng
export GITHUB_REF_NAME=$(git -C "$work/upstream" rev-parse HEAD)
manifest="$root/searxng/native/Cargo.toml"
cargo test --locked --manifest-path "$manifest"
cargo build --locked --release --features extension-module --manifest-path "$manifest"
mkdir -p "$work/native"
suffix=$("$python" -c 'import sysconfig; print(sysconfig.get_config_var("EXT_SUFFIX"))')
cp "$work/rust-target/release/libsearxng_native.so" "$work/native/searxng_native$suffix"
"$python" "$root/benchmarks/searxng/test_native.py" --native-dir "$work/native"
"$python" "$root/benchmarks/searxng/test_native.py" --native-dir "$work/native" --compiled-dir "$work/compiled"
"$python" "$root/benchmarks/searxng/benchmark.py" --record-native-build \
    --upstream "$work/upstream" --compiled-dir "$work/compiled" --native-dir "$work/native"
"$python" "$root/benchmarks/searxng/benchmark.py" \
    --upstream "$work/upstream" --compiled-dir "$work/compiled" --native-dir "$work/native" \
    --output "$work/native-results.json" "$@"
