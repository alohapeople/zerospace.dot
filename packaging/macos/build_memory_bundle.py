"""Build the pinned, offline text-embedding bundle from a prepared arm64 CPython 3.13 wheel installation."""

import argparse
import base64
import gzip
import hashlib
from importlib.metadata import distributions
import json
from pathlib import Path
import tarfile


def build(model, libraries, output):
    lock = json.loads(Path(__file__).with_name("release").joinpath("memory-embedding-lock.json").read_text())
    members = {}
    for name, expected in lock["files"].items():
        path = model / name
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"model file differs from the lock: {name}")
        members["model/" + name] = path
    packages = {d.metadata["Name"]: d for d in distributions(path=[str(libraries)])}
    for name, version in lock["packages"].items():
        dist = packages[name]
        if dist.version != version or not dist.files:
            raise ValueError(f"wheel differs from the lock: {name}")
        for entry in dist.files:
            if entry.is_absolute() or ".." in entry.parts or entry.suffix in {".pyc", ".pth"}:
                continue
            if entry.parts[0].endswith(".dist-info") and entry.name in {
                "RECORD", "INSTALLER", "REQUESTED", "direct_url.json", "uv_cache.json"
            }:
                continue
            path = libraries / entry
            if not path.resolve().is_relative_to(libraries.resolve()) or not entry.hash or entry.hash.mode != "sha256":
                raise ValueError(f"unverified wheel file: {entry}")
            digest = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).decode().rstrip("=")
            if digest != entry.hash.value:
                raise ValueError(f"modified wheel file: {entry}")
            members["lib/" + str(entry)] = path
    with output.open("xb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz:
        with tarfile.open(fileobj=gz, mode="w|") as archive:
            for name, path in sorted(members.items()):
                item = tarfile.TarInfo("embeddinggemma2/" + name)
                item.size = path.stat().st_size
                item.mode = 0o644
                with path.open("rb") as source:
                    archive.addfile(item, source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("libraries", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.model, args.libraries, args.output)
