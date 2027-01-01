# SearXNG engine runtime

Rust still owns the public API, HTML, streaming, ranking and persistent merged
cache. Granian runs two persistent CPython workers on authenticated loopback
HTTP, port 8888. Each worker loads unmodified upstream engine modules and their
request processors, networking, engine initialization and parsing. Two PyO3
helpers accelerate bracket scanning and compact JavaScript-object conversion.
Upstream still extracts engine payloads, decodes JSON and constructs results.

The converter accepts compact objects/arrays, ASCII unquoted keys, double-quoted
strings, JSON numbers and `undefined`/`void 0`. Whitespace-heavy payloads, single
quotes, backticks, uncommon escapes, malformed input, strings with lone
surrogates, inputs over 8 MiB and nesting beyond 64 levels use upstream instead.
This deliberately preserves upstream behavior, including its quirks, rather
than adding a general JavaScript parser. The GIL remains held.

Both helpers are source-hash guarded. The converter guard includes all upstream
regex constants and callback functions it depends on, not just its entry point.
Any drift blocks startup/publication until reviewed and differential-tested.
Authenticated `/healthz` exposes both hashes plus native/fallback call counts.

Engine failures remain failures, not empty successful pages. Rust requests one
engine/page at a time, so healthy engines still return results when another
fails. Page cursors advance by upstream page number, not returned row count.
Upstream `engine_data` continuation tokens are retained in its shared SQLite
cache with hashed query keys and a 30-minute expiry; missing cursors return an
explicit expiry response. A stable secret and these databases live in `/data`.
The bridge expires cursors before the bundled DuckDuckGo token's one-hour
lifetime, so old sessions replay instead of failing with a missing-token error.
Custom engines with shorter-lived tokens may require a shorter cursor lifetime;
upstream engine-internal caches still own their own expiration policies.
The bridge reports fixed failure categories (CAPTCHA, rate limit, access denial,
timeout) without exposing provider exception text or queries. Provider suspension
deadlines reach Rust through `Retry-After`; waiting on an existing suspension or
a busy worker does not increase the failure streak. A failed or deferred request
does not mark that engine's query exhausted: the same cached search can recover
after the deadline without deleting its cache. Genuine empty results still cache
until normal expiry. Empty windows with unavailable sources return a retryable
stream error (HTTP 503 for `/query`) rather than claiming a successful empty search;
the frontend can retry after the reported deadline. Provider blocks can outlast
the Rust backoff; reducing the backoff does not remove them. Use a supported API engine in upstream settings
when reliable general-web coverage is required.

The existing Rust cooldowns remain active; default Brave web/image/news requests share
the same pacing gate. Custom upstream names do not automatically share that gate.

No upstream UI, answerers, plugins, bang interpretation, interactive preferences
or additional result categories are exposed. The supported output contract is
text and image result lists, not every SearXNG feature. `!engine` in user queries
is literal text; only operator-configured engines can run. Python retains its
GIL; separate workers provide process parallelism. This is not an all-Rust
parser or a claim of end-to-end speedup on live providers.

## Build and run

```sh
git submodule update --init --recursive
docker build \
  --build-arg APP_REVISION="$(git rev-parse HEAD)" \
  --build-arg SEARXNG_REVISION="$(git -C vendor/searxng rev-parse HEAD)" \
  -t private-search .
docker run --rm --name private-search -p 8080:8080 \
  -v private-search:/data private-search
```

The image runs as UID 10001. Named volumes get the image's directory ownership;
preexisting bind mounts must be writable by that UID. Old named volumes mounted
at `/app/data` should now be mounted at `/data`; no database deletion is required.
Only port 8080 is public. Shutdown forwards SIGTERM to both process groups,
waits up to ten seconds, then kills stragglers. Failure of either service stops
the container with a nonzero exit; configure your deployment's restart policy.
Startup waits up to 90 seconds for configured engine processors to initialize.

