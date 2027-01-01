import {
  escapeHtml,
  safeUrl,
  getQueryParam,
  copySearchFilters,
  skeletonsNeeded,
  canLoadNextPage,
  isWithinPreloadRange,
  shouldAutoContinue,
  retryDelayMs,
  isRetryableStatus,
  retryAfterMs,
  SkeletonQueue,
  SSEParser,
  StreamStateReducer,
} from "./search-core.js";

const numSearchSkels = 10;
// Kept at or below `MAX_COUNT` in `main.rs`, which rejects anything larger:
// this is the *requested* page size, not just how many placeholders to draw,
// and the two have to match or the gallery keeps placeholders it can never
// fill.
const numImageSkels = 25;

const MAX_CONSECUTIVE_FAILURES = 3;
const STREAM_IDLE_TIMEOUT_MS = 45000;

// How close to the end of the results the user has to get before the next page
// starts loading.
const PRELOAD_MARGIN_PX = 500;

let renderedCount = 0;
let polling = false;
let batchLoading = false; // prevents multiple skeleton triggers
let currentTab = "general";
let currentKind = "text";
let consecutiveFailures = 0;
let hasMoreResults = true; // server said there could be another page; only fetch it once the user scrolls for it
let lastBatchSize = 0; // distinct results rendered by the most recent page
let retryTimer = null;
let retryAt = 0;
let requestController = null;
let pageSuspended = false;
let resumeSearch = false;
const engineRetryAt = new Map();

// Page-wide state persists across pagination and reconnects.
const seenUrls = new Set();
const urlToDom = new Map();

// A reducer and start position belong to one server window. A new page gets a
// fresh reducer because cache event IDs restart; reconnects reuse it.
let currentPageReducer = null;
let nextPageStart = 0;
let currentPageStart = 0;
let currentPageOrderToken = null;

const searchSkeletons = new SkeletonQueue();
const imageSkeletons = new SkeletonQueue();

// How many results one page of the current tab asks for. The same number is
// used for the request and for the placeholders drawn against it.
function pageSize() {
  return currentKind === "images" ? numImageSkels : numSearchSkels;
}

function get_query() {
  return getQueryParam(location.search, "q");
}

function url(u) {
  return safeUrl(u, location.href);
}

// Set active tab on page load
function setActiveTab() {
  const params = new URLSearchParams(window.location.search);
  currentTab = (params.get("t") || "general").toLowerCase();

  document.querySelectorAll(".search-categories .category").forEach(el => {
    const target = copySearchFilters(location.search, new URLSearchParams({ q: get_query(), t: el.dataset.tab }));
    el.href = `/search?${target}`;
    if (el.dataset.tab === currentTab) {
      currentKind = el.dataset.kind;
      el.classList.add("active");
      el.setAttribute("aria-current", "page");
    } else {
      el.classList.remove("active");
      el.removeAttribute("aria-current");
    }
  });
  for (const key of ["language", "safesearch", "time_range"]) {
    const field = document.getElementById(`search-${key}`);
    if (field && params.has(key)) field.value = params.get(key);
  }
}

addEventListener("DOMContentLoaded", (event) => {
  setActiveTab()
  if (currentKind === "images") {
      createImageSkeletons(pageSize());
  } else {
      createSearchSkeletons(pageSize());
  }
  window.scrollTo(0, 0);
  document.getElementById("load-more").addEventListener("click", loadNextPage);
  document.getElementById("retry-search").addEventListener("click", () => {
    if (batchLoading || Date.now() < retryAt) return;
    clearRetry();
    consecutiveFailures = 0;
    setErrorBanner(null);
    polling = true;
    streamResults(get_query());
  });
  document.getElementById("restart-search").addEventListener("click", () => location.reload());
  setInterval(updateControls, 1000);

  let query = get_query();
  document.querySelector(".search-input").value = query;

  startPolling(query);
});

async function startPolling(query) {
  polling = true;
  currentPageStart = nextPageStart;
  currentPageReducer = new StreamStateReducer();
  lastBatchSize = 0;
  await streamResults(query);
}

function stopPolling() {
  polling = false;
  clearRetry();
  // streamResults' own finally releases batchLoading; releasing it here can
  // race the next auto-started page.
}

function clearRetry() {
  if (retryTimer !== null) {
    clearTimeout(retryTimer);
    retryTimer = null;
  }
  retryAt = 0;
}

