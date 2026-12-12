#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
work="${SEARXNG_BENCH_DIR:-$root/target/searxng-bench}"
mkdir -p "$work"
work=$(cd -- "$work" && pwd)
revision=41017942909eb759cf3f0ed820d7b8001582ef0a
upstream="$work/upstream"
python="$work/venv/bin/python"

if [[ ! -d "$upstream/.git" ]]; then
    git init "$upstream"
    git -C "$upstream" remote add origin https://github.com/searxng/searxng.git
    git -C "$upstream" fetch --depth 1 origin "$revision"
    git -C "$upstream" checkout --detach FETCH_HEAD
fi
if [[ $(git -C "$upstream" rev-parse HEAD) != "$revision" ]] || [[ -n $(git -C "$upstream" status --porcelain --untracked-files=no) ]]; then
    echo "Upstream checkout does not match clean pinned revision; use a fresh benchmark workspace." >&2
    exit 1
fi
if [[ ! -x "$python" ]]; then
    uv venv --python 3.13.12 "$work/venv"
fi
"$python" -c 'import sys; assert sys.version_info[:3] == (3, 13, 12), "Use a fresh SEARXNG_BENCH_DIR for the pinned Python version"'
uv pip sync --python "$python" "$root/benchmarks/searxng/requirements.lock"
export PYTHONPATH="$upstream"
export SEARXNG_SETTINGS_PATH="$upstream/searx/settings.yml"
export PYTHONHASHSEED=0
export PYTHONDONTWRITEBYTECODE=1
export GITHUB_REPOSITORY=searxng/searxng
export GITHUB_REF_NAME="$revision"
cd "$upstream"
"$python" "$root/benchmarks/searxng/benchmark.py" --self-test
if ! "$python" -m nuitka \
    --module \
    --follow-import-to=searx \
    --file-reference-choice=original \
    --jobs=4 \
    --output-dir="$work/compiled" \
    --report="$work/compilation-report.xml" \
    "$root/benchmarks/searxng/engine_runtime.py" \
    > "$work/compile.log" 2>&1; then
    tail -60 "$work/compile.log" >&2
    exit 1
fi
"$python" "$root/benchmarks/searxng/benchmark.py" --record-build \
    --upstream "$upstream" --compiled-dir "$work/compiled"
"$python" "$root/benchmarks/searxng/benchmark.py" \
    --upstream "$upstream" --compiled-dir "$work/compiled" --output "$work/results.json" "$@"