The previous cargo-sonic bootstrap is replaced by a conventional optimized Rust
release build, pinned toolchain and CPython version. No runtime package downloads
or remote installation scripts are required. The submodule pins upstream source;
upstream requirements pin direct Python dependencies. Transitive packages and
base-image tags are not byte-for-byte pinned. `/app/python-packages.txt` records
installed versions; deploy an image digest when exact artifact identity matters.

## Choose engines

`private-search.toml` defines ordered categories and their upstream engine
**names** (not Python module filenames), plus search defaults and allowed languages.
Defaults:

- General: Brave, DuckDuckGo, Wiby.
- Tech: Hacker News, Lobsters.
- Programming: GitHub, crates.io, Stack Overflow; developer-domain ranking enabled.
- Images: Brave images, Wikimedia Commons.
- News: Brave news, Bing news, Wikinews.
- Science: arXiv, Crossref.
- Books: Open Library.

Wikipedia is opt-in because
upstream requires an operator contact URL; configure that before enabling it.

Image results use upstream thumbnails when supplied, not full-size publisher
images. The existing SSRF-safe thumbnail proxy still allows only Brave and
Wikimedia hosts. Other image engines can return links, but their previews need
a separately reviewed proxy-policy change; arbitrary image hosts are not enabled.

To change engines without rebuilding Rust, mount your own files:

```sh
docker run --rm -p 8080:8080 -v private-search:/data \
  -v "$PWD/private-search.toml:/config/search.toml:ro" \
  -v "$PWD/settings.yml:/config/settings.yml:ro" \
  -e PRIVATE_SEARCH_CONFIG=/config/search.toml \
  -e SEARXNG_SETTINGS_PATH=/config/settings.yml \
  ghcr.io/legitcamper/private-search:edge
```

Start from the supplied files. `SEARXNG_PROFILES`/JSON is retired; migrate to
`PRIVATE_SEARCH_CONFIG`/TOML. Setting the old variable fails startup instead of
silently ignoring your engine selection.

Each `[[category]]` requires a unique `id`, unique `label` and 1..16 distinct
`engines`. IDs use lowercase ASCII letters, digits and hyphens, start with a letter,
and have at most 32 bytes; labels have at most 64 UTF-8 bytes. Configure at most
16 categories and keep a `general` text category. `kind` defaults to `"text"`,
or use `"images"`; `programmer_boost` defaults to `false` and is text-only. Add
custom categories without source changes, for example:

```toml
[[category]]
id = "docs"
label = "Code docs"
programmer_boost = true
engines = ["mdn", "arch linux wiki"]
```

`[search]` requires `language`, `languages` (1..32 distinct upstream locale tags)
and `safe_search` (0..2). Optional `time_range` defaults to `""` (any time), or
use `day`, `week`, `month`, `year`. The default language must be allowed. Use `all`
for unrestricted language; `auto` is rejected to avoid query-dependent cache
identity. Upstream checks configured locale tags at startup. Unknown TOML fields,
duplicate categories/engines and invalid defaults fail startup. Browser/API
clients may select only configured categories and languages, never arbitrary engines.

Names must exist in upstream settings, must load successfully, and image engines
must declare the images category. Only selected engines initialize. A disabled
UI preference does not prevent explicitly selecting an engine here; `inactive`
engines cannot load. Put engine API keys, proxy configuration and other trusted
operator overrides in the mounted settings, never in browser requests or image
build context. Restart after edits. Cache namespaces include the TOML configuration,
upstream settings, upstream revision, secret identity, category and request filters;
old cursors/orders cannot cross configurations. Config digests keep namespace keys
small. `SEARXNG_CACHE_EPOCH` can force another namespace. Identical filters share
warm results and in-flight builds; filter changes never reuse another variant's order.

Safe-search and language support depend on each upstream engine. A time-range
filter skips engines which do not support it; a category can consequently return
no results. The bridge passes these options to upstream `SearchQuery`, not query
text rewriting. See the root README for `/config`, `/query` and `/query/stream`.

Upstream named-network references must also resolve: for an engine declaring
`network: brave`, select `brave` or define that network in `outgoing.networks`.
Unresolved references fail startup rather than silently switching transport.

