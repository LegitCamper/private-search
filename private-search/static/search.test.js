import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import * as core from "./search-core.js";

const source = readFileSync(new URL("./search.js", import.meta.url), "utf8")
  .replace(/^import\s*\{[\s\S]*?\}\s*from\s*"\.\/search-core.js";/, "");

function harness(fetch, search = "?q=testing", categories = []) {
  const timers = new Map();
  const elements = new Map();
  const created = [];
  const listeners = new Map();
  const observers = new Set();
  let nextTimer = 0;
  let now = Date.now();
  const element = () => ({
    hidden: true, disabled: false, textContent: "", innerHTML: "", dataset: {},
    classList: { add() {}, remove() {} },
    listeners: new Map(),
    appendChild() {}, remove() { this.removed = true; }, setAttribute() {},
    addEventListener(name, callback) { this.listeners.set(name, callback); },
    querySelector() { return element(); }, querySelectorAll() { return []; },
    getBoundingClientRect() { return { top: 0 }; },
  });
  const lookup = (id) => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  const context = vm.createContext({
    ...core, fetch, URLSearchParams, TextDecoder, AbortController,
    Date: class extends Date { static now() { return now; } },
    console: { warn() {} },
    location: { search, href: `https://example.com/search${search}` },
    window: { innerHeight: 800, location: { search }, scrollTo() {} },
    document: {
      getElementById: lookup, querySelector: lookup,
      querySelectorAll: () => categories,
      createElement() { const el = element(); created.push(el); return el; },
    },
    addEventListener(name, callback) { listeners.set(name, callback); }, setInterval() {},
    setTimeout(callback, delay) { timers.set(++nextTimer, { callback, delay }); return nextTimer; },
    clearTimeout(timer) { timers.delete(timer); },
    IntersectionObserver: class {
      constructor(callback) { this.callback = callback; }
      observe() { observers.add(this); }
      disconnect() { observers.delete(this); }
    },
  });
  vm.runInContext(`${source}\n globalThis.app = { startPolling, loadNextPage, renderImageResult, setActiveTab, pageSize,
    state: () => ({ batchLoading, polling, hasMoreResults, consecutiveFailures, retryAt,
      currentPageStart, currentPageOrderToken, lastEventId: currentPageReducer?.lastEventId, seen: seenUrls.size }) };`, context);
  return {
    app: context.app, elements, timers, created,
    dispatch(name, event = {}) { listeners.get(name)?.(event); },
    intersect() { for (const observer of observers) observer.callback([{ isIntersecting: true }]); },
    elapse(milliseconds) { now += milliseconds; },
    async tick() {
      const [id, timer] = timers.entries().next().value;
      timers.delete(id);
      now += timer.delay;
      timer.callback();
      await new Promise(setImmediate);
      return timer.delay;
    },
  };
}

test("configured image tabs and filters reach paginated requests", async () => {
  const category = { dataset: { tab: "photos", kind: "images" }, classList: { add() {}, remove() {} }, setAttribute() {} };
  const urls = [];
  const page = harness(async url => {
    urls.push(url);
    return { ok: false, status: 400, headers: new Headers(), json: async () => ({ error: "stop" }) };
  }, "?q=testing&t=photos&language=de&safesearch=2&time_range=week&order=unrelated", [category]);
  page.app.setActiveTab();
  assert.equal(page.app.pageSize(), 25);
  assert.equal(category.href, "/search?q=testing&t=photos&language=de&safesearch=2&time_range=week");
  await page.app.startPolling("testing");
  const params = new URL(urls[0], "https://example.com").searchParams;
  assert.equal(params.get("tab"), "photos");
  assert.equal(params.get("language"), "de");
  assert.equal(params.get("safesearch"), "2");
  assert.equal(params.get("time_range"), "week");
  assert.equal(params.has("order"), false);
});

