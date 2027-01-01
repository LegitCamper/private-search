"""Offline integration check: real upstream requests/parsers, Granian and Rust."""

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
from html import unescape
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path(os.environ.get("SEARXNG_RUNTIME_ROOT", ROOT))
FIXTURES = ROOT / "search-engines/tests/fixtures"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(url, values=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = values if isinstance(values, bytes) else None if values is None else json.dumps(values).encode()
    request = urllib.request.Request(url, data=body, headers=headers)
    try:
        with OPENER.open(request, timeout=12) as response:
            body = response.read()
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def main():
    requests = []
    cookies = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            assert self.path == "/duckduckgo"
            self.path += "?" + self.rfile.read(int(self.headers["Content-Length"])).decode()
            self.do_GET()

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            query = params.get("q", params.get("query", [""]))[0]
            requests.append((parsed.path, params))
            cookies.append((query, self.headers.get("Cookie", "")))
            if query.startswith("temporary-limit-") and parsed.path == "/search" and sum(
                path == "/search" and entry.get("q") == [query] for path, entry in requests
            ) == 1:
                self.send_error(429)
                return
            if query == "provider-failure" or (query == "partial-failure" and parsed.path == "/github"):
                self.send_error(503)
                return
            if query == "provider-timeout":
                time.sleep(7)
            if parsed.path == "/duckduckgo":
                page = "2" if params.get("vqd") else "1"
                body = (
                    '<html><form><input name="vqd" value="fixture-vqd"></form>'
                    '<div id="links"><div class="web-result"><h2>'
                    f'<a href="https://example.org/ddg/{page}">DuckDuckGo fixture</a></h2>'
                    '<a class="result__snippet">Fixture content</a></div></div></html>'
                ).encode()
            elif parsed.path == "/wikicommons":
                body = json.dumps({"query": {"pages": {"1": {
                    "title": "File:Fixture.jpg", "snippet": "Fixture image",
                    "imageinfo": [{"descriptionurl": "https://commons.wikimedia.org/wiki/File:Fixture.jpg",
                        "url": "https://upload.wikimedia.org/fixture.jpg", "thumburl": "https://upload.wikimedia.org/thumb/fixture.jpg",
                        "mime": "image/jpeg", "width": 640, "height": 480}],
                }}}}).encode()
            elif parsed.path in ("/crates", "/lobsters", "/wiby"):
                filename = {"/crates": "sites/crates_io.json", "/lobsters": "sites/lobsters.html", "/wiby": "wiby.json"}[parsed.path]
                body = (FIXTURES / filename).read_bytes()
            elif parsed.path.startswith("/hackernews/"):
                body = (FIXTURES / "sites/hackernews.json").read_bytes()
            elif parsed.path == "/github":
                body = b"{" if query == "malformed-provider" else b'{"items":[]}' if query == "empty" or query.startswith("temporary-limit-") else (FIXTURES / "sites/github.json").read_bytes()
            else:
                filename = "images_p0.html" if parsed.path == "/images" else "search_p1.html" if params.get("offset") == ["1"] else "search_p0.html"
                body = (FIXTURES / "brave" / filename).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if parsed.path == "/github" else "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=provider.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile(mode="w+") as logs:
        work = Path(directory)
        provider_url = f"http://127.0.0.1:{provider.server_port}/"
        settings = {
            "use_default_settings": True,
            "outgoing": {"request_timeout": 2.0, "max_request_timeout": 3.0},
            "engines": [
                {"name": "brave", "base_url": provider_url, "enable_http": True},
                {"name": "brave.images", "base_url": provider_url},
                {"name": "github", "search_url": provider_url + "github?{query}", "enable_http": True},
                {"name": "hackernews", "base_url": provider_url + "hackernews", "enable_http": True},
                {"name": "duckduckgo", "ddg_url": provider_url + "duckduckgo", "enable_http": True},
                {"name": "crates.io", "search_url": provider_url + "crates", "enable_http": True},
                {"name": "lobste.rs", "search_url": provider_url + "lobsters?q={query}", "enable_http": True},
                {"name": "wiby", "search_url": provider_url + "wiby?q={query}&p={pageno}", "enable_http": True},
                {"name": "wikicommons.images", "wc_api_url": provider_url + "wikicommons", "enable_http": True},
            ],
        }
        (work / "settings.yml").write_text(json.dumps(settings))
        profiles = {
            "general": ["brave", "github", "duckduckgo", "wiby"],
            "tech": ["github", "hackernews", "lobste.rs", "crates.io"],
            "programming": ["brave"], "images": ["brave.images", "wikicommons.images"],
            "news": ["github"], "science": ["brave"], "books": ["github"],
            "docs": ["github"], "photos": ["brave.images"],
            "recovery": ["brave", "github"],
        }
        config = '[search]\nlanguage = "all"\nlanguages = ["all", "en", "de"]\nsafe_search = 1\n'
        for name, names in profiles.items():
            label = "Code & docs <test>" if name == "docs" else name.capitalize()
            kind = "images" if name in ("images", "photos") else "text"
            config += f'\n[[category]]\nid = {json.dumps(name)}\nlabel = {json.dumps(label)}\nkind = {json.dumps(kind)}\nengines = {json.dumps(names)}\n'
        (work / "search.toml").write_text(config)
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            frontend_port = port.getsockname()[1]
        token = secrets.token_hex(32)
        environment = dict(os.environ, SEARXNG_TOKEN=token, SEARXNG_WORKERS="2",
            SEARXNG_STATE_DIR=str(work / "state"), SEARXNG_SETTINGS_PATH=str(work / "settings.yml"),
            PRIVATE_SEARCH_CONFIG=str(work / "search.toml"), ROCKET_PORT=str(frontend_port),
            ROCKET_ADDRESS="127.0.0.1", ROCKET_LOG_LEVEL="off", CACHE_DB_PATH=str(work / "cache.db"),
            STATIC_DIR=os.environ.get("STATIC_DIR", str(ROOT / "private-search/static")),
            TEMPLATE_DIR=os.environ.get("TEMPLATE_DIR", str(ROOT / "private-search/templates")))
        environment.setdefault("PRIVATE_SEARCH_BINARY", str(ROOT / "target/debug/private-search"))
        def start():
            return subprocess.Popen([sys.executable, str(RUNTIME / "searxng/run.py")], cwd=work, env=environment, stdout=logs, stderr=logs)

        stale = work / "state/runtime-source/stale"
        stale.parent.mkdir(parents=True)
        stale.write_text("left by a killed container")
        supervisor = start()
        frontend = f"http://127.0.0.1:{frontend_port}"
        backend = "http://127.0.0.1:8888"

        def ready():
            deadline = time.monotonic() + 100
            while True:
                assert supervisor.poll() is None, "supervisor exited"
                try:
                    if fetch(frontend + "/health")[0] == 200:
                        break
                except OSError:
                    pass
                assert time.monotonic() < deadline, "readiness timeout"
                time.sleep(0.1)

        def stopped():
            for address in (backend + "/healthz", frontend + "/health"):
                try:
                    fetch(address, token=token)
                except OSError:
                    pass
                else:
                    raise AssertionError("child server remained after shutdown")

        try:
            ready()
            assert not stale.exists(), "startup retained abandoned source staging"
            duplicate = start()
            assert duplicate.wait(timeout=5) == 1, "concurrent supervisor reused active state"
            assert fetch(frontend + "/health")[0] == 200, "duplicate startup disrupted live service"
            assert fetch(backend + "/healthz")[0] == 401
            assert fetch(backend + "/healthz", token="wrong" * 8)[0] == 401
            assert fetch(backend + "/search", b"{", token="wrong" * 8)[0] == 401
            assert fetch(backend + "/healthz", token=token)[1]["ready"]

            def search(engine, page=1, query="fixture", kind="text", **options):
                return fetch(backend + "/search", {"query": query, "engine": engine, "page": page, "kind": kind, **options}, token)

            status, metadata = fetch(frontend + "/config")
            assert status == 200 and [category["id"] for category in metadata["categories"]] == list(profiles)
            assert metadata["search"]["languages"] == ["all", "en", "de"]
            for path in ("/", "/search?q=fixture&t=docs"):
                with OPENER.open(frontend + path) as response:
                    html = response.read().decode()
                for label in ("Programming", "News", "Science", "Books", "Code &amp; docs &lt;test&gt;"):
                    assert label in html, label
                assert 'name="language"' in html and 'name="safesearch"' in html and 'name="time_range"' in html
                assert '<option value="1" selected>Moderate</option>' in html

            options = {"language": "en", "safesearch": 2, "time_range": "week"}
            assert search("brave", query="filtered-cursor", **options)[0] == 200
            assert search("brave", page=2, query="filtered-cursor", **options)[0] == 200
            for changed in ({"language": "de"}, {"safesearch": 0}, {"time_range": "month"}):
                assert search("brave", page=2, query="filtered-cursor", **(options | changed))[0] == 409
            assert any(params.get("q") == ["filtered-cursor"] and params.get("tf") == ["pw"] for _, params in requests)
            assert any(query == "filtered-cursor" and "safesearch=strict" in cookie and "ui_lang=en" in cookie for query, cookie in cookies)

            translated_status, translated = search("hackernews")
            assert translated_status == 200 and translated["results"], (translated_status, translated)
            for engine in ("crates.io", "lobste.rs", "wiby", "duckduckgo", "wikicommons.images"):
                status, page = search(engine, kind="images" if engine.endswith(".images") else "text")
                assert status == 200 and page["results"], (engine, status, page)
            duck_status, duck_page = search("duckduckgo", page=2)
            assert duck_status == 200 and duck_page["results"][0]["url"] == "https://example.org/ddg/2", (duck_status, duck_page)
            assert any(params.get("vqd") == ["fixture-vqd"] for _, params in requests)
            first_status, first = search("brave")
            assert first_status == 200 and len(first["results"]) >= 20, (first_status, first)
            second_status, second = search("brave", page=2)
            assert second_status == 200 and second["results"] != first["results"]
            assert any(params.get("offset") == ["1"] for _, params in requests)
            assert search("brave", page=2, query="new-query")[0] == 409
            assert search("duckduckgo", query="aged-cursor")[0] == 200
            for database in (work / "state").rglob("*.db"):
                with sqlite3.connect(database) as connection:
                    for table in ("eng_private_search_cursors", "eng_duckduckgo"):
                        if connection.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                            connection.execute(f"UPDATE {table} SET expire=expire-3601")
            aged_status, aged = search("duckduckgo", page=2, query="aged-cursor")
            assert aged_status == 409, (aged_status, aged)
            recovery_url = frontend + "/query?tab=programming&query=expired-cursor&"
            assert fetch(recovery_url + "start=0&count=5")[0] == 200
            expired = 0
            for database in (work / "state").rglob("*.db"):
                with sqlite3.connect(database) as connection:
                    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='eng_private_search_cursors'").fetchone():
                        expired += connection.execute("UPDATE eng_private_search_cursors SET expire=0").rowcount
            assert expired > 0, "test did not expire backend cursors"
            recovery_status, recovery = fetch(recovery_url + f"start={len(first['results'])}&count=5")
            assert recovery_status == 200 and next(iter(recovery.values()))["results"], (recovery_status, recovery)
            assert any(params.get("offset") == ["1"] and params.get("q") == ["expired-cursor"] for _, params in requests)
            assert search("github", query="empty") == (200, {"results": [], "exhausted": True})
            before = len(requests)
            assert search("github", page=2) == (200, {"results": [], "exhausted": True})
            assert len(requests) == before, "non-paging engine contacted provider"
            for body, status in ((b"{", 400), (b"[]", 400), (b"null", 400), (b"1", 400), (b" " * 16385, 413)):
                assert fetch(backend + "/search", body, token)[0] == status
            valid = {"query": "fixture", "engine": "brave", "page": 1, "kind": "text"}
            for key, invalid in (
                ("query", [None, "", "  ", 1, [], {}, "x" * 8193, "\u00e9" * 4097, "\ud800"]),
                ("engine", [None, "unknown", 1, [], {}]),
                ("page", [None, True, False, 0, -1, 10002, 1.5, "1", [], {}]),
                ("kind", [None, "html", 1, [], {}]),
                ("language", [None, "auto", "not-a-language", 1, [], {}]),
                ("safesearch", [None, True, -1, 3, "1", [], {}]),
                ("time_range", [None, "today", 1, [], {}]),
            ):
                for value in invalid:
                    values = dict(valid, **{key: value})
                    status, response = fetch(backend + "/search", values, token)
                    assert status in (400, 413), (key, status, response)
            assert search("github", kind="images")[0] == 400
            assert search("brave.images", kind="text")[0] == 400
            for values in ({}, {"query": "fixture", "engine": "unknown", "page": 1, "kind": "text"}, {"query": "fixture", "engine": "brave", "page": True, "kind": "text"}):
                assert fetch(backend + "/search", values, token)[0] == 400

            def concurrent(index):
                image = index % 2 == 0
                status, page = search("brave.images" if image else "brave", kind="images" if image else "text")
                assert status == 200
                assert len(page["results"]) == (200 if image else len(first["results"]))
                assert page["exhausted"] == image
                if image:
                    assert all(row["url"].startswith("https://imgs.search.brave.com/") for row in page["results"])

            with ThreadPoolExecutor(max_workers=4) as executor:
                list(executor.map(concurrent, range(12)))
            assert fetch(backend + "/healthz", token=token)[1]["native"]["native_calls"] > 0
            assert fetch(backend + "/healthz", token=token)[1]["native"]["json_native_calls"] > 0
            query_url = frontend + "/query?tab=general&query=rust-fixture&start=0&count=5"
            status, result = fetch(query_url)
            assert status == 200, (status, result)
            before = len(requests)
            cached_status, cached = fetch(query_url)
            assert cached_status == status
            cached_rows = next(iter(cached.values()))["results"]
            fresh_rows = next(iter(result.values()))["results"]
            assert all(row["cached"] for row in cached_rows)
            assert [{key: value for key, value in row.items() if key != "cached"} for row in cached_rows] == [{key: value for key, value in row.items() if key != "cached"} for row in fresh_rows]
            assert len(requests) == before, "warm Rust cache contacted provider"
            assert fetch(frontend + "/query?tab=images&query=image-fixture&start=0&count=5")[0] == 200

            filtered_url = frontend + "/query?tab=programming&query=filter-cache&start=0&count=5&language=en&safesearch=2&time_range=week"
            status, result = fetch(filtered_url)
            assert status == 200 and result["Programming"]["results"], (status, result)
            before = len(requests)
            status, result = fetch(filtered_url)
            assert status == 200 and all(row["cached"] for row in result["Programming"]["results"])
            assert len(requests) == before, "identical filters bypassed cache"
            for old, new in (("language=en", "language=de"), ("safesearch=2", "safesearch=0"), ("time_range=week", "time_range=month"), ("tab=programming", "tab=science")):
                before = len(requests)
                status, result = fetch(filtered_url.replace(old, new))
                assert status == 200 and next(iter(result.values()))["results"], (status, result)
                assert len(requests) > before, (old, "reused another filter/category cache")
            assert any(query == "filter-cache" and "ui_lang=de" in cookie for query, cookie in cookies)
            with OPENER.open(filtered_url.replace("/query?", "/query/stream?")) as response:
                events = [json.loads(line[5:]) for line in response.read().decode().splitlines() if line.startswith("data:")]
            order = next(event["orderId"] for event in events if "orderId" in event)
            stream_url = filtered_url.replace("/query?", "/query/stream?") + f"&order={order}"
            assert fetch(stream_url.replace("language=en", "language=de"))[0] == 400, "order crossed language boundary"
            assert fetch(frontend + "/query?tab=docs&query=fixture&start=0&count=2")[1]["Code & docs <test>"]["results"]
            assert fetch(frontend + "/query?tab=photos&query=fixture&start=0&count=2")[1]["Photos"]["results"]
            for endpoint, query_string in (("/query", "language=auto"), ("/query/stream", "time_range=today"), ("/query", "safesearch=3")):
                assert fetch(frontend + endpoint + "?tab=general&query=fixture&start=0&count=2&" + query_string)[0] == 400
            assert search("brave", query="persisted-cursor")[0] == 200
            assert search("duckduckgo", query="persisted-cursor")[0] == 200
            stable_secret = (work / "state/secret").read_bytes()
            assert (work / "state/secret").stat().st_mode & 0o777 == 0o600
            supervisor.send_signal(signal.SIGTERM)
            assert supervisor.wait(timeout=15) == 0
            stopped()
            old_token = token
            token = secrets.token_hex(32)
            environment["SEARXNG_TOKEN"] = token
            supervisor = start()
            ready()
            assert fetch(backend + "/healthz", token=old_token)[0] == 401
            assert (work / "state/secret").read_bytes() == stable_secret
            before = len(requests)
            restarted_status, restarted = fetch(query_url)
            assert restarted_status == 200 and restarted == cached, (restarted_status, restarted)
            assert len(requests) == before, "restart discarded warm Rust cache"
            assert search("brave", page=2, query="persisted-cursor")[0] == 200
            assert search("duckduckgo", page=2, query="persisted-cursor")[0] == 200

            supervisor.send_signal(signal.SIGINT)
            assert supervisor.wait(timeout=15) == 0
            stopped()
            environment["SEARXNG_CACHE_EPOCH"] = "changed-fixture-config"
            supervisor = start()
            ready()
            assert search("brave", page=2, query="persisted-cursor")[0] == 409
            before = len(requests)
            assert fetch(query_url)[0] == 200
            assert len(requests) > before, "changed config reused old Rust namespace"
            assert search("github", query="malformed-provider")[0] == 502
            assert fetch(frontend + "/query?tab=general&query=partial-failure&start=0&count=5")[0] == 200
            assert search("brave", query="provider-timeout")[0] == 504
            assert search("brave", query="provider-failure")[0] >= 500
            assert fetch(frontend + "/query?tab=tech&query=provider-failure&start=0&count=5")[0] >= 500
            supervisor.send_signal(signal.SIGTERM)
            assert supervisor.wait(timeout=15) == 0
            stopped()
            # Short deadlines apply only to this owned fixture provider.
            settings["search"] = {"suspended_times": {"SearxEngineTooManyRequests": 2}}
            (work / "settings.yml").write_text(json.dumps(settings))
            environment.update(SEARXNG_WORKERS="1", ENGINE_COOLDOWN_BASE_SECS="1",
                               ENGINE_COOLDOWN_MAX_SECS="4", ENGINE_REQUEST_INTERVAL_SECS="0")
            supervisor = start()
            ready()
            for seeded in (True, False):
                query = "temporary-limit-suspended" if seeded else "temporary-limit-fresh"
                if seeded:
                    status, body = search("brave", query=query)
                    assert status == 502 and json.loads(body)["code"] == "rate_limited"
                endpoint = frontend + f"/query?tab=recovery&query={query}&start=0&count=5"
                with OPENER.open(endpoint.replace("/query?", "/query/stream?")) as response:
                    events = [json.loads(line[5:]) for line in response.read().decode().splitlines()
                              if line.startswith("data:")]
                report = next(event for event in events if event.get("engine") == "brave")
                assert report["status"]["status"] == ("cooling_down" if seeded else "failed"), report
                assert 0 < report["retryAfterMs"] <= 2100, report
                assert events[-1]["retryAfterMs"] > 0, events[-1]
                before = len(requests)
                assert fetch(endpoint)[0] == 503
                assert len(requests) == before, "cooldown contacted a suspended provider"
                time.sleep(2.1)
                status, result = fetch(endpoint)
                assert status == 200 and result["Recovery"]["results"], (status, result)
                assert len(requests) > before, "empty cache prevented recovery"

            update_url = frontend + "/query?tab=news&query=runtime-source&start=0&count=5"
            status, original_results = fetch(update_url)
            assert status == 200 and original_results["News"]["results"]
            original_results = fetch(update_url)[1]
            assert all(row["cached"] for row in original_results["News"]["results"])
            original_revision = fetch(backend + "/healthz", token=token)[1]["revision"]
            assert search("duckduckgo", query="source-cursor")[0] == 200
            supervisor.send_signal(signal.SIGTERM)
            assert supervisor.wait(timeout=15) == 0
            stopped()

            # Change an actual engine parser, keeping the existing Rust/native binaries.
            candidate = work / "candidate.tar"
            upstream = RUNTIME / "vendor/searxng"
            engine = "searx/engines/github.py"
            original_engine = (upstream / engine).read_text()
            updated_engine = original_engine.replace("'title': item.get('full_name'),", "'title': 'Runtime update fixture',")
            assert updated_engine != original_engine
            def source_filter(member):
                if set(Path(member.name).parts) & {".git", "__pycache__"} or member.name == "./" + engine:
                    return None
                return member
            with tarfile.open(candidate, "w") as output:
                output.add(upstream, arcname=".", filter=source_filter)
                contents = updated_engine.encode()
                member = tarfile.TarInfo(engine)
                member.size = len(contents)
                output.addfile(member, io.BytesIO(contents))
            digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
            previous_static = environment["STATIC_DIR"]
            update_static = work / "update-static"
            shutil.copytree(previous_static, update_static)
            if not (update_static / "source.tar.gz").exists():
                with tarfile.open(update_static / "source.tar.gz", "w:gz") as output:
                    output.add(ROOT / "README.md", arcname="README.md")
            environment.update(STATIC_DIR=str(update_static), SEARXNG_SOURCE_ARCHIVE=str(candidate), SEARXNG_SOURCE_SHA256=digest)
            supervisor = start()
            ready()
            assert fetch(backend + "/healthz", token=token)[1]["revision"] == "source-" + digest
            assert search("duckduckgo", page=2, query="source-cursor")[0] == 409, "source update reused old engine cursor"
            before = len(requests)
            status, updated = fetch(update_url)
            assert status == 200 and updated["News"]["results"]
            assert all(row["title"] == "Runtime update fixture" for row in updated["News"]["results"]), updated
            assert len(requests) > before, "source update reused stale Rust results"
            with OPENER.open(frontend + "/static/source.tar.gz?v=" + digest) as response:
                with tarfile.open(fileobj=io.BytesIO(response.read())) as published:
                    assert published.extractfile("vendor/searxng/" + engine).read() == contents
                    assert published.extractfile("README.md").read()
            with OPENER.open(frontend) as response:
                assert "/static/source.tar.gz?v=" + digest in unescape(response.read().decode())
            warm_updated = fetch(update_url)
            supervisor.send_signal(signal.SIGTERM)
            assert supervisor.wait(timeout=15) == 0
            stopped()
            assert not list((work / "state").glob("runtime-*")), "shutdown leaked source staging directories"
            supervisor = start()
            ready()
            before = len(requests)
            assert fetch(update_url) == warm_updated, "same source restart discarded warm results"
            assert len(requests) == before, "same source restart contacted provider"
            supervisor.send_signal(signal.SIGTERM)
            assert supervisor.wait(timeout=15) == 0
            stopped()
            environment["SEARXNG_SOURCE_SHA256"] = "0" * 64
            supervisor = start()
            assert supervisor.wait(timeout=10) == 1, "bad update started services"
            stopped()
            del environment["SEARXNG_SOURCE_ARCHIVE"], environment["SEARXNG_SOURCE_SHA256"]
            environment["STATIC_DIR"] = previous_static
            supervisor = start()
            ready()
            assert fetch(backend + "/healthz", token=token)[1]["revision"] == original_revision
            before = len(requests)
            rolled_back = fetch(update_url)
            assert rolled_back == (200, original_results), ("rollback failed to restore bundled results", original_results, rolled_back)
            assert len(requests) == before, "rollback discarded original warm results"
            assert search("github")[1]["results"][0]["title"] != "Runtime update fixture"
            assert search("duckduckgo", page=2, query="source-cursor")[0] == 200
            supervisor.send_signal(signal.SIGTERM)
            assert supervisor.wait(timeout=15) == 0
            stopped()
            for kill_backend in (False, True):
                supervisor = start()
                ready()
                children = [int(value) for value in Path(f"/proc/{supervisor.pid}/task/{supervisor.pid}/children").read_text().split()]
                assert len(children) == 2, children
                victim = next(pid for pid in children if (b"granian" in Path(f"/proc/{pid}/cmdline").read_bytes()) == kill_backend)
                os.kill(victim, signal.SIGKILL)
                assert supervisor.wait(timeout=15) == 1, "child crash did not fail supervisor"
                stopped()

            environment["PRIVATE_SEARCH_BINARY"] = str(work / "missing-binary")
            supervisor = start()
            assert supervisor.wait(timeout=100) == 1
            stopped()
            for key, value in (("SEARXNG_WORKERS", "0"), ("SEARXNG_WORKERS", "17"), ("SEARXNG_SECRET", "short")):
                invalid_environment = dict(environment, **{key: value})
                failed = subprocess.run([sys.executable, str(RUNTIME / "searxng/run.py")], cwd=work, env=invalid_environment, stdout=logs, stderr=logs, timeout=5)
                assert failed.returncode == 1, (key, value)
            configuration_environment = dict(environment,
                PRIVATE_SEARCH_BINARY=os.environ.get("PRIVATE_SEARCH_BINARY", str(ROOT / "target/debug/private-search")),
                CACHE_DB_PATH=str(work / "must-not-exist.db"))
            for endpoint in (
                "https://127.0.0.1:8888", "http://example.org", "http://localhost:8888",
                "http://127.0.0.1:8888/search", "http://127.0.0.1:8888/?q=secret",
                "http://127.0.0.1:8888/#secret", "http://user:pass@127.0.0.1:8888/",
            ):
                failed = subprocess.run([configuration_environment["PRIVATE_SEARCH_BINARY"]], cwd=work,
                    env=dict(configuration_environment, SEARXNG_URL=endpoint), stdout=logs, stderr=logs, timeout=5)
                assert failed.returncode != 0, endpoint
            assert not (work / "must-not-exist.db").exists(), "invalid backend config touched cache DB"
            logs.flush()
            logs.seek(0)
            captured = logs.read()
            assert token not in captured and stable_secret.decode() not in captured
            assert "provider-timeout" not in captured and "malformed-provider" not in captured
            print("runtime integration: configurable categories, filter forwarding, cache/order/cursor isolation, parsers, concurrency, hostile requests, cursor recovery, restart persistence, cache invalidation, upstream failures, source updates/rollback/publication, crash cleanup and secret-safe logs passed")
        except BaseException:
            logs.seek(0)
            print(logs.read()[-6000:], file=sys.stderr)
            raise
        finally:
            if supervisor.poll() is None:
                supervisor.terminate()
                supervisor.wait(timeout=15)
            provider.shutdown()
            provider.server_close()


if __name__ == "__main__":
    main()
