"""Offline source activation checks; run with python searxng/test_source_update.py."""

import hashlib
import io
import os
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(os.environ.get("SEARXNG_RUNTIME_ROOT", Path(__file__).resolve().parents[1])) / "searxng"))
from source_update import ROOT, configure_source


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        bundled = ROOT.parent / "vendor/searxng"
        candidate = root / "candidate"
        (candidate / "searx").mkdir(parents=True)
        for name in ("requirements.txt", "requirements-server.txt", "searx/utils.py"):
            shutil.copyfile(bundled / name, candidate / name)
        (candidate / "searx/new_engine.py").write_text("# updated engine\n")
        static = root / "assets"
        static.mkdir()
        (static / "search.js").write_text("// existing frontend\n")
        with tarfile.open(static / "source.tar.gz", "w:gz") as output:
            for name, contents in (("README.md", b"app source"), ("vendor/searxng/obsolete.py", b"old engine")):
                member = tarfile.TarInfo(name)
                member.size = len(contents)
                output.addfile(member, io.BytesIO(contents))
        archive = root / "update.tar"

        def pack():
            with tarfile.open(archive, "w") as output:
                for path in sorted(candidate.iterdir()):
                    output.add(path, arcname=path.name)
            return hashlib.sha256(archive.read_bytes()).hexdigest()

        digest = pack()
        environment = dict(STATIC_DIR=str(static), SEARXNG_SOURCE_ARCHIVE=str(archive), SEARXNG_SOURCE_SHA256=digest)
        with tempfile.TemporaryDirectory(dir=root) as work:
            active = dict(environment)
            source = configure_source(active, Path(work))
            assert (source / "searx/new_engine.py").exists()
            assert active["SEARXNG_REVISION"] == "source-" + digest
            assert digest in active["SOURCE_ARCHIVE_URL"]
            assert (Path(active["STATIC_DIR"]) / "search.js").read_bytes() == (static / "search.js").read_bytes()
            with tarfile.open(Path(active["STATIC_DIR"]) / "source.tar.gz") as published:
                assert published.extractfile("README.md").read() == b"app source"
                assert "vendor/searxng/obsolete.py" not in published.getnames()
                assert published.extractfile("vendor/searxng/searx/new_engine.py").read() == b"# updated engine\n"
                assert digest.encode() in published.extractfile("vendor/searxng/searx/version_frozen.py").read()
            assert not (candidate / "searx/version_frozen.py").exists(), "activation modified mounted source"
        assert configure_source({}, root) == bundled, "unset override must roll back to bundled source"

        def rejected(values, expected):
            before = dict(values)
            with tempfile.TemporaryDirectory(dir=root) as work:
                try:
                    configure_source(values, Path(work))
                except (RuntimeError, OSError, tarfile.TarError) as error:
                    assert expected in str(error), str(error)
                else:
                    raise AssertionError("invalid update activated")
            assert values == before, "failed update changed activation environment"

        rejected(dict(SEARXNG_SOURCE_SHA256=digest), "requires")
        rejected(dict(environment, SEARXNG_SOURCE_SHA256=""), "must pin")
        rejected(dict(environment, SEARXNG_SOURCE_SHA256="0" * 64), "checksum mismatch")
        (candidate / "requirements.txt").write_text("unknown-package==1\n")
        rejected(dict(environment, SEARXNG_SOURCE_SHA256=pack()), "dependencies changed")
        shutil.copyfile(bundled / "requirements.txt", candidate / "requirements.txt")
        with (candidate / "searx/utils.py").open("a") as output:
            output.write("\ndef js_find_matching_bracket(text, start):\n    return 0\n")
        rejected(dict(environment, SEARXNG_SOURCE_SHA256=pack()), "helper changed")
        shutil.copyfile(bundled / "searx/utils.py", candidate / "searx/utils.py")
        with (candidate / "searx/utils.py").open("a") as output:
            output.write("\ndef js_obj_str_to_json_str(text):\n    return text\n")
        rejected(dict(environment, SEARXNG_SOURCE_SHA256=pack()), "converter changed")
        shutil.copyfile(bundled / "searx/utils.py", candidate / "searx/utils.py")
        environment["SEARXNG_SOURCE_SHA256"] = pack()
        (static / "source.tar.gz").rename(static / "saved.tar.gz")
        rejected(environment, "source.tar.gz")
        with tarfile.open(archive, "w") as output:
            member = tarfile.TarInfo("../escaped")
            output.addfile(member, io.BytesIO())
        rejected(dict(environment, SEARXNG_SOURCE_SHA256=hashlib.sha256(archive.read_bytes()).hexdigest()), "outside")
        assert not (root / "escaped").exists()
        with tarfile.open(archive, "w") as output:
            member = tarfile.TarInfo("escape")
            member.type = tarfile.SYMTYPE
            member.linkname = "../outside"
            output.addfile(member)
        rejected(dict(environment, SEARXNG_SOURCE_SHA256=hashlib.sha256(archive.read_bytes()).hexdigest()), "outside")
        assert (candidate / "searx/new_engine.py").read_text() == "# updated engine\n"
    print("source updates: activation, rollback, source publication, checksum, dependency/helper guards and traversal rejection passed")


if __name__ == "__main__":
    main()