function scheduleRetry(query, status, message, retryAfterMs = 0) {
  if (!polling || retryTimer !== null) return;

  if (!isRetryableStatus(status)) {
    stopPolling();
    stopWatchingForEnd();
    hasMoreResults = false;
    dropUnfilledSkeletons();
    setErrorBanner(`${message}. Restart search to begin again.`);
    updateControls();
    return;
  }
  if (status === 429) message = "Search rate limit reached (HTTP 429)";
  onPollFailure(message);
  dropUnfilledSkeletons();
  // The server's rate-limit window is 60s when Retry-After is absent.
  const delay = Math.max(retryDelayMs(status, consecutiveFailures),
    retryAfterMs || (status === 429 ? 60000 : 0));
  retryAt = Date.now() + delay;
  if (consecutiveFailures >= MAX_CONSECUTIVE_FAILURES) {
    polling = false;
    stopWatchingForEnd();
  } else {
    armRetry(query);
  }
  updateControls();
}

function armRetry(query) {
  const retry = () => {
    if (Date.now() < retryAt) {
      retryTimer = setTimeout(retry, Math.min(retryAt - Date.now(), 2147483647));
      return;
    }
    retryTimer = null;
    retryAt = 0;
    if (polling) streamResults(query);
  };
  retryTimer = setTimeout(retry, Math.min(Math.max(0, retryAt - Date.now()), 2147483647));
}

// Extracts `{error: "..."}` from a non-OK JSON response, falling back to
// the raw HTTP status when the body isn't the JSON error envelope the
// server is supposed to send (see `main.rs`'s `ApiErrorBody`).
async function describeError(res) {
  try {
    const body = await res.json();
    if (body && typeof body.error === "string") return body.error;
  } catch (e) {
    // body wasn't JSON — fall through to the status-based message
  }
  return `HTTP ${res.status}`;
}

function setErrorBanner(message) {
  const banner = document.getElementById("query-error-banner");
  if (!banner) return;
  banner.hidden = !message;
  banner.textContent = message || "";
}

function onPollFailure(message) {
  consecutiveFailures += 1;
  const paused = consecutiveFailures >= MAX_CONSECUTIVE_FAILURES;
  setErrorBanner(`${message}. ${paused
    ? "Automatic retries paused. Use Retry search when available."
    : "Waiting before retrying."}`);
}

function onPollSuccess() {
  consecutiveFailures = 0;
  setErrorBanner(null);
}

async function streamResults(query) {
  if (pageSuspended || !polling || batchLoading || query === undefined || query === null) return;
  batchLoading = true;
  requestController = new AbortController();
  updateControls();

  const params = new URLSearchParams({
    tab: currentTab,
    query,
    start: currentPageStart,
    count: pageSize(),
  });
  copySearchFilters(location.search, params);
  if (currentPageOrderToken !== null) {
    params.set("order", currentPageOrderToken);
  }
  if (currentPageReducer.lastEventId !== null) {
    params.set("after", currentPageReducer.lastEventId);
  }

  let receivedTerminal = false;
  let reader;
  let idleTimer;
  const resetIdleTimer = () => {
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => requestController?.abort(), STREAM_IDLE_TIMEOUT_MS);
  };

  try {
    resetIdleTimer();
    const res = await fetch(`/query/stream?${params}`, { signal: requestController.signal });
    if (!res.ok) {
      scheduleRetry(query, res.status, await describeError(res), retryAfterMs(res.headers.get("Retry-After")));
      return;
    }
    if (!res.body) {
      scheduleRetry(query, 0, "empty response");
      return;
    }

    const parser = new SSEParser();
    const decoder = new TextDecoder();
    reader = res.body.getReader();

    parser.on("frame", (frame) => {
      if (receivedTerminal) return;
      // Transport heartbeats are comments, not search progress.
      resetIdleTimer();
      currentPageReducer.processFrame(frame);

      // Meta identifies the exact order being read. Keep it immediately so a
      // disconnect before done reconnects to the same generation.
      if (currentPageReducer.activeOrderToken !== null) {
        currentPageOrderToken = currentPageReducer.activeOrderToken;
      }

      for (const action of currentPageReducer.actions) {
        switch (action.type) {
          case "append":
            renderResult(action);
            break;
          case "updateAttribution":
            updateResultAttribution(action);
            break;
          case "updateEngine":
            renderEngineStatusIncremental(action.name, action.report);
            break;
          case "done":
            resumeSearch = false;
            receivedTerminal = true;
            onPollSuccess();
            hasMoreResults = action.hasMore;
            nextPageStart = action.nextCursor ?? currentPageReducer.serverCursor;
            currentPageOrderToken = action.activeOrderId ?? currentPageOrderToken;
            if (action.hasMore) {
              stopPolling();
              dropUnfilledSkeletons();
              if (lastBatchSize === 0) {
                // Removing placeholders exposes the sentinel again; do not
                // automatically request the same empty window on every layout.
                stopWatchingForEnd();
                if (renderedCount === 0) {
                  setErrorBanner("No results available yet. Check Search engines for source status or try another query.");
                }
              } else {
                watchForEnd();
              }
            } else {
              finishSearch();
            }
            break;
          case "error":
            receivedTerminal = true;
            scheduleRetry(query, action.retryable === false ? 400 : 503, action.message, action.retryAfterMs);
            break;
        }
      }
    });

    while (!receivedTerminal) {
      const { done, value } = await reader.read();
      if (done) break;
      parser.feed(decoder.decode(value, { stream: true }));
    }

    if (!receivedTerminal) {
      const finalChunk = decoder.decode();
      if (finalChunk) parser.feed(finalChunk);
      parser.end();
    }

    if (!receivedTerminal) {
      scheduleRetry(query, 0, "stream disconnected");
    }
  } catch (err) {
    if (!receivedTerminal) {
      scheduleRetry(query, 0, "network error");
    }
  } finally {
    clearTimeout(idleTimer);
    if (reader) reader.cancel().catch(() => {});
    requestController = null;
    batchLoading = false;
    updateControls();
    if (receivedTerminal && !polling && retryAt === 0 && !pageSuspended && !resumeSearch) scheduleContinue();
    resumeInterruptedSearch();
  }
}