function response(frames, onCancel = () => {}) {
  return {
    ok: true,
    body: new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(frames.map(([event, data]) =>
          `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join("")));
      },
      cancel: onCancel,
    }),
  };
}

test("metadata and failed-engine frames do not reset retry backoff", async () => {
  let cancelled = 0;
  const page = harness(async () => response([
    ["meta", { orderId: 1 }],
    ["engine", { engine: "Brave", status: { status: "failed", detail: "blocked" } }],
    ["error", { message: "sources unavailable" }],
  ], () => cancelled++));
  await page.app.startPolling("testing");
  assert.equal(await page.tick(), 3000);
  assert.equal(await page.tick(), 6000);
  assert.equal(page.app.state().consecutiveFailures, 3);
  assert.equal(page.elements.get("query-error-banner").hidden, false);
  assert.equal(cancelled, 3);
  assert.equal(page.app.state().polling, false);
  assert.equal(page.timers.size, 0);
});

test("HTML 429 clears placeholders, bounds retries, and allows manual recovery after cooldown", async () => {
  let calls = 0;
  const page = harness(async () => {
    calls++;
    if (calls <= 3) return {
      ok: false, status: 429, headers: new Headers(),
      json: async () => { throw new SyntaxError("HTML response"); },
    };
    return response([
      ["results", { entries: [{ position: 0, result: { url: "https://example.com/item", title: "Recovered" } }] }],
      ["done", { nextCursor: 1, hasMore: false }],
    ]);
  });
  page.dispatch("DOMContentLoaded");
  await new Promise(setImmediate);
  const skeletons = page.created.filter(el => el.className === "result-skeleton");
  assert.equal(skeletons.length, 10);
  assert.ok(skeletons.every(el => el.removed));
  const banner = page.elements.get("query-error-banner");
  const retry = page.elements.get("retry-search");
  assert.equal(banner.hidden, false);
  assert.match(banner.textContent, /rate limit reached/);
  assert.equal(page.elements.get("search-progress").textContent, "Search paused.");
  assert.equal(await page.tick(), 60000);
  assert.equal(await page.tick(), 60000);
  assert.equal(calls, 3);
  assert.equal(page.timers.size, 0);
  assert.equal(page.app.state().polling, false);
  assert.match(banner.textContent, /Automatic retries paused/);
  assert.equal(retry.hidden, false);
  assert.equal(retry.disabled, true);
  assert.equal(page.elements.get("load-more").hidden, true);
  retry.listeners.get("click")();
  page.app.loadNextPage();
  page.dispatch("pagehide", { persisted: true });
  page.dispatch("pageshow", { persisted: true });
  assert.equal(calls, 3);
  assert.equal(page.timers.size, 0);
  page.elapse(60000);
  page.app.loadNextPage();
  assert.equal(calls, 3);
  retry.listeners.get("click")();
  await new Promise(setImmediate);
  assert.equal(calls, 4);
  assert.equal(page.app.state().seen, 1);
  assert.equal(page.app.state().consecutiveFailures, 0);
  assert.equal(banner.hidden, true);
});

test("done releases loading before continuation without waiting for transport EOF", async () => {
  let calls = 0;
  const page = harness(async () => {
    calls++;
    return response([
      ["results", { entries: [{ position: calls - 1, result: { url: `https://example.com/${calls}`, title: "Result" } }] }],
      ["done", { activeOrderId: 1, nextCursor: calls, hasMore: calls < 3 }],
    ]);
  });
  await page.app.startPolling("testing");
  assert.equal(page.app.state().batchLoading, false);
  await page.tick();
  assert.equal(calls, 2);
  await page.tick();
  assert.equal(calls, 3);
  assert.equal(page.app.state().hasMoreResults, false);
  assert.equal(page.app.state().batchLoading, false);
});

test("empty windows with hasMore stop scroll requests on initial load and pagination", async () => {
  for (const firstPageHasResults of [false, true]) {
    let calls = 0;
    const page = harness(async () => {
      calls++;
      const frames = [];
      if (firstPageHasResults && calls === 1) frames.push([
        "results", { entries: [{ position: 0, result: { url: "https://example.com/item", title: "Result" } }] },
      ]);
      frames.push(["done", { nextCursor: firstPageHasResults ? 1 : 0, hasMore: true }]);
      return response(frames);
    });
    await page.app.startPolling("testing");
    if (firstPageHasResults) {
      page.intersect();
      await new Promise(setImmediate);
    } else {
      assert.match(page.elements.get("query-error-banner").textContent, /No results available/);
    }
    const expectedCalls = firstPageHasResults ? 2 : 1;
    assert.equal(calls, expectedCalls);
    for (let i = 0; i < 5; i++) {
      page.intersect();
      await new Promise(setImmediate);
    }
    while (page.timers.size) await page.tick();
    assert.equal(calls, expectedCalls);
    assert.equal(page.app.state().batchLoading, false);
    assert.equal(page.elements.get("load-more").hidden, false);
    page.app.loadNextPage();
    await new Promise(setImmediate);
    assert.equal(calls, expectedCalls + 1);
  }
});