`SEARXNG_WORKERS` accepts 1..16, default 2. Each worker admits eight active bridge
requests; excess work gets HTTP 503 instead of unbounded parsing concurrency.
Provider fetches have a six-second ceiling and Rust's HTTP bridge has a
seven-second timeout. Raising worker counts does not bypass provider limits.
`SEARXNG_TOKEN` defaults to a fresh per-start bearer secret; `SEARXNG_SECRET`
defaults to a persisted random secret. Explicit values require at least 32
characters. Keep both private. The engine bridge disables upstream logging to
avoid leaking search terms through exception URLs; it returns generic failures.
Rust access-log and reverse-proxy privacy caveats in the root README still apply.

## Runtime source updates without rebuilding Rust

Mount a reviewed upstream tar archive and pin its SHA-256 with
`SEARXNG_SOURCE_ARCHIVE` and `SEARXNG_SOURCE_SHA256`. Restart the container to
activate it. The supervisor copies and validates the archive before starting
either service; it never downloads code or changes the mounted archive.
Both upstream requirements files must exactly match the bundled versions, and
both native helper source guards must pass. Dependency changes still require
an updated image; this path supports engine/parser fixes using existing packages.
Engine updates do not remove CAPTCHA challenges or IP rate limits.

Create a candidate archive without changing the committed submodule:

```sh
git -C vendor/searxng fetch --depth=1 origin master
revision=$(git -C vendor/searxng rev-parse FETCH_HEAD)
mkdir -p target/engine-updates
git -C vendor/searxng archive --format=tar \
  --output="$PWD/target/engine-updates/$revision.tar" "$revision"
digest=$(sha256sum "target/engine-updates/$revision.tar" | cut -d ' ' -f 1)

# Use the same image digest as production; use a separate candidate data volume.
docker run --rm --name private-search-candidate -p 127.0.0.1:8081:8080 \
  -v private-search-candidate:/data \
  -v "$PWD/target/engine-updates/$revision.tar:/updates/upstream.tar:ro" \
  -e SEARXNG_SOURCE_ARCHIVE=/updates/upstream.tar \
  -e SEARXNG_SOURCE_SHA256="$digest" \
  ghcr.io/legitcamper/private-search:latest
```

Verify candidate readiness, configured searches, and `/static/source.tar.gz`
on port 8081 before configuring the same mount and digest in production. Include
production's engine configuration when testing, keeping secrets outside the archive.
Pin the tested image digest and retain the previous source archive/digest for rollback.
To roll back, restore the previous archive and checksum and recreate the container;
remove both override variables to restore bundled engines. Each activation restarts
both Python and Rust. Changing archives invalidates result/cursor namespaces;
restarting the same archive retains its namespace.

The active archive hash is exposed as the authenticated bridge health revision.
The public source download preserves the image's application source and replaces
its upstream subtree with the active source, including generated version metadata.
The image's original `/static/source.tar.gz` must exist; activation fails without it.
Allow writable state space for the archive copy, extracted source and a new combined
source archive. Files live in the private state directory `runtime-source`, removed
on orderly shutdown and reclaimed after a forced restart. A state-directory lock
prevents concurrent supervisors from deleting an active runtime's files.
Only mount trusted upstream archives: their Python code runs with service privileges.

Less setup: deploy the tested `edge` image described below; no source mount needed.

## Automatic image updates

`.github/workflows/build.yaml` runs on PRs, pushes to `main`, manual dispatch,
and at 00:23, 06:23, 12:23 and 18:23 UTC (scheduled runs may be delayed).

- PR/main builds test the committed submodule SHA.
- Scheduled runs, or manual dispatch with `upstream=true`, resolve upstream
  `master` once and pass that exact SHA to both test and container jobs.
- Rust checks, frontend tests, helper differential tests, and an offline
  full-stack fixture test must pass. Docker repeats integration during build;
  CI also tests the final non-root image and its default readiness/source route.
- Only a separate publish job has package-write permission. PRs never publish.
  The tested image is transferred to that job; it is not rebuilt for publication.
- Main builds publish `latest`; upstream-update builds publish `edge`. Every
  published image also has a unique app/upstream/run tag and full revision labels.
