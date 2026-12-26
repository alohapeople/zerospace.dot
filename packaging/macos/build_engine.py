#!/usr/bin/env python3
"""Build the llama.cpp server that ZeroSpace ships, from pinned source and patch.

Run on an arm64 Mac with the Xcode command line tools and CMake:

    python3 -I -B packaging/macos/build_engine.py --artifact-cache /absolute/cache

The result goes to the artifact cache under the name in the lock file.
build_release.py accepts only the bytes that file records, so a rebuild with
another compiler or SDK needs --update-lock and a reviewed commit.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

HERE = Path(__file__).resolve().parent
LOCK = HERE / "release/llama-engine-lock.json"
BINARY = "llama-server"
LICENSES = "LICENSES.txt"
DESCRIPTOR = "engine.json"
MEMBERS = (DESCRIPTOR, LICENSES, BINARY)
# License texts of the code compiled into the server, relative to the source.
LICENSE_FILES = (
    ("llama.cpp and ggml", "LICENSE"),
    ("cpp-httplib", "vendor/cpp-httplib/LICENSE"),
    ("nlohmann/json", "licenses/LICENSE-jsonhpp"),
    ("Wuffs", "vendor/wuffs/LICENSE"),
    ("xxHash", "vendor/hash/xxhash/LICENSE"),
    ("SHA-256", "vendor/hash/sha256/LICENSE"),
    ("rotate-bits", "vendor/hash/rotate-bits/LICENSE.md"),
)
# These two carry their license inside the source file, after this marker.
LICENSE_TAILS = (
    ("miniaudio", "vendor/miniaudio/miniaudio.h", "This software is available as a choice of the following licenses"),
    ("subprocess.h", "vendor/sheredom/subprocess.h", "This is free and unencumbered software"),
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_lock(path: Path = LOCK) -> dict:
    lock = json.loads(path.read_text())
    if lock.get("schema_version") != 1:
        raise SystemExit("engine lock schema unknown")
    return lock


def read_members(archive: Path, lock: dict) -> dict[str, bytes]:
    """Return the three files of the pinned engine archive, or stop."""
    artifact = lock["artifact"]
    if archive.is_symlink() or not archive.is_file():
        raise SystemExit(f"engine archive missing: {artifact['name']}; build it with packaging/macos/build_engine.py")
    data = archive.read_bytes()
    if len(data) != artifact["size"] or sha256(data) != artifact["sha256"]:
        raise SystemExit(f"artifact invalid: {artifact['name']}")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
        for member in bundle.getmembers():
            if member.name not in MEMBERS or not member.isfile() or member.name in files:
                raise SystemExit("engine archive member invalid")
            files[member.name] = bundle.extractfile(member).read()
    if set(files) != set(MEMBERS):
        raise SystemExit("engine archive incomplete")
    descriptor = json.loads(files[DESCRIPTOR])
    if (descriptor.get("build_number") != lock["build_number"] or descriptor.get("commit") != lock["commit"]
            or descriptor.get("sha256") != sha256(files[BINARY])):
        raise SystemExit("engine descriptor does not match the lock")
    return files


def license_text(source: Path, patch: dict) -> bytes:
    parts = []
    for title, name in LICENSE_FILES:
        parts.append(f"== {title} ==\n\n" + (source / name).read_text(encoding="utf-8").strip() + "\n")
    for title, name, marker in LICENSE_TAILS:
        text = (source / name).read_text(encoding="utf-8")
        start = text.rfind(marker)
        if start < 0:
            raise SystemExit(f"license text not found: {name}")
        parts.append(f"== {title} ==\n\n" + text[start:].replace("*/", "").strip() + "\n")
    parts.append(f"== {patch['title']} ({patch['license']}) ==\n\n"
                 + (HERE / patch["license_file"]).read_text(encoding="utf-8").strip() + "\n")
    return "\n".join(parts).encode()


def source_archive(cache: Path, lock: dict) -> Path:
    source = lock["source"]
    path = cache / source["name"]
    if not path.exists():
        partial = path.with_name(path.name + ".partial")
        with urllib.request.urlopen(source["url"], timeout=60) as response, partial.open("wb") as handle:
            shutil.copyfileobj(response, handle)
        partial.replace(path)
    data = path.read_bytes()
    if len(data) != source["size"] or sha256(data) != source["sha256"]:
        raise SystemExit(f"artifact invalid: {source['name']}")
    return path


def compile_server(work: Path, cache: Path, lock: dict, *, cmake: str, jobs: int) -> tuple[Path, Path]:
    source = work / "source"
    source.mkdir()
    with tarfile.open(source_archive(cache, lock), "r:gz") as archive:
        for member in archive.getmembers():
            # GitHub puts everything under one folder named after the commit.
            member.name = member.name.partition("/")[2]
            if member.name:
                archive.extract(member, source, filter="data")
    env = {"HOME": str(work), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C",
           "TMPDIR": str(work), "ZERO_AR_DATE": "1"}
    for patch in lock["patches"]:
        path = HERE / patch["file"]
        if sha256(path.read_bytes()) != patch["sha256"]:
            raise SystemExit(f"patch invalid: {path.name}")
        # git apply refuses a patch that does not fit; --directory is not needed outside a repository.
        subprocess.run(["/usr/bin/git", "apply", "--whitespace=nowarn", str(path)], cwd=source,
                       env={**env, "GIT_CEILING_DIRECTORIES": str(work)}, check=True)
    build = work / "build"
    prefix = f"-ffile-prefix-map={work}=."
    options = {
        "CMAKE_BUILD_TYPE": "Release", "CMAKE_OSX_ARCHITECTURES": "arm64", "CMAKE_OSX_DEPLOYMENT_TARGET": "14.0",
        "CMAKE_C_FLAGS": prefix, "CMAKE_CXX_FLAGS": prefix, "CMAKE_OBJC_FLAGS": prefix,
        "BUILD_SHARED_LIBS": "OFF",
        # One binary for every Apple Silicon Mac, with the Metal library inside it.
        "GGML_NATIVE": "OFF", "GGML_METAL": "ON", "GGML_METAL_EMBED_LIBRARY": "ON",
        "GGML_OPENMP": "OFF", "GGML_CCACHE": "OFF",
        # Nothing is downloaded during the build and the server only listens on loopback.
        "LLAMA_OPENSSL": "OFF", "LLAMA_BUILD_UI": "OFF", "LLAMA_USE_PREBUILT_UI": "OFF",
        "LLAMA_BUILD_TESTS": "OFF", "LLAMA_BUILD_EXAMPLES": "OFF", "LLAMA_BUILD_APP": "OFF",
        "LLAMA_BUILD_COMMON": "ON", "LLAMA_BUILD_TOOLS": "ON", "LLAMA_BUILD_SERVER": "ON",
        "LLAMA_BUILD_IS_DEV": "OFF", "LLAMA_BUILD_NUMBER": str(lock["build_number"]),
        "LLAMA_BUILD_COMMIT": lock["commit"][:9],
    }
    subprocess.run([cmake, "-S", str(source), "-B", str(build), *[f"-D{k}={v}" for k, v in options.items()]],
                   env=env, check=True)
    subprocess.run([cmake, "--build", str(build), "--target", BINARY, "--parallel", str(jobs)], env=env, check=True)
    binary = build / "bin" / BINARY
    subprocess.run(["/usr/bin/strip", "-S", "-x", str(binary)], env=env, check=True)
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-",
                    "--identifier", "com.alohapeople.zerospace.llama-server", str(binary)], env=env, check=True)
    libraries = subprocess.run(["/usr/bin/otool", "-L", str(binary)], env=env, capture_output=True, text=True,
                               check=True).stdout.splitlines()[1:]
    foreign = [row.strip() for row in libraries if not row.strip().startswith(("/usr/lib/", "/System/Library/"))]
    if foreign:
        raise SystemExit("the server links libraries outside macOS: " + ", ".join(foreign))
    version = subprocess.run([str(binary), "--version"], env=env, capture_output=True, text=True, check=True)
    if f"(build {lock['build_number']}, commit {lock['commit'][:9]})" not in version.stdout + version.stderr:
        raise SystemExit("unexpected server version: " + (version.stdout + version.stderr).strip())
    return source, binary


def pack(files: dict[str, bytes], output: Path) -> None:
    with output.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0, compresslevel=9) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                for name in MEMBERS:
                    info = tarfile.TarInfo(name)
                    info.size, info.mtime = len(files[name]), 0
                    info.mode = 0o755 if name == BINARY else 0o644
                    archive.addfile(info, io.BytesIO(files[name]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--artifact-cache", required=True, type=Path)
    parser.add_argument("--cmake", default=shutil.which("cmake"))
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--update-lock", action="store_true", help="Record the new archive in the lock file")
    args = parser.parse_args(argv)
    if not args.cmake:
        raise SystemExit("CMake is needed to build the engine.")
    cache = args.artifact_cache
    if not cache.is_absolute() or not cache.is_dir():
        raise SystemExit("--artifact-cache must be an existing absolute folder")
    lock = load_lock()
    # The build folder is private and removed with everything in it, also on failure.
    with tempfile.TemporaryDirectory(prefix="zerospace-engine-") as temporary:
        work = Path(temporary).resolve()
        source, binary = compile_server(work, cache, lock, cmake=str(Path(args.cmake).resolve()), jobs=args.jobs)
        files = {BINARY: binary.read_bytes(), LICENSES: license_text(source, lock["patches"][0])}
        files[DESCRIPTOR] = (json.dumps({
            "schema_version": 1, "engine": "llama.cpp", "build_number": lock["build_number"],
            "commit": lock["commit"], "patches": [p["file"].rsplit("/", 1)[-1] for p in lock["patches"]],
            "sha256": sha256(files[BINARY]),
        }, sort_keys=True, separators=(",", ":")) + "\n").encode()
        output = work / lock["artifact"]["name"]
        pack(files, output)
        data = output.read_bytes()
        built = {"name": output.name, "size": len(data), "sha256": sha256(data)}
        shutil.move(output, cache / output.name)
    print(json.dumps(built))
    if args.update_lock:
        lock["artifact"] = built
        LOCK.write_text(json.dumps(lock, indent=2) + "\n")
    elif built != lock["artifact"]:
        raise SystemExit("The archive differs from the lock. Check the compiler and SDK, or run with --update-lock.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