function renderResult(action) {
  const result = action.result;
  const url = result.url || result.href;

  // Check if we've already rendered this URL (page-global, persistent)
  if (seenUrls.has(url)) {
    return;
  }

  seenUrls.add(url);
  lastBatchSize++;

  // Get or create skeleton
  const skeleton = currentKind === "images"
    ? imageSkeletons.next(() => makeImageSkeleton())
    : searchSkeletons.next(() => makeSearchSkeleton());

  if (currentKind === "images") {
    renderImageResult(skeleton, result, !!result.cached);
  } else {
    renderSearchResult(skeleton, result, !!result.cached);
  }

  urlToDom.set(url, skeleton);
  renderedCount++;
}

function renderSearchResult(skeleton, result, cached) {
  const enginesHtml = (result.engines || [])
    .map(e => `<span class="engine-tag">${escapeHtml(e)}</span>`)
    .join(" ");
  const href = url(result.url);

  skeleton.innerHTML = `
    <a class="url_header" target="_blank" rel="noopener noreferrer" href="${href}">${escapeHtml(result.url)}</a>
    <h3><a class="name" target="_blank" rel="noopener noreferrer" href="${href}">${escapeHtml(result.title)}</a></h3>
    <p class="description">${escapeHtml(result.description)}</p>
    <div class="engines">
      ${enginesHtml}
      ${cached ? '<span class="engine-tag cached">Cached ✓</span>' : ''}
    </div>
  `;
  skeleton.className = "result";
}

function renderImageResult(skeleton, result, cached) {
  const href = url(result.url);
  const thumbnail = `/thumbnail?url=${encodeURIComponent(result.url)}`;

  skeleton.innerHTML = `
    <a href="${href}" target="_blank" rel="noopener noreferrer" aria-label="${escapeHtml(result.title || "Open image")}">
      <img src="${escapeHtml(thumbnail)}" class="image-thumb" alt="${escapeHtml(result.title || "Search image")}" loading="lazy" decoding="async" referrerpolicy="no-referrer" width="300" height="200">
    </a>
    <button type="button" class="load-image" hidden>Retry preview</button>
    <span class="image-error" role="status" hidden>Preview unavailable. Open image to view source.</span>

    <figcaption>
      <div class="image-title">${escapeHtml(result.title || "")}</div>
      <div class="engines">
        ${(result.engines || []).map(e => `<span class="engine-tag">${escapeHtml(e)}</span>`).join(" ")}
        ${cached ? '<span class="engine-tag cached">Cached ✓</span>' : ''}
      </div>
    </figcaption>
  `;

  skeleton.className = "image-result";
  const image = skeleton.querySelector("img");
  const retry = skeleton.querySelector(".load-image");
  const error = skeleton.querySelector(".image-error");
  image.addEventListener("error", () => {
    image.hidden = true;
    retry.hidden = false;
    error.hidden = false;
  });
  retry.addEventListener("click", () => {
    retry.hidden = true;
    error.hidden = true;
    image.hidden = false;
    image.src = thumbnail;
  });
}

