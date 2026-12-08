import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { parseArgs } from "node:util";
import { setTimeout as delay } from "node:timers/promises";
import { SSEParser, StreamStateReducer } from "../static/search-core.js";

const { values } = parseArgs({ options: {
  base: { type: "string" }, reference: { type: "string" }, output: { type: "string" },
} });
assert(values.base, "Usage: node scripts/live-test.mjs --base http://127.0.0.1:PORT [--reference URL] [--output report.json]");
for (const address of [values.base, values.reference].filter(Boolean)) {
  assert(["127.0.0.1", "localhost", "[::1]"].includes(new URL(address).hostname),
    "Run against owned local instances, not public services");
}

const report = { startedAt: new Date().toISOString(), samples: [], checks: [], thumbnails: [] };
const cases = [
  ["general", "rust programming language"],
  ["images", "cats"],
  ["general", "best hiking boots"],
  ["images", "mountain landscape"],
  ["general", "weather radar"],
  ["images", "red bicycle"],
  ["general", "caf\u00e9 cr\u00e8me"],
  ["tech", "rust"],
  ["programming", "serde"],
];

async function search(tab, query, options = {}) {
  const started = performance.now();
  const result = { system: "private-search", tab, query, results: [], renderedUrls: [], engines: [], firstResultMs: null };
  const reducer = options.reducer || new StreamStateReducer();
  const parameters = new URLSearchParams({ tab, query, start: 0, count: tab === "images" ? 25 : 10, ...options.parameters });
  const response = await fetch(`${values.base}/query/stream?${parameters}`, { signal: AbortSignal.timeout(25000) });
  result.status = response.status;
  if (!response.ok) {
    result.error = await response.text();
    result.elapsedMs = Math.round(performance.now() - started);
    return result;
  }
  const parser = new SSEParser();
  let finished = false;
  parser.on("frame", frame => {
    if (finished) return;
    reducer.processFrame(frame);
    result.renderedUrls.push(...reducer.actions.filter(action => action.type === "append").map(action => action.result.url));
    if (frame.id) result.lastSequence = frame.id;
    if (frame.event === "meta") result.meta = frame.data;
    if (frame.event === "engine") result.engines.push(frame.data);
    if (frame.event === "results") {
      const entries = frame.data.entries || frame.data.results || [frame.data];
      result.results.push(...entries.map(entry => entry.result));
      result.firstResultMs ??= Math.round(performance.now() - started);
      if (options.disconnectAfterResults) finished = true;
    }
    if (frame.event === "done") { result.done = frame.data; finished = true; }
    if (frame.event === "error") { result.error = frame.data; finished = true; }
  });
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  try {
    while (!finished) {
      const { done, value } = await reader.read();
      if (done) break;
      parser.feed(decoder.decode(value, { stream: true }));
    }
    if (!finished) {
      parser.feed(decoder.decode());
      parser.end();
    }
    if (!finished) result.error = "stream ended without a terminal event";
  } finally {
    await reader.cancel().catch(() => {});
  }
  result.elapsedMs = Math.round(performance.now() - started);
  return result;
}

function validHttpUrl(value) {
  if (!/^https?:\/\/[^/\\\s]/.test(value)) return false;
  try {
    const url = new URL(value);
    return Boolean(url.hostname) && !url.username && !url.password;
  } catch {
    return false;
  }
}

async function reference(tab, query) {
  const started = performance.now();
  const engines = tab === "images" ? "brave.images,wikicommons.images" : "brave,duckduckgo,wiby,wikipedia";
  const parameters = new URLSearchParams({ q: query, format: "json", engines, language: "en-US", safesearch: "0" });
  const response = await fetch(`${values.reference}/search?${parameters}`, { signal: AbortSignal.timeout(25000) });
  const body = await response.json();
  return { system: "searxng", tab, query, status: response.status,
    elapsedMs: Math.round(performance.now() - started), results: body.results || [],
    engines: body.unresponsive_engines || [], error: response.ok ? null : body };
}

async function check(name, probe) {
  try {
    const details = await probe();
    report.checks.push({ name, passed: true, details });
    console.log(`PASS ${name}`);
  } catch (error) {
    report.checks.push({ name, passed: false, error: error.message });
    console.log(`FAIL ${name}: ${error.message}`);
  }
}

for (const [index, [tab, query]] of cases.entries()) {
  const runners = [["private-search", () => search(tab, query)]];
  if (values.reference && ["general", "images"].includes(tab)) runners.push(["searxng", () => reference(tab, query)]);
  if (index % 2) runners.reverse();
  for (const [system, run] of runners) {
    await delay(3500);
    try {
      const sample = await run();
      sample.invalidUrls = sample.results.filter(result => !validHttpUrl(result.url)).map(result => result.url);
      report.samples.push(sample);
      console.log(`${sample.system} ${tab} ${JSON.stringify(query)}: ${sample.results.length} results, ${sample.elapsedMs}ms, ${sample.error ? "ERROR" : "OK"}`);
      if (sample.invalidUrls.length) console.log(`WARN ${sample.system}: ${sample.invalidUrls.length} malformed result URLs`);
    } catch (error) {
      report.samples.push({ system, tab, query, error: error.message, results: [] });
      console.log(`FAIL ${system} ${tab} ${JSON.stringify(query)}: ${error.message}`);
    }
  }
}

const samples = report.samples.filter(sample => sample.system === "private-search");
for (const sample of samples) {
  await check(`${sample.tab}: ${sample.query} produces valid unique results`, () => {
    assert.equal(sample.status, 200);
    assert(!sample.error, JSON.stringify(sample.error));
    assert(sample.done, "missing terminal event");
    assert(sample.results.length > 0, "no results");
    assert.equal(new Set(sample.results.map(result => result.url)).size, sample.results.length);
    assert(sample.results.every(result => validHttpUrl(result.url) && result.title));
    return { count: sample.results.length, firstResultMs: sample.firstResultMs, elapsedMs: sample.elapsedMs };
  });
}