test("short completed pages remove remaining placeholders while keeping rendered results", async () => {
  const page = harness(async () => response([
    ["results", { entries: [{ position: 0, result: { url: "https://example.com/item", title: "Result" } }] }],
    ["done", { nextCursor: 1, hasMore: true }],
  ]));
  page.dispatch("DOMContentLoaded");
  await new Promise(setImmediate);
  const placeholders = page.created.filter(el => el.className === "result-skeleton");
  assert.equal(placeholders.length, 9);
  assert.ok(placeholders.every(el => el.removed));
  const results = page.created.filter(el => el.className === "result");
  assert.equal(results.length, 1);
  assert.ok(!results[0].removed);
  assert.equal(page.app.state().batchLoading, false);
  assert.equal(page.elements.get("load-more").hidden, false);
});

test("expired order stops retries and offers restart instead", async () => {
  const page = harness(async () => ({
    ok: false, status: 400, headers: new Headers(),
    json: async () => ({ error: "unknown or expired order token" }),
  }));
  await page.app.startPolling("testing");
  assert.equal(page.timers.size, 0);
  assert.equal(page.app.state().polling, false);
  assert.match(page.elements.get("query-error-banner").textContent, /Restart search/);
});

test("typed upstream deadline survives terminal error", async () => {
  const page = harness(async () => response([
    ["error", { message: "paused", retryAfterMs: 120000 }],
  ]));
  await page.app.startPolling("testing");
  assert.equal([...page.timers.values()][0].delay, 120000);
});

test("BFCache resumes interrupted window with order, sequence and dedup intact", async () => {
  const urls = [];
  const page = harness(async (url, { signal }) => {
    urls.push(url);
    if (urls.length > 1) return response([
      ["results", { entries: [{ position: 0, result: { url: "https://example.com/item", title: "Replay" } }] }],
      ["done", { activeOrderId: 42, nextCursor: 1, hasMore: false }],
    ]);
    return {
      ok: true,
      body: new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode(
          'id: 1\nevent: meta\ndata: {"orderId":42}\n\nid: 2\nevent: results\ndata: {"entries":[{"position":0,"result":{"url":"https://example.com/item","title":"Original"}}]}\n\n'
        ));
        signal.addEventListener("abort", () => controller.error(new Error("aborted")));
      } }),
    };
  });
  const initial = page.app.startPolling("testing");
  await new Promise(setImmediate);
  page.dispatch("pagehide", { persisted: true });
  page.dispatch("pageshow", { persisted: true });
  assert.equal(urls.length, 1);
  await initial;
  await new Promise(setImmediate);
  assert.equal(urls.length, 2);
  const resumed = new URL(urls[1], "https://example.com");
  assert.equal(resumed.searchParams.get("order"), "42");
  assert.equal(resumed.searchParams.get("after"), "2");
  assert.equal(resumed.searchParams.get("start"), "0");
  assert.equal(page.app.state().seen, 1);
  assert.equal(page.app.state().hasMoreResults, false);
  assert.equal(page.app.state().batchLoading, false);
});

test("BFCache preserves remaining retry deadline without resetting backoff", async () => {
  let calls = 0;
  const page = harness(async () => {
    calls++;
    return response([["error", { message: "paused", retryAfterMs: 60000 }]]);
  });
  await page.app.startPolling("testing");
  const before = page.app.state();
  page.dispatch("pagehide", { persisted: true });
  assert.equal(page.timers.size, 0);
  page.elapse(10000);
  page.dispatch("pageshow", { persisted: true });
  assert.equal(calls, 1);
  assert.equal(page.app.state().retryAt, before.retryAt);
  assert.equal(page.app.state().consecutiveFailures, 1);
  assert.equal(await page.tick(), 50000);
  assert.equal(calls, 2);
});

test("BFCache leaves completed windows alone", async () => {
  for (const hasMore of [false, true]) {
    let calls = 0;
    const page = harness(async () => {
      calls++;
      return response([["done", { activeOrderId: 42, nextCursor: 0, hasMore }]]);
    });
    await page.app.startPolling("testing");
    page.dispatch("pagehide", { persisted: true });
    page.dispatch("pageshow", { persisted: true });
    await new Promise(setImmediate);
    assert.equal(calls, 1);
    assert.equal(page.app.state().polling, false);
  }
});