function updateResultAttribution(action) {
  const domElement = urlToDom.get(action.url);
  const enginesContainer = domElement && domElement.querySelector(".engines");
  if (!enginesContainer) return;

  const cachedTag = enginesContainer.querySelector(".engine-tag.cached");
  enginesContainer.replaceChildren();

  for (const engine of action.engines || []) {
    const tag = document.createElement("span");
    tag.className = "engine-tag";
    tag.textContent = engine;
    enginesContainer.appendChild(tag);
  }
  if (cachedTag) enginesContainer.appendChild(cachedTag);
}

function renderEngineStatusIncremental(engineName, report) {
  const container = document.getElementById("engine-status");
  if (!container) return;

  const status = (report.status && report.status.status) || "ok";
  const detail = report.status && report.status.detail;
  const label =
    status === "ok" ? "responded"
    : status === "timed_out" ? "timed out"
    : status === "cooling_down" ? "paused"
    : "failed";

  let row = Array.from(container.querySelectorAll(".engine-status-row"))
    .find(candidate => candidate.dataset.engine === engineName);
  if (!row) {
    row = document.createElement("div");
    row.className = "engine-status-row";
    row.dataset.engine = engineName;
    container.appendChild(row);
  }

  row.title = detail || "";
  if (Number.isFinite(report.retryAfterMs) && report.retryAfterMs > 0) {
    engineRetryAt.set(engineName, Date.now() + report.retryAfterMs);
  } else {
    engineRetryAt.delete(engineName);
  }
  row.innerHTML = `
    <span class="engine-status-dot ${escapeHtml(status)}"></span>
    <span class="engine-status-name">${escapeHtml(engineName)}</span>
    <span class="engine-status-detail">${label}${detail ? `: ${escapeHtml(detail)}` : ""}</span>
  `;
}

// Called once a search has definitively run out of results (`hasMore` is
// false). Any skeletons still sitting in the queue were over-allocated and
// will never be filled — pull them off the page instead of leaving
// permanent loading placeholders, and if nothing was ever rendered at all,
// say so instead of just... showing nothing.
function finishSearch() {
  stopPolling();
  stopWatchingForEnd();
  dropUnfilledSkeletons();

  if (renderedCount === 0) {
    const container = document.querySelector(currentKind === "images" ? ".image-gallery" : ".results-container");
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = currentKind === "images" ? "No images found." : "No results found.";
    container.appendChild(empty);
  }
}

function makeSearchSkeleton() {
  const sk = document.createElement("article");
  sk.className = "result-skeleton";

  sk.innerHTML = `
    <div class="url_header skeleton skeleton-url"></div>
    <h3 class="name skeleton skeleton-title"></h3>
    <p class="description">
      <span class="skeleton skeleton-description"></span>
      <span class="skeleton skeleton-description"></span>
      <span class="skeleton skeleton-description"></span>
    </p>
    <div class="engines">
      <span class="skeleton skeleton-engine"></span>
    </div>
  `;

  document.querySelector(".results-container").appendChild(sk);
  return sk;
}

function makeImageSkeleton() {
  const sk = document.createElement("article");
  sk.className = "result-skeleton";

  sk.innerHTML = `
    <div class="image-thumb skeleton"></div>
    <figcaption>
      <div class="skeleton skeleton-url"></div>
      <div class="skeleton skeleton-engine"></div>
    </figcaption>
  `;

  document.querySelector(".image-gallery").appendChild(sk);
  return sk;
}

function createSearchSkeletons(count) {
  for (let i = 0; i < count; i++) {
    searchSkeletons.push(makeSearchSkeleton());
  }
}

function createImageSkeletons(count) {
  for (let i = 0; i < count; i++) {
    imageSkeletons.push(makeImageSkeleton());
  }
}


// Pulls off any placeholders the current tab has left unfilled. Called both
// when the results run out for good and when a batch comes back empty — either
// way they will never be filled, and a stuck skeleton reads as "still loading"
// forever.
function dropUnfilledSkeletons() {
  const queue = currentKind === "images" ? imageSkeletons : searchSkeletons;
  queue.drain().forEach(sk => sk.remove());
}

// The end-of-results marker, declared in `search.html.hbs` after both result
// containers. Recreated here if it's missing so a stale cached page still
// paginates.
function sentinel() {
  let el = document.getElementById("load-more-sentinel");
  if (!el) {
    el = document.createElement("div");
    el.id = "load-more-sentinel";
    el.setAttribute("aria-hidden", "true");
    document.body.appendChild(el);
  }
  return el;
}