for (const sample of samples.filter(sample => sample.tab === "images")) {
  for (const image of sample.results.slice(0, 3)) {
    await check(`thumbnail: ${sample.query} ${sample.results.indexOf(image) + 1}`, async () => {
      const started = performance.now();
      const response = await fetch(`${values.base}/thumbnail?${new URLSearchParams({ url: image.url })}`, { signal: AbortSignal.timeout(18000) });
      const bytes = Buffer.from(await response.arrayBuffer());
      const metrics = { query: sample.query, source: new URL(image.url).hostname, status: response.status,
        bytes: bytes.length, elapsedMs: Math.round(performance.now() - started), contentType: response.headers.get("content-type") };
      report.thumbnails.push(metrics);
      assert.equal(response.status, 200);
      assert.match(metrics.contentType, /^image\/(jpeg|png|gif|webp|avif)/);
      assert.match(response.headers.get("cache-control"), /private/);
      assert(bytes.length > 0 && bytes.length <= 2 * 1024 * 1024);
      assert(bytes[0] === 0xff || bytes.subarray(1, 4).toString() === "PNG"
        || bytes.subarray(0, 3).toString() === "GIF" || bytes.subarray(0, 4).toString() === "RIFF"
        || bytes.subarray(4, 8).toString() === "ftyp", "unrecognized image signature");
      return metrics;
    });
  }
}

for (const tab of ["general", "images"]) {
  const first = samples.find(sample => sample.tab === tab && sample.done?.hasMore);
  if (!first) continue;
  await check(`${tab} pagination advances without duplicates`, async () => {
    const second = await search(tab, first.query, { parameters: {
      start: first.done.nextCursor, order: first.done.activeOrderId,
    } });
    assert(!second.error, JSON.stringify(second.error));
    assert(second.done);
    assert(second.results.length > 0, "no second page");
    const previous = new Set(first.results.map(result => result.url));
    assert(second.results.every(result => !previous.has(result.url)), "page repeats earlier results");
    return { count: second.results.length, elapsedMs: second.elapsedMs };
  });
}

const cached = samples.find(sample => sample.tab === "general" && sample.results.length);
if (cached) {
  await check("six concurrent cached readers complete consistently", async () => {
    const readers = await Promise.all(Array.from({ length: 6 }, () => search(cached.tab, cached.query)));
    for (const reader of readers) {
      assert(!reader.error, JSON.stringify(reader.error));
      assert(reader.done);
      assert.deepEqual(reader.results.map(result => result.url), readers[0].results.map(result => result.url));
      assert(reader.meta.cached, "warm reader missed cache");
    }
    return { readers: readers.length, slowestMs: Math.max(...readers.map(reader => reader.elapsedMs)) };
  });
  await check("disconnect resumes same order without duplicate rendering", async () => {
    const reducer = new StreamStateReducer();
    const partial = await search(cached.tab, cached.query, { disconnectAfterResults: true, reducer });
    assert(partial.lastSequence && partial.meta?.orderId, "missing resume coordinates");
    const resumed = await search(cached.tab, cached.query, { reducer, parameters: {
      order: partial.meta.orderId, after: partial.lastSequence,
    } });
    assert(!resumed.error, JSON.stringify(resumed.error));
    assert(resumed.done);
    const urls = [...partial.renderedUrls, ...resumed.renderedUrls];
    assert.equal(new Set(urls).size, urls.length, "duplicate rendering");
    assert.deepEqual(urls, cached.results.map(result => result.url), "resume changed or lost results");
    assert(reducer.isComplete);
    return { initial: partial.results.length, replayed: resumed.results.length, rendered: urls.length };
  });
}

await check("invalid thumbnail destinations fail before outbound requests", async () => {
  for (const url of ["http://127.0.0.1/private", "file:///etc/passwd", "https://example.com/image.jpg"]) {
    const response = await fetch(`${values.base}/thumbnail?${new URLSearchParams({ url })}`, { signal: AbortSignal.timeout(5000) });
    assert.equal(response.status, 400);
    await response.body.cancel();
  }
});

await check("invalid search windows fail without upstream work", async () => {
  for (const count of [0, 999]) {
    const response = await fetch(`${values.base}/query/stream?${new URLSearchParams({ tab: "general", query: "rust", start: 0, count })}`, { signal: AbortSignal.timeout(5000) });
    assert.equal(response.status, 400);
    await response.body.cancel();
  }
});

await check("search rate limit bounds local requests independently of thumbnails", async () => {
  let limited = false;
  for (let attempt = 0; attempt < 31; attempt++) {
    const response = await fetch(`${values.base}/query?tab=bogus&query=rust&start=0&count=1`, { signal: AbortSignal.timeout(5000) });
    await response.body.cancel();
    if (response.status === 429) { limited = true; break; }
    assert.equal(response.status, 400);
  }
  assert(limited, "search limiter did not engage");
  const response = await fetch(`${values.base}/thumbnail?url=https%3A%2F%2Fexample.com%2Fimage.jpg`, { signal: AbortSignal.timeout(5000) });
  assert.equal(response.status, 400, "search rate limit leaked into thumbnail bucket");
  await response.body.cancel();
});

report.finishedAt = new Date().toISOString();
report.passed = report.checks.every(result => result.passed)
  && report.samples.every(sample => !sample.error);
if (values.output) await writeFile(values.output, `${JSON.stringify(report, null, 2)}\n`);
console.log(`${report.checks.filter(result => result.passed).length}/${report.checks.length} checks passed`);
process.exitCode = report.passed ? 0 : 1;
