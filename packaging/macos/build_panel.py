"""Seal the standalone arm64 Panel once. Distribution builds only read its locked bytes."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tarfile
import tempfile
import tomllib

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
LOCK = Path("packaging/macos/release/panel-lock.json")
ICON = Path("packaging/macos/native/AppIcon.icns")
NAME = "ZeroSpace Panel.app"
EXE = "Contents/MacOS/zerospace-panel"


def source_hash(repo):
    paths = [ICON]
    for folder in ("ui", "src-tauri/src", "src-tauri/icons"):
        paths.extend(p.relative_to(repo) for p in (repo/"panel"/folder).rglob("*") if p.is_file())
    paths.extend(Path("panel/src-tauri")/n for n in ("Cargo.lock", "Cargo.toml", "build.rs", "tauri.conf.json"))
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(str(path).encode() + b"\0" + hashlib.sha256((repo/path).read_bytes()).digest())
    return digest.hexdigest()


def notices(messages, rust):
    """Use actual Cargo artifacts, including build dependencies, with versioned source URLs."""
    crates = {}
    for line in messages.splitlines():
        row = json.loads(line)
        if row["reason"] != "compiler-artifact":
            continue
        if row["target"]["name"] == "zerospace-panel" and "worktree" in row["features"]:
            raise SystemExit("Cannot distribute a development Panel")
        if row["package_id"].startswith("registry+"):
            manifest = Path(row["manifest_path"])
            package = tomllib.loads(manifest.read_text())["package"]
            crates[package["name"], package["version"]] = (manifest.parent, package)
    sources = {name: folder for (name, _), (folder, _) in crates.items()}
    if not {"tauri", "serde_json"} <= sources.keys():
        raise SystemExit("Panel dependency inventory is incomplete")
    mit = (rust/"licenses/MIT.txt").read_text()
    parts = ["ZeroSpace Panel — Rust dependencies. Unmodified crate sources are available at the URLs below."]
    for (name, version), (folder, package) in sorted(crates.items()):
        texts = [p.read_text() for p in sorted(folder.iterdir()) if p.is_file()
                 and p.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE"))]
        if not texts and package.get("repository") == "https://github.com/madsmtm/objc2":
            texts = [mit.replace("<year> <copyright holders>", "The objc2 contributors, " + ", ".join(package.get("authors", ["Mads Marquart"])))]
        if not texts and name == "alloc-stdlib":
            texts = [(sources["alloc-no-stdlib"]/"LICENSE").read_text()]
        if not texts and name == "selectors":
            texts = [(sources["cssparser"]/"LICENSE").read_text()]
        if name == "dpi" and package["license"] == "Apache-2.0 AND MIT":
            texts.append(mit.replace("<year> <copyright holders>", "The winit contributors"))
        if not texts or not all(t.strip() for t in texts):
            raise SystemExit(f"Missing license for {name} {version}")
        parts.extend([f"== {name} {version} ({package['license']}) ==\n"
                      f"https://crates.io/api/v1/crates/{name}/{version}/download", *texts])
    return "\n\n".join(parts) + "\n"


def build(cache):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        src = work/"panel"
        shutil.copytree(REPO/"panel", src, ignore=shutil.ignore_patterns("target", "gen"))
        target = Path(os.environ["CARGO_TARGET_DIR"])
        messages = subprocess.check_output(["cargo", "build", "--release", "--locked", "--message-format=json",
                                           "--manifest-path", str(src/"src-tauri/Cargo.toml")], text=True)
        rust = Path(subprocess.check_output(["rustc", "--print", "sysroot"], text=True).strip())/"share/doc/rust"
        config = json.loads((src/"src-tauri/tauri.conf.json").read_text())
        app = work/NAME
        resources = app/"Contents/Resources"
        resources.mkdir(parents=True)
        (app/EXE).parent.mkdir()
        shutil.copyfile(target/"release/zerospace-panel", app/EXE)
        (app/EXE).chmod(0o755)
        subprocess.run(["/usr/bin/lipo", "-verify_arch", "arm64", str(app/EXE)], check=True)
        shutil.copyfile(REPO/ICON, resources/"AppIcon.icns")
        (resources/"LICENSES.txt").write_text(notices(messages, rust))
        shutil.copyfile(rust/"COPYRIGHT-library.html", resources/"Rust.html")
        (app/"Contents/Info.plist").write_bytes(plistlib.dumps(dict(
            CFBundleIdentifier=config["identifier"], CFBundleDisplayName=config["productName"],
            CFBundleName=config["productName"], CFBundleExecutable="zerospace-panel",
            CFBundlePackageType="APPL", CFBundleVersion=config["version"],
            CFBundleShortVersionString=config["version"], CFBundleIconFile="AppIcon.icns",
            NSHighResolutionCapable=True, ZeroSpacePanelControl="fifo-v1")))
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--deep", str(app)], check=True)
        archive = work/"panel.tar.gz"
        with archive.open("wb") as stream, gzip.GzipFile(fileobj=stream, mode="wb", filename="", mtime=0) as zipped:
            with tarfile.open(fileobj=zipped, mode="w") as tar:
                for path in sorted(app.rglob("*")):
                    if path.is_file():
                        item = tarfile.TarInfo(path.relative_to(app).as_posix())
                        item.size = path.stat().st_size
                        item.mode = 0o755 if item.name == EXE else 0o644
                        with path.open("rb") as reader:
                            tar.addfile(item, reader)
        sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        name = f"zerospace-panel-arm64-{sha[:16]}.tar.gz"
        cache.mkdir(exist_ok=True, parents=True)
        with (cache/name).open("xb") as out, archive.open("rb") as source:
            shutil.copyfileobj(source, out)
        lock = {"schema_version": 1, "source_sha256": source_hash(REPO),
                "artifact": {"name": name, "size": archive.stat().st_size, "sha256": sha}}
        (REPO/LOCK).write_text(json.dumps(lock, indent=2) + "\n")
        print(json.dumps(lock))


def read_members(repo, cache):
    lock = json.loads((repo/LOCK).read_text())
    artifact = lock["artifact"]
    archive = cache/artifact["name"]
    if (lock["schema_version"] != 1 or source_hash(repo) != lock["source_sha256"]
            or archive.parent != cache or archive.is_symlink() or not archive.is_file()
            or archive.stat().st_size != artifact["size"]
            or hashlib.sha256(archive.read_bytes()).hexdigest() != artifact["sha256"]):
        raise SystemExit("Missing, stale or invalid signed Panel. Check panel-lock.json and the artifact cache.")
    with tarfile.open(archive, "r:gz") as tar:
        return {member.name: tar.extractfile(member).read() for member in tar.getmembers() if member.isfile()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-cache", required=True, type=Path)
    build(parser.parse_args().artifact_cache)