test("repeated hide/show waits for aborted fetch before starting replacement", async () => {
  let calls = 0;
  let rejectFirst;
  const page = harness(() => {
    calls++;
    if (calls === 1) return new Promise((_resolve, reject) => { rejectFirst = reject; });
    return Promise.resolve(response([["done", { hasMore: false, nextCursor: 0 }]]));
  });
  const initial = page.app.startPolling("testing");
  for (let index = 0; index < 3; index++) {
    page.dispatch("pagehide", { persisted: true });
    page.app.loadNextPage();
    page.dispatch("pageshow", { persisted: true });
  }
  assert.equal(calls, 1);
  rejectFirst(new Error("aborted"));
  await initial;
  await new Promise(setImmediate);
  assert.equal(calls, 2);
  assert.equal(page.app.state().consecutiveFailures, 0);
});

test("HTTP Retry-After takes precedence over exponential backoff", async () => {
  const page = harness(async () => ({
    ok: false, status: 429, headers: new Headers({ "Retry-After": "60" }),
    json: async () => ({ error: "slow down" }),
  }));
  await page.app.startPolling("testing");
  assert.equal([...page.timers.values()][0].delay, 60000);
});

test("Retry-After accepts seconds, HTTP dates, and invalid values", () => {
  assert.equal(core.retryAfterMs("60"), 60000);
  assert.equal(core.retryAfterMs("Wed, 21 Oct 2015 07:28:00 GMT", Date.UTC(2015, 9, 21, 7, 27)), 60000);
  assert.equal(core.retryAfterMs("nonsense"), 0);
  assert.equal(core.retryAfterMs(null), 0);
});

test("images load lazily through local proxy and retry without contacting source", () => {
  const page = harness(() => { throw new Error("unexpected fetch"); });
  const elements = new Map(["img", ".load-image", ".image-error"].map(selector => {
    const listeners = {};
    return [selector, { hidden: false, listeners,
      addEventListener(name, callback) { listeners[name] = callback; } }];
  }));
  const skeleton = { querySelector: selector => elements.get(selector) };
  const sourceUrl = "https://imgs.search.brave.com/test?image=cat&width=300";
  page.app.renderImageResult(skeleton, { url: sourceUrl, title: "Cat" }, false);
  assert.match(skeleton.innerHTML, /src="\/thumbnail\?url=https%3A/);
  assert.match(skeleton.innerHTML, /loading="lazy"/);
  assert.doesNotMatch(skeleton.innerHTML, /<img[^>]+(?:data-src=| hidden)/);
  const image = elements.get("img");
  const retry = elements.get(".load-image");
  image.listeners.error();
  assert.equal(image.hidden, true);
  assert.equal(retry.hidden, false);
  retry.listeners.click();
  assert.equal(image.src, `/thumbnail?url=${encodeURIComponent(sourceUrl)}`);
  assert.equal(image.hidden, false);
  assert.equal(retry.hidden, true);
});

test("stalled connection aborts and schedules retry instead of loading forever", async () => {
  const page = harness((_url, { signal }) => new Promise((_resolve, reject) => {
    signal.addEventListener("abort", () => reject(new Error("aborted")));
  }));
  const pending = page.app.startPolling("testing");
  assert.equal(await page.tick(), 45000);
  await pending;
  assert.equal(page.app.state().batchLoading, false);
  assert.equal([...page.timers.values()][0].delay, 1000);
});

test("SSE heartbeats cannot keep a stalled search alive indefinitely", async () => {
  let stream;
  const page = harness(async (_url, { signal }) => ({
    ok: true,
    body: new ReadableStream({ start(controller) {
      stream = controller;
      signal.addEventListener("abort", () => controller.error(new Error("aborted")));
    } }),
  }));
  const pending = page.app.startPolling("testing");
  await new Promise(setImmediate);
  const deadline = [...page.timers.keys()][0];
  page.elapse(30000);
  stream.enqueue(new TextEncoder().encode(": heartbeat\n\n"));
  await new Promise(setImmediate);
  assert.ok(page.timers.has(deadline), "heartbeat must not reset the progress deadline");
  await page.tick();
  await pending;
  assert.equal(page.app.state().batchLoading, false);
  assert.equal([...page.timers.values()][0].delay, 1000);
  assert.equal(page.elements.get("query-error-banner").hidden, false);
});
