"""Activate an operator-pinned source archive using existing Python dependencies."""

import hashlib
from pathlib import Path
import re
import shutil
import tarfile

from native_bridge import verify_source

ROOT = Path(__file__).resolve().parent


def configure_source(environment, work):
    bundled = ROOT.parent / "vendor/searxng"
    archive_path = environment.get("SEARXNG_SOURCE_ARCHIVE")
    if not archive_path:
        if environment.get("SEARXNG_SOURCE_SHA256"):
            raise RuntimeError("SEARXNG_SOURCE_SHA256 requires SEARXNG_SOURCE_ARCHIVE")
        return bundled
    expected = environment.get("SEARXNG_SOURCE_SHA256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError("SEARXNG_SOURCE_SHA256 must pin the archive's SHA-256")
    archive = work / "upstream.tar"
    shutil.copyfile(archive_path, archive)
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise RuntimeError("SearXNG source archive checksum mismatch")
    source = work / "source"
    with tarfile.open(archive) as incoming:
        # data filtering rejects escaping paths/links and special files.
        incoming.extractall(source, filter="data")
    # ponytail: source-only updates; dependency changes require a new image.
    for name in ("requirements.txt", "requirements-server.txt"):
        if (source / name).read_bytes() != (bundled / name).read_bytes():
            raise RuntimeError("SearXNG dependencies changed; update the image before activating this source")
    verify_source((source / "searx/utils.py").read_text())
    revision = "source-" + expected
    values = dict(VERSION_STRING=revision, VERSION_TAG=revision, DOCKER_TAG=revision,
                  GIT_URL="https://github.com/searxng/searxng", GIT_BRANCH=revision)
    (source / "searx/version_frozen.py").write_text("".join(f"{key} = {value!r}\n" for key, value in values.items()))

    static = Path(environment.get("STATIC_DIR", ROOT.parent / "private-search/static"))
    published = work / "static"
    shutil.copytree(static, published, ignore=shutil.ignore_patterns("source.tar.gz"))
    # Preserve matching application source; replace only the upstream subtree.
    with tarfile.open(static / "source.tar.gz", "r|gz") as original, tarfile.open(published / "source.tar.gz", "w|gz") as output:
        for member in original:
            name = member.name.removeprefix("./").rstrip("/")
            if name != "vendor/searxng" and not name.startswith("vendor/searxng/"):
                output.addfile(member, original.extractfile(member) if member.isfile() else None)
        output.add(source, arcname="vendor/searxng")
    archive.unlink()
    environment["STATIC_DIR"] = str(published)
    environment["SOURCE_ARCHIVE_URL"] = "/static/source.tar.gz?v=" + expected
    environment["SEARXNG_REVISION"] = revision
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return source
