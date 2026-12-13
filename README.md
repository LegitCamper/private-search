# Private Search

A self-hostable private search.

No tracking. FAST AF (I think). Run it yourself.

## Quick Start (Docker)

You can deploy your own instance using Docker with a single command:

```bash
docker run -d \
  -p 8080:8080 \
  -v private-search:/data \
  ghcr.io/legitcamper/private-search:edge
```

http://localhost:8080

Containers now retain the Rust frontend, API, cache and ranking, but delegate
provider requests and engine parsing to the pinned `vendor/searxng` submodule.
Measured Rust bracket-scanning and compact-object conversion helpers run inside
each Python worker, with upstream fallback for unsupported syntax. Engine source
files remain unchanged; no Python-to-Rust engine translation or Nuitka build is
required. The upstream frontend is not loaded or served.

`edge` follows upstream SearXNG after tests, every six hours. `latest` uses the
submodule revision committed on `main`. Publishing an image does not update a
running container: pull and recreate it, or configure your deployment's updater.
Neither channel changes until its entire validation pipeline passes.

See [SearXNG deployment and configuration](searxng/README.md) for engine profiles,
source builds, tests, update gates and rollback. The schedule becomes active when
the workflow reaches `main`; this checkout does not publish anything by itself.

## Categories And Search API

The container ships **General, Tech, Programming, Images, News, Science and Books**.
Edit `private-search.toml` to change engine sets, tab labels/order, language choices
and search defaults. Mount it with `PRIVATE_SEARCH_CONFIG=/config/search.toml`, then
restart; no Rust rebuild is needed. Programming keeps developer-domain ranking
and searches GitHub, crates.io and Stack Overflow by default.

`GET /config` lists configured categories (IDs, labels, result kinds and engine
names), allowed languages and defaults. The homepage and results page use that
same configuration. Native form controls expose language, safe search and time
range; no frontend framework or SearXNG JavaScript is loaded.

```sh
curl -G http://localhost:8080/query \
  --data-urlencode 'tab=programming' --data-urlencode 'query=rust async' \
  --data 'start=0&count=10&language=en&safesearch=1&time_range='
curl -N -G http://localhost:8080/query/stream \
  --data-urlencode 'tab=news' --data-urlencode 'query=space' \
  --data 'start=0&count=10&language=en&safesearch=1&time_range=day'
```

`language`, `safesearch` and `time_range` are optional; omitted values use TOML
defaults. Safe search accepts `0`, `1`, `2`; time range accepts an empty value
(any time), `day`, `week`, `month`, `year`. Language must be in the configured
allowlist. Invalid filters return HTTP 400 JSON. Provider support varies:
safe search is not a universal content guarantee, and upstream skips engines
without time-range support when a time range is requested.

`/query` preserves its single-key response envelope, e.g. `{"Programming": {...}}`;
custom categories use their configured label. SSE event shapes stay unchanged.
Results, order tokens and provider cursors are isolated by search filters and
configuration. Changing filters starts a fresh search; do not reuse `order` or
`after` across them. Query responses use `Cache-Control: no-store`; the private
server-side SQLite cache still serves warm results without contacting providers.

Rust-only mode retains its original four tabs; `/config` returns `search: null`.
TOML engine selection and search filters require the SearXNG bridge. Explicit
filter requests in Rust-only mode return HTTP 400 rather than being ignored.

## Reliable Web Search

This section's API-key and proxy switches describe the retained **Rust-only
adapters**, used by `cargo run` without `SEARXNG_URL`. Container deployments use
SearXNG engine settings instead; `BRAVE_SEARCH_API_KEY` does not configure those
engines. Select and configure upstream API engines in the SearXNG settings file.

Set `BRAVE_SEARCH_API_KEY` to use Brave's supported web and image search APIs
instead of scraping Brave's HTML pages. Supply a subscription with access to
the endpoints you need; any API charges and quotas belong to that subscription.
The key stays on the server and is sent only to Brave's API, never to the browser
or the optional public proxy pool. API failures respect cooldowns and do not
silently fall back to scraping or retry through other IPs.

Without a key, Brave and DuckDuckGo still use their HTML endpoints. Pacing and
backoff reduce load but cannot remove upstream bot blocks. Wikimedia Commons
provides an independent, keyless image source; its media collection is not a
replacement for a general web image index.

## Upstream Request Limits

Brave, DuckDuckGo, Wiby and Wikimedia Commons page fetches are spaced at least three seconds apart per
engine, shared across queries and text/image searches within one process.
Cache hits make no upstream requests. Set `ENGINE_REQUEST_INTERVAL_SECS` to
change the spacing (`0` disables pacing). Queue time does not consume
`ENGINE_TIMEOUT_SECS`, which applies only to the upstream fetch.
When proxy racing is enabled, one fetch can still try multiple routes
(`ENGINE_PROXY_RACERS`, default 1, max 3; `ENGINE_PROXY_WAVES`, default 1,
max 2) — the defaults keep amplification at one upstream request per fetch,
plus the existing direct fallback.