function sentinelInPreloadRange() {
  return isWithinPreloadRange(
    sentinel().getBoundingClientRect().top,
    window.innerHeight,
    PRELOAD_MARGIN_PX
  );
}

let endObserver = null;

// Watching the marker beats listening for `scroll`: an observer reports the
// *state* ("the end of the list is in view"), so a first page too short to
// scroll still loads a second one, and nothing depends on scroll events the
// browser stops sending once the user has reached the bottom.
function watchForEnd() {
  if (endObserver) return;
  endObserver = new IntersectionObserver(
    entries => {
      if (entries.some(e => e.isIntersecting)) loadNextPage();
    },
    { rootMargin: `${PRELOAD_MARGIN_PX}px 0px` }
  );
  endObserver.observe(sentinel());
}

function stopWatchingForEnd() {
  if (!endObserver) return;
  endObserver.disconnect();
  endObserver = null;
}

function loadNextPage() {
  if (pageSuspended || retryAt !== 0) return;
  // `polling` covers the initial request and retries as well as scroll-
  // initiated ones. Do not append placeholders while any of those is still
  // active: a slow initial response used to let every scroll event add
  // another page of skeletons.
  if (!canLoadNextPage({ batchLoading, polling, hasMoreResults })) return;

  lastBatchSize = 0; // Reset for the new page

  if (currentKind === "images") {
    createImageSkeletons(skeletonsNeeded(imageSkeletons.length, pageSize()));
  } else {
    createSearchSkeletons(skeletonsNeeded(searchSkeletons.length, pageSize()));
  }

  startPolling(get_query());
}

function updateControls() {
  const more = document.getElementById("load-more");
  const retry = document.getElementById("retry-search");
  if (!more || !retry) return;
  more.hidden = !hasMoreResults || polling || retryAt !== 0;
  more.disabled = batchLoading;
  retry.hidden = retryAt === 0;
  retry.disabled = batchLoading || Date.now() < retryAt;
  retry.textContent = retryAt > Date.now()
    ? `Retry in ${Math.ceil((retryAt - Date.now()) / 1000)}s`
    : "Retry search";
  document.getElementById("search-progress").textContent = batchLoading
    ? "Loading results..."
    : retryAt !== 0 ? "Search paused."
    : !polling && hasMoreResults ? "More sources may have results. Load more when ready." : "";
  for (const row of document.querySelectorAll(".engine-status-row")) {
    const deadline = engineRetryAt.get(row.dataset.engine);
    if (deadline) {
      row.querySelector(".engine-status-detail").textContent = deadline > Date.now()
        ? `paused: retry in ${Math.ceil((deadline - Date.now()) / 1000)}s`
        : "ready to retry";
    }
  }
}

addEventListener("pagehide", () => {
  pageSuspended = true;
  resumeSearch ||= polling;
  polling = false;
  clearTimeout(retryTimer);
  retryTimer = null;
  requestController?.abort();
});

function resumeInterruptedSearch() {
  if (pageSuspended || !resumeSearch || batchLoading) return;
  resumeSearch = false;
  polling = true;
  if (retryAt > Date.now()) {
    armRetry(get_query());
  } else {
    retryAt = 0;
    streamResults(get_query());
  }
  updateControls();
}

addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  pageSuspended = false;
  resumeInterruptedSearch();
});

// Re-checks, after a batch lands, whether the end of the list is *still* in
// view — the observer alone won't say so, because a target that was already
// intersecting before the batch arrived reports no new entry, and a user
// parked at the bottom of the page produces no scroll events either. This is
// also what carries the retry path: a poll that only succeeded on its second
// or third attempt resolved its caller's promise long ago.
function maybeContinue() {
  if (pageSuspended) return;
  if (
    shouldAutoContinue({
      lastBatchSize,
      inPreloadRange: sentinelInPreloadRange(),
      batchLoading,
      polling,
      hasMoreResults,
    })
  ) {
    loadNextPage();
  }
}

// Deferred so the just-rendered results are laid out before the marker's
// position is measured.
function scheduleContinue() {
  setTimeout(maybeContinue, 0);
}

function onSearchSubmit() {
  document.getElementById("search-type").value = currentTab;
  return true;
}

// `search.html.hbs` wires these up via inline `onsubmit`/`onclick` handlers,
// which look functions up on `window` — plain top-level `function`
// declarations aren't implicitly global anymore now that this file is an ES
// module, so they need to be attached explicitly.
window.onSearchSubmit = onSearchSubmit;
window.get_query = get_query;