- Helper source-hash drift, changed engine contracts, dependency failures, or
  failed tests block publication. The previous good moving tag stays available.

The schedule does not commit submodule changes back to this repository. Promote
an upstream SHA into the gitlink after reviewing it when you want `latest` to
catch up. Scheduled builds exercise captured fixtures, not every upstream engine
or live provider. They cannot prove ban immunity or protect against all malicious
upstream/dependency changes. Review upstream changes and pin a known-good image
digest for critical deployments. Retain the unique image tag for rollback.

The image retains upstream source/license files. Matching application and upstream
source, including build instructions, are downloadable at `/static/source.tar.gz`.
That archive contains build-time source, not runtime secrets or cached queries.
Keep this source route available when serving the combined application.

## Local validation without Docker

Requires Linux, Rust 1.100, Python 3.13, OpenSSL 3 development files and Node.js 22+.

```sh
git submodule update --init --recursive
python3.13 -m venv target/searxng-runtime
target/searxng-runtime/bin/python -m pip install \
  -r vendor/searxng/requirements.txt -r vendor/searxng/requirements-server.txt
export PYO3_PYTHON="$PWD/target/searxng-runtime/bin/python"
cargo build --locked --package private-search
cargo test --workspace --locked
cargo test --locked --manifest-path searxng/native/Cargo.toml
cargo build --locked --release --features extension-module --manifest-path searxng/native/Cargo.toml
cp searxng/native/target/release/libsearxng_native.so target/searxng-runtime/searxng_native.so
export PYTHONPATH="$PWD/target/searxng-runtime:$PWD/vendor/searxng"
export SEARXNG_REVISION="$(git -C vendor/searxng rev-parse HEAD)"
"$PYO3_PYTHON" benchmarks/searxng/test_native.py --native-dir target/searxng-runtime
"$PYO3_PYTHON" searxng/test_config.py
"$PYO3_PYTHON" searxng/test_source_update.py
"$PYO3_PYTHON" searxng/test_supervisor.py
"$PYO3_PYTHON" searxng/test_runtime.py
node --test 'private-search/static/*.test.js'
PRIVATE_SEARCH_BINARY="$PWD/target/debug/private-search" "$PYO3_PYTHON" searxng/run.py
```

The integration test needs free loopback port 8888. It creates temporary settings,
database and local fixture HTTP server. It exercises upstream request generation,
real response parsing for nine fixture engines, configurable text/image categories,
filter forwarding and cache/order/cursor isolation across filters, two-worker category isolation,
native scanner/converter calls, Flask-Babel engine translations, shared DuckDuckGo tokens,
pagination, expired-cursor recovery, malformed/oversized inputs, upstream timeouts,
empty/error responses, Rust warm-cache and cursor persistence across restarts,
token rotation, configuration invalidation, child crashes and failed startup.
It also changes a real engine parser through a pinned runtime archive, checks
the served source, rejects a bad checksum, verifies cache/cursor isolation and
rolls back to bundled engines using the same Rust/native binaries.
The Linux supervisor check also verifies orphan cleanup and forced shutdown after
the ten-second grace period. Both checks run during image builds and against the
final installed non-root image in CI. No live
search provider is needed. Production HTTPS restrictions remain enabled; only
test fixture engines opt into HTTP.

Brave, GitHub, Hacker News, crates.io, Lobsters and Wiby use captured fixtures.
DuckDuckGo and Wikimedia use minimal synthetic protocol fixtures; these verify
adapter contracts, not current provider markup. Live availability still needs a
separate smoke check and can vary with rate limits or provider changes.

An expired pagination session resets only that engine's stored progress. Existing
rows and their positions remain intact; duplicate pages are deduplicated while
the engine replays from page one. Recovery is limited to one reset per engine per
build and the existing ten-round fetch limit. Repeated expiration remains
retryable instead of declaring the engine exhausted or causing a retry storm.

For parser-only timings, keep using `benchmarks/searxng/run-native.sh`; it shares
the production native crate and bridge. Do not mistake those CPU timings for
whole-search latency including providers, queueing and network time.