Failures trigger exponential cooldowns (`ENGINE_COOLDOWN_BASE_SECS`, default
60; `ENGINE_COOLDOWN_MAX_SECS`, default 1800). Pagination-session expiry and
query validation errors do not disable an engine globally. Rejected queries
stop paging that source until cache expiry. DuckDuckGo continuation forms remain in
memory for up to one hour; restarting the server loses those sessions.

Thumbnail HTTP 429/503 responses pause that thumbnail host across queries,
honoring `Retry-After` (seconds or HTTP date, default 60s). Other hosts stay
available. The local response returns HTTP 503 with the remaining retry delay;
retries during that delay do not contact the upstream host.

New image orders preserve provider relevance rather than sorting by URL.
Commons continuation survives pages with no usable previews. Existing cached
image orders keep their original order until expiry. Exhausted short result
windows are reused without creating new cache orders on each visit.

Pacing reduces request bursts, but cannot guarantee that upstream services
will accept scraping traffic. Existing cached results and exhaustion flags
remain until cache expiry (`CACHE_MAX_AGE_SECS`, default 86400).

Pacing waits are bounded: an engine already queued behind another waiter is
reported as busy (retry in 5s) rather than holding the request open, and a
cooldown that starts while waiting cancels the fetch before it goes out.

## Engines

The following adapter inventory describes Rust-only mode. Container profiles
are configurable in `private-search.toml`; default sets are listed in its README.

General web results come from Brave, DuckDuckGo, Wikipedia and Wiby. Wiby
indexes the small, lightweight web — it adds an independent source that is
rarely blocked, but it is not a breadth replacement for a major index, so
expect fewer and more niche hits from it. Programming queries additionally
fan out across the site-specific adapters (Stack Exchange, GitHub, GitLab,
crates.io, and so on). There is no Google adapter.

Blocked engines surface in the per-engine status panel with a retry
countdown, and the search page keeps a **More results** and **Restart
search** control so a stalled or expired search can be resumed without a
reload. Streams with no traffic for 45 seconds reconnect with backoff.

Image previews load automatically as they approach the viewport, through a
same-origin `/thumbnail` route. The browser does not contact image hosts for
previews. The server accepts only HTTPS Brave and Wikimedia thumbnail hosts,
rejects redirects and non-raster content, and bounds download size, concurrency
and duration. Thumbnail requests have a separate rate limit from searches;
successful previews cache privately in the browser for one hour. Failed
previews show a retry button instead of a broken image. Clicking an image link
still opens the external source. Brave image pagination never refetches its
single batch.

## Reverse Proxies

Rate limiting keys off the actual socket peer. If you terminate TLS in front
of this app, list the proxy addresses in `TRUSTED_PROXY_IPS`
(comma-separated IPs) so forwarded client-IP headers are honoured from those
peers only; every other peer's headers are ignored. An unparseable value
fails startup. Your proxy must *overwrite* (not append to) the client-IP
header, or a client can still choose its own rate-limit bucket.

## Privacy Caveats

The app's own logs and error messages don't include query text. Rocket's
access log and any reverse-proxy log still record the request URI, which
contains the query — turn those off or scrub them if that matters.

Brave sometimes supplies opaque `/go/v1/` links instead of direct destinations.
Those links stay on `search.brave.com` and may show Brave's link-confirmation
page; they are not fetched ahead of clicks or rewritten to guessed destinations.
Older cached relative links remain until cache expiry.

## Live Reliability Checks

Start an isolated local instance with a fresh `CACHE_DB_PATH` to measure cold
searches without changing your normal cache. From `private-search/`, run:

```sh
npm run test:live -- --base http://127.0.0.1:8080 --output /tmp/search-live.json
```

Optionally pass `--reference http://127.0.0.1:8888` for an owned SearXNG instance
with JSON enabled and `brave`, `duckduckgo`, `wiby`, `wikipedia`, `brave.images`
and `wikicommons.images` enabled. The script spaces searches, alternates system
order, validates results and real thumbnail bytes, tests pagination/reconnects,
and exercises six cached readers. Final probes intentionally exhaust the local
search limit for up to one minute; do not run against a shared instance.

This is a bounded smoke test, not a throughput benchmark or proof of ban
immunity. Response sizes differ (10 text/25 image results here versus the
reference engine batch); both systems share upstream egress and reputation.
Reference malformed URLs are reported separately from app assertions. Use
browser checks for image decoding and controlled tests for upstream failures
that did not occur during the live window.

## SearXNG Engine Experiment

An isolated [compiled SearXNG parser experiment](benchmarks/searxng/README.md)
measures unchanged upstream engine code against a Nuitka-compiled build using
captured responses. Run `bash benchmarks/searxng/run.sh`; it does not change
the production search backend.

Run `bash benchmarks/searxng/run-native.sh --rounds 10 --seconds 1 --output target/searxng-bench/native-converter-results.json` to also test
PyO3 Rust parsing helpers against the same unchanged engines. This compares
interpreted, compiled, and native-helper variants with output parity checks;
results and limitations are documented in the experiment README.

## Upgrading

The cache schema is version 3. A version mismatch drops and recreates the
cache database: cached results disappear and order tokens issued by the old
build stop working, so in-flight searches must be restarted. Static assets
are versioned by package version and revalidate on each release.
