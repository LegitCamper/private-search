"""Supervise loopback engine workers and Rust frontend as one container."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

from source_update import configure_source

ROOT = Path(__file__).resolve().parent


def stop(children):
    for child in children:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 10
    for child in children:
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()


def main():
    environment = dict(os.environ)
    data = Path(environment.get("SEARXNG_STATE_DIR", "data/searxng")).resolve()
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (data / ".runtime.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Search state directory is already in use") from None
        # Reclaim staging left by a killed container without touching a live runtime.
        work = data / "runtime-source"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(mode=0o700)
        try:
            return serve(environment, data, work)
        finally:
            shutil.rmtree(work)


def serve(environment, data, work):
    source = configure_source(environment, work)
    secret_path = data / "secret"
    if not environment.get("SEARXNG_SECRET"):
        try:
            descriptor = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "w") as output:
                output.write(secrets.token_hex(32))
        environment["SEARXNG_SECRET"] = secret_path.read_text().strip()
    if len(environment["SEARXNG_SECRET"]) < 32:
        raise RuntimeError("SEARXNG_SECRET must contain at least 32 characters")
    environment.setdefault("SEARXNG_TOKEN", secrets.token_hex(32))
    if "SEARXNG_PROFILES" in environment:
        raise RuntimeError("SEARXNG_PROFILES was replaced by PRIVATE_SEARCH_CONFIG (TOML)")
    environment.setdefault("PRIVATE_SEARCH_CONFIG", str(ROOT.parent / "private-search.toml"))
    environment.setdefault("SEARXNG_SETTINGS_PATH", str(ROOT / "settings.yml"))
    environment.setdefault("SEARXNG_REVISION", "development")
    settings = Path(environment["SEARXNG_SETTINGS_PATH"]).read_bytes()
    config = Path(environment["PRIVATE_SEARCH_CONFIG"]).read_bytes()
    identity = json.dumps([environment["SEARXNG_REVISION"], environment.get("SEARXNG_CACHE_EPOCH", ""), environment["SEARXNG_SECRET"]]).encode()
    environment["SEARXNG_CACHE_EPOCH"] = hashlib.sha256(identity + settings + config).hexdigest()
    environment["TMPDIR"] = str(data)
    environment["SEARXNG_URL"] = "http://127.0.0.1:8888"
    environment["GITHUB_REPOSITORY"] = "searxng/searxng"
    environment["GITHUB_REF_NAME"] = environment["SEARXNG_REVISION"]
    environment["PYTHONPATH"] = os.pathsep.join([str(ROOT), str(source), environment.get("PYTHONPATH", "")])
    workers = int(environment.get("SEARXNG_WORKERS", "2"))
    if not 1 <= workers <= 16:
        raise RuntimeError("SEARXNG_WORKERS must be between 1 and 16")
    children = []
    stopping = False

    def terminate(_signal, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        backend = subprocess.Popen([
            sys.executable, "-m", "granian", "--interface", "wsgi", "--host", "127.0.0.1",
            "--port", "8888", "--workers", str(workers), "--blocking-threads", "8",
            "--log-level", "error", "app:app",
        ], env=environment, start_new_session=True)
        children.append(backend)
        deadline = time.monotonic() + 90
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while not stopping:
            if backend.poll() is not None:
                raise RuntimeError("SearXNG worker supervisor exited during startup")
            try:
                request = urllib.request.Request(environment["SEARXNG_URL"] + "/healthz", headers={"Authorization": "Bearer " + environment["SEARXNG_TOKEN"]})
                with opener.open(request, timeout=1) as response:
                    if json.load(response)["ready"]:
                        break
            except (OSError, urllib.error.URLError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("SearXNG engines did not become ready within 90 seconds")
            time.sleep(0.1)
        if stopping:
            return 0
        binary = environment.get("PRIVATE_SEARCH_BINARY", str(ROOT.parent / "target/release/private-search"))
        children.append(subprocess.Popen([binary], env=environment, start_new_session=True))
        while not stopping:
            if any(child.poll() is not None for child in children):
                raise RuntimeError("Search service exited; stopping both services")
            time.sleep(0.1)
        return 0
    finally:
        stop(children)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        if isinstance(error, OSError):
            detail += f" (errno {error.errno})"
        print(f"Search startup failed: {detail}", file=sys.stderr)
        sys.exit(1)
