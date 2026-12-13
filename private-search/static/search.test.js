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
  const listeners = new Map();
  let nextTimer = 0;
  let now = Date.now();
  const element = () => ({
    hidden: true, disabled: false, textContent: "", innerHTML: "", dataset: {},
    classList: { add() {}, remove() {} },
    appendChild() {}, remove() {}, setAttribute() {}, addEventListener() {},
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
    window: { innerHeight: 800, location: { search } },
    document: {
      getElementById: lookup, querySelector: lookup,
      querySelectorAll: () => categories, createElement: element,
    },
    addEventListener(name, callback) { listeners.set(name, callback); }, setInterval() {},
    setTimeout(callback, delay) { timers.set(++nextTimer, { callback, delay }); return nextTimer; },
    clearTimeout(timer) { timers.delete(timer); },
    IntersectionObserver: class { observe() {} disconnect() {} },
  });
  vm.runInContext(`${source}\n globalThis.app = { startPolling, loadNextPage, renderImageResult, setActiveTab, pageSize,
    state: () => ({ batchLoading, polling, hasMoreResults, consecutiveFailures, retryAt,
      currentPageStart, currentPageOrderToken, lastEventId: currentPageReducer?.lastEventId, seen: seenUrls.size }) };`, context);
  return {
    app: context.app, elements, timers,
    dispatch(name, event = {}) { listeners.get(name)?.(event); },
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
