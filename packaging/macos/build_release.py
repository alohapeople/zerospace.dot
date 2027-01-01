#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import email.parser
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from urllib.parse import urlsplit


PYTHON_NAME = "cpython-3.13.15+20260901-aarch64-apple-darwin-install_only.tar.gz"
PYTHON_SIZE = 25_293_188
PYTHON_SHA = "b9054a9d3d54f4cb5573d44907fddb29874b08909bde73f29f2868cf872223ee"
NODE_NAME = "node-v24.21.0-darwin-arm64.tar.xz"
NODE_SIZE = 27_386_080
NODE_SHA = "6239d4cf92d864487ec8cd3615038f7b67e7f58b77b21cd2f09ea9fbd68065fe"
FFMPEG_NAME = "ffmpeg-osx-arm64"
FFMPEG_SIZE = 34_074_040
FFMPEG_SHA = "e7b9fcd97f95f333512d6e8b8ac24d9dbc08f189f36047695499bd7b57214b22"
MODEL_REVISION = "a4aaeec0636e6fef84abdcbe3544cb2bf7e9f6fb"
MODEL_FILES = {
    "config.json": (268, "b34fc29e4e11e0a25e812775dd67f4dd16fc2c8eb43d28ae25ff7d660ecb6379"),
    "weights.safetensors": (1_613_977_612, "951ed3fc1203e6a62467abb2144a96ce7eafca8fa77e3704fdb8635ff3e7f8a6"),
}


def canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def version_output_path(output: Path, selected: str | None = None) -> Path:
    path = Path(selected) if selected else output.parent / "version.json"
    if (not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents))
            or path.resolve().is_relative_to(output.resolve())):
        raise SystemExit("version output must be outside the release directory")
    return path


def write_version_descriptor(manifest_path: Path, target: Path, *, notes: str = "") -> None:
    # This descriptor is deliberately excluded from assets and SHA256SUMS.
    # The shell builder uses -I -s -E. Resolve only the package next to this
    # trusted script, rather than depending on cwd, PYTHONPATH, or site packages.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from installer.update_check import descriptor
    target = version_output_path(manifest_path.parent, str(target))
    manifest = json.loads(manifest_path.read_bytes())
    value = descriptor({"schema_version": 1, "release_id": manifest["release_id"],
        "version": manifest["zerospace_version"], "source_commit": manifest["source_commit"],
        "manifest_sha256": sha256(manifest_path), "notes": notes})
    from installer.metadata import atomic_write_json
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, value)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify(path: Path, size: int, digest: str) -> None:
    if not path.is_file() or path.is_symlink() or path.stat().st_size != size or sha256(path) != digest:
        raise SystemExit(f"artifact invalid: {path.name}")


def copy_verified(source: Path, destination: Path, size: int, digest: str) -> None:
    verify(source, size, digest)
    shutil.copyfile(source, destination)
    verify(destination, size, digest)


def node_architecture(entry: dict[str, object]) -> str:
    systems = entry.get("os")
    cpus = entry.get("cpu")
    if systems == ["darwin"] and cpus == ["arm64"]:
        return "darwin-arm64"
    if systems or cpus:
        return f"os={','.join(systems or ['any'])};cpu={','.join(cpus or ['any'])}"
    return "any"


def npm_packages(lock: dict) -> list[dict]:
    """Keep distinct lock paths, including nested copies of the same version."""
    rows = []
    for path, entry in sorted(lock["packages"].items()):
        if not path:  # root project
            continue
        if (not all(isinstance(entry.get(k), str) and entry[k].strip()
                    for k in ("resolved", "integrity", "license", "version"))
                or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", entry["integrity"])):
            raise SystemExit(f"LICENSE_INVENTORY_INCOMPLETE: {path}")
        rows.append({
            "lock_path": path, "name": entry.get("name") or path.rsplit("node_modules/", 1)[-1],
            "version": entry["version"], "resolved": entry["resolved"], "integrity": entry["integrity"],
            "license": entry["license"], "filename": Path(urlsplit(entry["resolved"]).path).name,
            "architecture": node_architecture(entry), "optional": bool(entry.get("optional", False)),
        })
    return rows


def whatsapp_packages(lock: dict, cache: Path) -> list[dict]:
    rows = npm_packages(lock)
    for row in rows:
        tarball = cache / row["filename"]
        if not tarball.is_file() or tarball.is_symlink():
            raise SystemExit(f"npm tarball missing: {tarball.name}")
        digest = hashlib.sha512(tarball.read_bytes()).digest()
        if row["integrity"] != "sha512-" + base64.b64encode(digest).decode("ascii"):
            raise SystemExit(f"npm integrity mismatch: {tarball.name}")
        row.update(size=tarball.stat().st_size, sha256=sha256(tarball))
    return rows


def npm_notices(whatsapp: list[dict], gateway_lock: dict, bundled: dict[str, Path]) -> list[str]:
    """Only WhatsApp gets installer download assets. Gateway modules ship in the app."""
    lines = ["", "WhatsApp npm packages:"]
    for row in whatsapp:
        lines.append(f"- {row['name']} {row['version']}: {row['license']} "
                     f"(vendor-direct, app/whatsapp_baileys/{row['lock_path']}, {row['integrity']})")
    root = gateway_lock["packages"][""]
    lines.extend(["", "Model gateway npm packages:",
                  f"- {root['name']} {root['version']}: {root['license']} (app/model-gateway/THIRD_PARTY_NOTICES.md)"])
    # Only module roots count, not e.g. a package's dist/esm/package.json.
    actual = {name.removeprefix("model-gateway/").removesuffix("/package.json"): source
              for name, source in bundled.items()
              if re.fullmatch(r"model-gateway/(?:node_modules/(?:@[^/]+/)?[^/]+/)+package\.json", name)}
    for row in npm_packages(gateway_lock):
        path = row["lock_path"]
        source = actual.pop(path, None)
        if source is None and (row["optional"] or gateway_lock["packages"][path].get("dev")):
            location = f"not bundled, {path}"
        else:
            try:
                meta = json.loads(source.read_bytes()) if source else {}
            except (OSError, ValueError):
                raise SystemExit(f"LICENSE_INVENTORY_INCOMPLETE: model-gateway/{path}") from None
            if not isinstance(meta, dict) or (meta.get("name"), meta.get("version")) != (row["name"], row["version"]):
                raise SystemExit(f"LICENSE_INVENTORY_MISMATCH: model-gateway/{path}")
            location = f"bundled, app/model-gateway/{path}"
        lines.append(f"- {row['name']} {row['version']}: {row['license']} ({location}, {row['integrity']})")
    if actual:
        raise SystemExit(f"LICENSE_INVENTORY_INCOMPLETE: model-gateway/{min(actual)}")
    return lines


def _audit_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # A later zero must never overwrite an earlier advisory or its enclosing object.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate npm audit key")
    return fields


def validate_node_closure(node_archive: Path, plugin_source: Path, rows: list[dict[str, object]], cache: Path, work: Path) -> dict[str, object]:
    unpack = work / "node-unpack"
    unpack.mkdir()
    with tarfile.open(node_archive, "r:xz") as archive:
        members = archive.getmembers()
        roots = set()
        for member in members:
            path = PurePosixPath(member.name)
            if not path.parts or member.name.startswith("/") or "\\" in member.name or any(part in {"", ".", ".."} for part in path.parts):
                raise SystemExit("node archive path invalid")
            if member.isdev() or member.isfifo() or member.islnk():
                raise SystemExit("node archive member invalid")
            roots.add(path.parts[0])
        if len(roots) != 1:
            raise SystemExit("node archive root invalid")
        archive.extractall(unpack, filter="data")
    node_root = unpack / next(iter(roots))
    node = node_root / "bin/node"
    npm = node_root / "bin/npm"
    private_env = {
        "HOME": str(work / "node-home"),
        "PATH": f"{node_root}/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "C", "LC_ALL": "C", "npm_config_fund": "false", "npm_config_update_notifier": "false",
    }
    Path(private_env["HOME"]).mkdir(mode=0o700)
    checks = (([str(node), "--version"], "v24.21.0"), ([str(node), "-p", "process.arch"], "arm64"), ([str(node), "-p", "process.platform"], "darwin"), ([str(npm), "--version"], "11.19.0"))
    for command, expected in checks:
        result = subprocess.run(command, env=private_env, capture_output=True, text=True, timeout=30, check=False)
        if result.returncode != 0 or (result.stdout + result.stderr).strip() != expected:
            raise SystemExit(f"node toolchain validation failed: {expected}")
    npm_cache = work / "npm-cache"
    npm_cache.mkdir(mode=0o700)
    for row in rows:
        subprocess.run([str(npm), "cache", "add", str(cache / "npm" / str(row["filename"])), "--cache", str(npm_cache)], env=private_env, timeout=120, check=True)
    plugin = work / "node-app"
    shutil.copytree(plugin_source, plugin, ignore=shutil.ignore_patterns("node_modules"))
    (plugin / '.npmrc').write_text('allow-scripts=@whiskeysockets/baileys@7.0.0-rc14,protobufjs@7.6.6\n', encoding='utf-8')
    ci_env = {**private_env, "npm_config_offline": "true", "npm_config_cache": str(npm_cache), "npm_config_audit": "false"}
    subprocess.run([str(npm), "ci", "--ignore-scripts=false", "--offline", "--cache", str(npm_cache)], cwd=plugin, env=ci_env, timeout=900, check=True)
    subprocess.run([str(npm), "ls", "--all"], cwd=plugin, env=private_env, timeout=120, check=True, stdout=subprocess.DEVNULL)
    subprocess.run([str(node), "--input-type=module", "-e", "await import('@whiskeysockets/baileys');await import('sharp');await import('ws')"], cwd=plugin, env=private_env, timeout=120, check=True)
    audit = subprocess.run([str(npm), "audit", "--audit-level=low", "--omit=dev", "--json"], cwd=plugin, env=private_env, capture_output=True, text=True, timeout=300, check=False)
    try:
        audit_value = json.loads(audit.stdout, object_pairs_hook=_audit_object)
        counts = audit_value["metadata"]["vulnerabilities"]
        levels = ("info", "low", "moderate", "high", "critical")
        if (not isinstance(counts, dict) or set(counts) != {*levels, "total"}
                or any(type(value) is not int or value < 0 for value in counts.values())
                or counts["total"] != sum(counts[level] for level in levels)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise SystemExit("npm audit output invalid") from None
    if counts["total"] or audit_value.get("vulnerabilities"):
        raise SystemExit("npm audit found vulnerabilities")
    if audit.returncode != 0 or audit_value.get("error"):
        raise SystemExit("npm audit failed")
    return {
        "schema_version": 1,
        "package_lock_sha256": "afe100a99a0ddaba7f40fff63735c5d508f610695f909a4862a7523fa57f1425",
        "npm_version": "11.19.0",
        "audit_level": "low",
        "vulnerabilities": counts,
    }


def canonical_package_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def use_locked_packaging(lock_data: dict, wheels: Path) -> None:
    """Bootstrap the parser from the release wheel, even under isolated Python (-I)."""
    row = next((item for item in lock_data["packages"] if item["name"] == "packaging"), None)
    if not row or row["filename"] != f"packaging-{row['version']}-py3-none-any.whl":
        raise SystemExit("packaging wheel missing from runtime lock")
    wheel = wheels / row["filename"]
    verify(wheel, row["size"], row["sha256"])
    sys.path.insert(0, str(wheel))
    try:
        import packaging
        if (not packaging.__file__ or not Path(packaging.__file__).is_relative_to(wheel)
                or packaging.__version__ != row["version"]):
            raise SystemExit("packaging origin or version does not match the runtime lock")
    finally:
        sys.path.pop(0)


def wheel_metadata(wheel: Path):
    with zipfile.ZipFile(wheel) as archive:
        names = [entry for entry in archive.namelist()
                 if entry.count('/') == 1 and entry.endswith('.dist-info/METADATA')]
        if len(names) != 1:
            raise SystemExit(f"wheel metadata invalid: {wheel.name}")
        return email.parser.BytesParser().parsebytes(archive.read(names[0]))


def validate_python_wheel_closure(lock_data: dict[str, object], wheels: Path) -> None:
    packages = lock_data.get("packages")
    if not isinstance(packages, list) or len(packages) != 35:
        raise SystemExit("python lock package count invalid")
    names = [canonical_package_name(str(row.get("name", ""))) for row in packages]
    if names != sorted(names) or len(names) != len(set(names)):
        raise SystemExit("python lock order or names invalid")
    locked = {canonical_package_name(str(row["name"])): row for row in packages}
    records = {}
    for name, row in locked.items():
        if urlsplit(str(row["url"])).hostname != "files.pythonhosted.org":
            raise SystemExit(f"python wheel URL invalid: {name}")
        wheel = wheels / str(row["filename"])
        verify(wheel, int(row["size"]), str(row["sha256"]))
        metadata = wheel_metadata(wheel)
        if canonical_package_name(str(metadata["Name"])) != name or str(metadata["Version"]) != row["version"]:
            raise SystemExit(f"wheel identity invalid: {wheel.name}")
        records[name] = metadata
    roots = {"mlx", "mlx-whisper", "pyyaml"}
    if not roots <= locked.keys():
        raise SystemExit("python lock missing direct dependency")
    from claude_sdk_release import dependency_parents
    # Check every locked runtime wheel, including optional Whisper components.
    parents = dependency_parents(locked, records, set(locked))
    for name in roots:
        parents[name].add("direct")
    for name, row in locked.items():
        if row.get("parents") != sorted(parents[name]):
            raise SystemExit(f"python dependency parents mismatch: {name}")


def build_project_wheel(repo: Path, python: Path, output: Path, *, source_date_epoch: int = 0) -> Path:
    build_tools = repo / "packaging/macos/build-tools"
    verify(build_tools / "pip-26.2.1-py3-none-any.whl", 1_816_632, "71138adf1f4ca900cdb7d289c21b7494329f2332b6d85f0e1c42108c0384ed3e")
    verify(build_tools / "setuptools-84.0.0-py3-none-any.whl", 818_216, "51a52592b3b99e102b609654876bd65f19f999935166d1352678931132b0c670")
    venv = output.parent / "build-venv"
    subprocess.run([str(python), "-B", "-I", "-s", "-E", "-m", "venv", "--without-pip", str(venv)], check=True)
    launcher = [
        str(venv / "bin/python"), "-B", "-I", "-s", "-E", "-c",
        "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('pip',run_name='__main__')",
        str(build_tools / "pip-26.2.1-py3-none-any.whl"),
    ]
    env = {"HOME": str(output.parent / "empty-home"), "PATH": "/usr/bin:/bin", "PYTHONNOUSERSITE": "1", "PYTHONPATH": "", "PIP_CONFIG_FILE": "/dev/null", "PIP_NO_INDEX": "1", "PIP_NO_CACHE_DIR": "1", "SOURCE_DATE_EPOCH": str(source_date_epoch), "TMPDIR": str(output.parent)}
    Path(env["HOME"]).mkdir(mode=0o700)
    subprocess.run(launcher + ["install", "--no-index", "--no-deps", "--force-reinstall", str(build_tools / "setuptools-84.0.0-py3-none-any.whl")], env=env, check=True)
    repository_build = repo / "build"
    if repository_build.exists():
        raise SystemExit("refusing to overwrite pre-existing repository build directory")
    try:
        subprocess.run(launcher + ["wheel", "--no-deps", "--no-build-isolation", "--no-index", "--no-cache-dir", "--ignore-requires-python", "--wheel-dir", str(output), str(repo)], env=env, check=True)
    finally:
        shutil.rmtree(repository_build, ignore_errors=True)
    wheels = list(output.glob("zerospace_connect-*.whl"))
    if len(wheels) != 1 or wheels[0].name != "zerospace_connect-0.1.0-py3-none-any.whl":
        raise SystemExit("project wheel output invalid")
    with zipfile.ZipFile(wheels[0]) as archive:
        payload = b"".join(archive.read(name) for name in archive.namelist())
    if str(repo).encode() in payload or str(output.parent).encode() in payload:
        raise SystemExit("project wheel contains transient paths")
    return wheels[0]


def make_zipapp(repo: Path, output: Path) -> None:
    sources = repo / "packaging/macos/installer"
    resources = {
        "manifest.schema.json": repo / "packaging/macos/release/manifest.schema.json",
        "installed-release.schema.json": repo / "packaging/macos/release/installed-release.schema.json",
        "baseline-adoption-b5946bd71236.json": repo / "packaging/macos/release/baseline-adoption-b5946bd71236.json",
        "zerospace-messaging.toml": repo / "packaging/macos/release/zerospace-messaging.toml",
        "zerospace-task-v1.example.toml": repo / "config/zerospace-task-v1.example.toml",
        "zerospace.in": repo / "packaging/macos/bin/zerospace.in",
    }
    entries: dict[str, bytes] = {"__main__.py": b"from zerospace_installer.app_host import run_entry\nraise SystemExit(run_entry())\n"}
    for path in sorted(sources.glob("*.py")):
        entries[f"zerospace_installer/{path.name}"] = path.read_bytes()
    for name in ("__init__.py", "registration.py"):
        entries[f"zerospace_models/{name}"] = (repo / "src/zerospace_models" / name).read_bytes()
    entries["zerospace_installer/dock-icon.png"] = (sources / "dock-icon.png").read_bytes()
    # One protocol implementation, copied verbatim into the standalone installer.
    entries["zerospace_installer/active_app.py"] = (repo / "src/zerospace_codex/active_app.py").read_bytes()
    entries["zerospace_installer/zero_access.py"] = (repo / "src/zerospace_codex/zero_access.py").read_bytes()
    for name in ("native_lifetime.py", "native_subprocess.py", "pending.py", "channel_admission.py"):
        key = f"zerospace_installer/{name}"
        if key in entries:
            raise SystemExit("duplicate native protocol source")
        entries[key] = (repo / "src/zerospace_messaging" / name).read_bytes()
    for name in ("apple_audio.py", "pcm.py", "installed_audio.py", "audio_plan.py"):
        entries[f"zerospace_installer/{name}"] = (repo / "src/zerospace_asr" / name).read_bytes()
    for name, path in resources.items():
        entries[f"resources/{name}"] = path.read_bytes()
    for path in sorted((repo / "packaging/macos/launchagents").glob("*.plist.in")):
        entries[f"resources/launchagents/{path.name}"] = path.read_bytes()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o644 & 0xFFFF) << 16
            archive.writestr(info, entries[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


HOST_RELEASE_COMMIT = "ff5b6470c62c3af985bc516994f8b98f5371d40d"
PROTECTED_HOST_PATHS = ["packaging/macos/native", "packaging/macos/build_native.sh"]


def changed_host_inputs(repo, release=None):
    def git(*arguments):
        data = subprocess.check_output(["git", "-C", repo, *arguments])
        return data.decode().splitlines()

    # Read the exception from the independently accepted revision. The build
    # candidate cannot grant itself an exception by editing its versions.env.
    release = release or HOST_RELEASE_COMMIT
    if not git("rev-parse", "--verify", f"{release}^{{commit}}"):
        raise SystemExit("Published host commit unavailable")
    approved = subprocess.run(["git", "-C", repo, "show", f"{release}:packaging/macos/versions.env"],
                              capture_output=True, text=True)
    pins = [line.removeprefix("HOST_MIGRATION_COMMIT=") for line in approved.stdout.splitlines()
            if line.startswith("HOST_MIGRATION_COMMIT=")]
    if pins and pins != [""]:
        if len(pins) != 1 or not re.fullmatch(r"[0-9a-f]{40}", pins[0]):
            raise SystemExit("Invalid authorized host migration commit")
        release = pins[0]
        ancestry = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", release, "HEAD"],
                                  capture_output=True)
        if ancestry.returncode:
            raise SystemExit("Authorized host migration commit is not part of this revision")
        # A checkout must actually contain the approved commit and cannot
        # reconstruct its protected contents only in the staging area or worktree.
        if git("diff", "--name-only", "HEAD", "--", *PROTECTED_HOST_PATHS):
            raise SystemExit("Uncommitted changes to the authorized permission host")
    tracked = git("diff", "--name-only", release, "--", *PROTECTED_HOST_PATHS)
    added = git("ls-files", "--others", "--exclude-standard", "--", *PROTECTED_HOST_PATHS)
    return sorted(set(tracked + added))


NATIVE_SOURCE_FILES = frozenset({
    "build_native.sh", "native/Info.plist.in", "native/main.m", "native/ZSRuntime.h", "native/ZSRuntime.m",
    "native/ZSPermission.h", "native/ZSPermission.m", "native/ZSServiceLaunch.h", "native/ZSServiceLaunch.m",
    "native/AppIcon.icns",
})


def write_native_source_archive(repo: Path, output: Path, *, license_trial: bool = False) -> str:
    """Write the fixed source inventory for either a local fixture or release validation."""
    inventory = NATIVE_SOURCE_FILES
    if sum((repo / "packaging/macos" / name).stat().st_size for name in inventory) > 8 * 1024 * 1024:
        raise SystemExit("native source expanded size exceeds limit")
    with output.open("xb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name in sorted(inventory):
                source = repo / "packaging/macos" / name
                if not source.is_file() or source.is_symlink():
                    raise SystemExit("native source inventory invalid")
                data = source.read_bytes()
                info = tarfile.TarInfo("native-host-source/" + name)
                info.size = len(data); info.mode = 0o755 if name.endswith(".sh") else 0o644
                info.uid = info.gid = info.mtime = 0; info.uname = info.gname = ""
                archive.addfile(info, io.BytesIO(data))
    if output.stat().st_size > 1024 * 1024:
        raise SystemExit("native source archive exceeds limit")
    version = plistlib.loads((repo / "packaging/macos/native/Info.plist.in").read_bytes()).get("CFBundleVersion")
    if version != "1.0.3":
        raise SystemExit("native host version invalid")
    return version


def build_native_source_archive(repo: Path, output: Path, *, license_trial: bool = False) -> str:
    """Require the independently reviewed host source before release packaging."""
    if changed_host_inputs(repo):
        raise SystemExit("Release would replace the stable macOS permission host")
    from installer.app_host import MINIMAL_HOST_SOURCE
    version = write_native_source_archive(repo, output, license_trial=license_trial)
    if sha256(output) != MINIMAL_HOST_SOURCE:
        raise SystemExit("Release would replace the stable macOS permission host source archive")
    return version



def pack_permission_host(bundle: Path, output: Path) -> None:
    """Archive the pre-signed host with a fixed, portable inventory and times."""
    if bundle.name != "ZeroSpace.app":
        raise SystemExit("Incorrect permissions host")
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(bundle)], check=True)
    with output.open("xb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for path in sorted(bundle.rglob("*")):
                if path.is_symlink() or not (path.is_dir() or path.is_file()):
                    raise SystemExit("Invalid permissions host entry")
                info = tarfile.TarInfo(f"ZeroSpace.app/{path.relative_to(bundle).as_posix()}")
                if path.is_dir():
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o700
                    archive.addfile(info)
                else:
                    info.mode = 0o700 if path.relative_to(bundle).as_posix() == "Contents/MacOS/ZeroSpace" else 0o600
                    info.size = path.stat().st_size
                    with path.open("rb") as stream:
                        archive.addfile(info, stream)


def verify_permission_host(archive: Path, destination: Path) -> None:
    """Verify the exact pre-signed permission host shipped to every installation."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from installer.app_host import unpack_signed_host
    unpack_signed_host(archive, destination)


def task_development_assets(repo: Path, cache: Path) -> list[Path]:
    files = []
    for item in json.loads((repo / "packaging/macos/release/task-development-lock.json").read_text()):
        source = cache / item["filename"]
        verify(source, item["size"], item["sha256"])
        files.append(source)
    return files


def prepare_model_gateway(repo: Path, work: Path, *, node: Path | None = None, npm_cache: Path | None = None) -> Path:
    """Resolve the pinned production dependency closure outside the checkout."""
    target = work / "model-gateway"
    target.mkdir(parents=True, exist_ok=True)
    source = repo / "packaging/model-gateway"
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(source / name, target / name)
    node = node or repo / ".zerospace-dev/node/bin/node"
    if not node.is_file():
        raise SystemExit("Prepare the worktree Node 24.21.0 toolchain or pass the pinned release Node.")
    npm = node.parent / "npm"
    home = work / "model-gateway-home"
    home.mkdir(exist_ok=True, mode=0o700)
    if npm_cache is None:
        # Standalone inventory checks use the prepared Task cache, never the user's
        # npm state. Release builds always pass their own cache explicitly.
        npm_cache = work / "model-gateway-npm-cache"
        devkit = node.parent.parent.parent
        prepared = devkit / "cache/npm/_cacache"
        if devkit.name == ".zerospace-dev" and prepared.is_dir() and not npm_cache.exists():
            shutil.copytree(prepared, npm_cache / "_cacache")
    env = {"HOME": str(home), "PATH": f"{node.parent}:/usr/bin:/bin", "npm_config_cache": str(npm_cache),
           "npm_config_offline": "true", "npm_config_update_notifier": "false"}
    version = subprocess.run([str(node), "--version"], capture_output=True, text=True, check=True)
    if version.stdout.strip() != "v24.21.0":
        raise SystemExit("The model gateway requires the pinned Node toolchain.")
    subprocess.run([str(npm), "ci", "--offline", "--omit=dev", "--omit=optional", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=target, env=env, check=True, timeout=300,
                   stdout=subprocess.DEVNULL)
    subprocess.run([str(node), "--input-type=module", "-e", "await import('ws');await import('@modelcontextprotocol/sdk/client/index.js');await import('@microsoft/copilot-sdk')"],
                   cwd=target, env=env, check=True, timeout=30)
    return target / "node_modules"


# Every gateway source ships. A test compares this list with the source folder.
GATEWAY_SOURCES = ("copilot-cli.mjs", "copilot-observations.mjs", "quota-writer.mjs", "copilot-quota.mjs", "copilot.mjs", "desktop-session.mjs", "antigravity.mjs", "atomic.mjs", "omlx.mjs", "catalog-cache.mjs", "catalog-observation.mjs", "catalog.mjs", "claude-quota.mjs", "claude-intelligence.mjs",
                   "gateway.mjs", "image-history.mjs", "intelligence.mjs", "local-engine.mjs", "models.mjs",
                   "ollama-catalog.mjs", "ollama.mjs", "protocol.mjs", "quota-coordinator.mjs", "search.mjs", "server.mjs", "session.mjs",
                   "native-notes.mjs", "shared-quotas.mjs", "workspace-harness.mjs")
ENGINE_PAYLOAD = (("llama-server", "payload/libexec/zerospace-llama-server", 0o755),
                  ("engine.json", "payload/libexec/llama-engine.json", 0o644),
                  ("LICENSES.txt", "payload/libexec/llama-server-LICENSES.txt", 0o644))


def _engine_module(repo: Path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("zerospace_engine_build", repo / "packaging/macos/build_engine.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def engine_files(repo: Path, archive: Path) -> dict[str, bytes]:
    """The local model server, only if it is the exact archive the lock records."""
    engine = _engine_module(repo)
    return engine.read_members(archive, engine.load_lock(repo / "packaging/macos/release/llama-engine-lock.json"))


def engine_archive(repo: Path, cache: Path) -> Path:
    lock = _engine_module(repo).load_lock(repo / "packaging/macos/release/llama-engine-lock.json")
    archive = cache / lock["artifact"]["name"]
    engine_files(repo, archive)  # fail before the slow steps
    return archive


def make_app_tar(repo: Path, wheel: Path, output: Path, epoch: int, *, audio_adapter: Path | None = None,
                 native_service: Path | None = None, lifecycle_service: Path | None = None,
                 development_assets=(), model_gateway_dependencies: Path | None = None,
                 gateway_bundle: Path | None = None, engine: Path | None = None,
                 panel_files: dict[str, bytes] | None = None) -> dict[str, Path]:
    members: list[tuple[str, Path]] = [(f"payload/{wheel.name}", wheel)]
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from installer.skills import BROWSER, SPECS, WORKSPACE_LAUNCHERS, WORKSPACE_SKILLS, inventory
    from installer.workspace_project import TEMPLATES
    executable_members: set[str] = set()
    members.append(("payload/libexec/credential-form.js", repo / "packaging/macos/installer/credential-form.js"))
    for name, executable in (("zerospace-native-service", native_service), ("zerospace-service", lifecycle_service)):
        if executable is not None:
            member = "payload/libexec/" + name
            members.append((member, executable))
            executable_members.add(member)
    if gateway_bundle is not None:
        sys.path.insert(0, str(repo / 'src'))
        from zerospace_models.registration import BUNDLE, BUNDLE_FILES, EXECUTABLE, check_bundle
        if gateway_bundle.name != BUNDLE.name or not check_bundle(gateway_bundle.parent.parent):
            raise SystemExit('Invalid signed gateway bundle')
        subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(gateway_bundle)], check=True)
        for name in BUNDLE_FILES:
            relative = BUNDLE / name
            member = 'payload/' + relative.as_posix()
            members.append((member, gateway_bundle / name))
            if relative == EXECUTABLE:
                executable_members.add(member)
    for recipe in ("local-notes.js", "mail.js", "mail-compose.applescript"):
        members.append(("payload/libexec/" + recipe, repo / "packaging/macos/services" / recipe))
    for source in development_assets:
        name = "git.tar.gz" if source.name.endswith(".tar.gz") else "wheels/" + source.name
        members.append(("payload/task-devkit/" + name, source))
    if audio_adapter is not None:
        members.append(("payload/libexec/zerospace-audio", audio_adapter))
        executable_members.add("payload/libexec/zerospace-audio")
    for spec in SPECS:
        skill = repo / ".agents/skills" / spec.name
        inventory(skill, spec)
        if spec == BROWSER:
            verify(skill / "bin/agent-browser", 20087232, "bdd665cddefcc61488e0ffe383d7aee33d47b7a6b5b36dc75ae10d1e827826f7")
        for name in spec.files:
            archive_name = f"payload/skills/{spec.name}/{name}"
            members.append((archive_name, skill / name))
            if name in spec.executable_files:
                executable_members.add(archive_name)
    members.append(("payload/codex-relay/zerospace-codex-relay.mjs",
                    repo / "packaging/codex-relay/zerospace-codex-relay.mjs"))
    for name in WORKSPACE_SKILLS:
        members.append((f"payload/workspace/skills/{name}/SKILL.md",
                        repo / ".agents/skills" / name / "SKILL.md"))
        interface = repo / ".agents/skills" / name / "agents/openai.yaml"
        if interface.is_file():  # the name the skill list shows
            members.append((f"payload/workspace/skills/{name}/agents/openai.yaml", interface))
    for name in WORKSPACE_LAUNCHERS:
        launcher = f"payload/workspace/skills/{name}/scripts/{name}"
        members.append((launcher, repo / ".agents/skills" / name / "scripts" / name))
        executable_members.add(launcher)
    for name in (*TEMPLATES, "zero.toml"):
        members.append((f"payload/workspace/{name}", repo / "packaging/macos/workspace" / name))
    for name in ("auth-state.js", "index.js", "lock-helper.js", "package.json", "package-lock.json", "plugin.js", "runtime.js", "wa-web-version.js", "service-lifetime.js", "history-store.js"):
        members.append((f"payload/whatsapp_baileys/{name}", repo / "plugins/whatsapp_baileys" / name))
    gateway = repo / "packaging/model-gateway"
    if not gateway.is_dir():
        raise SystemExit("The model gateway source inventory is missing.")
    dependencies = model_gateway_dependencies or prepare_model_gateway(repo, output.parent)
    product_files = ["package.json", "package-lock.json", "THIRD_PARTY_NOTICES.md",
                     *["src/" + name for name in GATEWAY_SOURCES],
                     *["scripts/" + name for name in ("bridge_config.py", "runtime_paths.py", "picker.py")]]
    for name in product_files:
        members.append(("payload/model-gateway/" + name, gateway / name))
    excluded = {"test", "tests", "fixture", "fixtures", "__pycache__", ".cache", ".bin", ".package-lock.json"}
    for source in sorted(dependencies.rglob("*")):
        relative = source.relative_to(dependencies)
        if source.is_file() and not source.is_symlink() and not excluded.intersection(relative.parts):
            members.append(("payload/model-gateway/node_modules/" + relative.as_posix(), source))
    with output.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0, compresslevel=9) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                if audio_adapter is not None:
                    descriptor = canonical({"schema_version": 1, "sha256": sha256(audio_adapter)})
                    info = tarfile.TarInfo("payload/audio-adapter.json")
                    info.size, info.mode, info.mtime = len(descriptor), 0o644, epoch
                    archive.addfile(info, io.BytesIO(descriptor))
                if panel_files is not None:
                    from installer import panel
                    if set(panel_files) != panel.FILES:
                        raise SystemExit("Panel archive inventory invalid")
                    for name, data in sorted(panel_files.items()):
                        info = tarfile.TarInfo(f"payload/{panel.NAME}/{name}")
                        info.size, info.mode, info.mtime = len(data), 0o755 if name == panel.EXE else 0o644, epoch
                        archive.addfile(info, io.BytesIO(data))
                if engine is not None:
                    files = engine_files(repo, engine)
                    for source_name, member_name, mode in ENGINE_PAYLOAD:
                        info = tarfile.TarInfo(member_name)
                        info.size, info.mode, info.mtime = len(files[source_name]), mode, epoch
                        archive.addfile(info, io.BytesIO(files[source_name]))
                memory_wheel = repo / "packaging/macos/build-tools/sqlite_vec-0.1.9-py3-none-macosx_11_0_arm64.whl"
                verify(memory_wheel, 165434, "1d52e30513bae4cc9778ddbf6145610434081be4c3afe57cd877893bad9f6b6c")
                with zipfile.ZipFile(memory_wheel) as whl:
                    extension = whl.read("sqlite_vec/vec0.dylib")
                info = tarfile.TarInfo("payload/libexec/vec0.dylib")
                info.size, info.mode, info.mtime = len(extension), 0o755, epoch
                archive.addfile(info, io.BytesIO(extension))
                members.append(("payload/libexec/sqlite-vec-LICENSE.txt", repo / "packaging/macos/build-tools/sqlite-vec-LICENSE.txt"))
                for name, source in sorted(members):
                    info = tarfile.TarInfo(name)
                    info.size = source.stat().st_size
                    info.mode = 0o755 if name in executable_members else 0o644
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    info.mtime = epoch
                    with source.open("rb") as handle:
                        archive.addfile(info, handle)
    # Derive notices from the same member selection and exclusions as the payload.
    return {name.removeprefix("payload/"): source for name, source in members
            if name.startswith("payload/task-devkit/") or name.endswith("/package.json")}


def asset(asset_id: str, path: Path, version: str, destination: str, compression: str, architecture: str, spdx: str, *, source_kind: str = "release-relative", url: str | None = None, redistribution: str = "allowed", executable: bool = False, allowed_hosts: list[str] | None = None, required: bool = True) -> dict[str, object]:
    if compression == "wheel" or destination == "staging/npm/":
        from packaging.licenses import InvalidLicenseExpression, canonicalize_license_expression
        # The runtime lock also carries prose for NumPy and SciPy. Keep it in notices only.
        try:
            spdx = canonicalize_license_expression(spdx.removesuffix(" AND bundled licenses"))
        except InvalidLicenseExpression:
            raise SystemExit(f"LICENSE_INVENTORY_INCOMPLETE: {path.name}") from None
    source = {"kind": "release-relative", "path": path.name} if source_kind == "release-relative" else {"kind": "vendor-https", "url": url, "allowed_redirect_hosts": allowed_hosts or []}
    return {
        "id": asset_id, "name": path.name, "version": version, "source": source,
        "size": path.stat().st_size, "sha256": sha256(path), "compression": compression,
        "destination": destination, "architecture": architecture,
        "license": {"spdx": spdx, "redistribution": redistribution, "notice": True, "source_offer": False},
        "executable": executable, "required": required,
    }


def python_notices(assets: list[dict], runtime: dict, sdk: dict, devkit: list[dict], bundled: dict[str, Path]) -> list[str]:
    """Consolidate identical wheels without merging different builds or losing a destination."""
    from packaging.utils import parse_wheel_filename
    import claude_sdk_release

    shipped: dict[tuple[str, str, str], set[str]] = {}
    licenses = {}

    def record(filename, digest, license_text, destination):
        name, version, _, _ = parse_wheel_filename(filename)
        key = (name, str(version), digest)
        shipped.setdefault(key, set()).add(destination)
        licenses.setdefault(key, license_text)

    labels = {row["filename"]: row["license"] for row in runtime["packages"]}
    for item in assets:
        if item["compression"] == "wheel":
            record(item["name"], item["sha256"], labels.get(item["name"], item["license"]["spdx"]),
                   item["source"]["path"])

    sources = ["", "Task development tools (upstream notices included in each distribution):"]
    locked = {row["filename"]: row for row in devkit}
    for name, source in sorted(bundled.items()):
        if not name.startswith("task-devkit/"):
            continue
        row = locked.pop(source.name, None)
        if not row:
            raise SystemExit(f"LICENSE_INVENTORY_INCOMPLETE: {name}")
        if source.suffix == ".whl":
            meta = wheel_metadata(source)
            license_text = meta.get("License-Expression") or meta.get("License")
            if not license_text:
                raise SystemExit(f"LICENSE_INVENTORY_INCOMPLETE: {name}")
            record(source.name, row["sha256"], license_text, f"app/{name}")
        sources.append(f"- {source.name}: {row['url']} (app/{name}, sha256 {row['sha256']})")
    if locked:
        raise SystemExit(f"LICENSE_INVENTORY_MISMATCH: {min(locked)}")

    lines = ["", "Python wheels (release files and application payload):"]
    for key, destinations in sorted(shipped.items()):
        name, version, digest = key
        lines.append(f"- {name} {version}: {licenses[key]} ({', '.join(sorted(destinations))}, sha256 {digest})")
    lines.extend(claude_sdk_release.notices(sdk, shipped))
    lines.extend(sources)
    return lines


def reuse_audio_adapter(repo: Path, source: Path, pin: str, output: Path) -> None:
    """Reuse the signed bytes from a pinned release only for unchanged audio source."""
    if (not source.is_absolute() or any(p.is_symlink() for p in (source, *source.parents))
            or not re.fullmatch(r'[0-9a-f]{64}', pin)):
        raise SystemExit('audio release trust required')
    manifest_bytes = (source / 'manifest.json').read_bytes()
    if hashlib.sha256(manifest_bytes).hexdigest() != pin:
        raise SystemExit('audio manifest hash mismatch')
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from installer.manifest import load_and_validate_manifest
    manifest = load_and_validate_manifest(manifest_bytes).raw
    for name in ('ZeroSpaceAudio.swift', 'build.sh'):
        relative = 'packaging/macos/native/audio/' + name
        original = subprocess.check_output(['git', 'show', manifest['source_commit'] + ':' + relative], cwd=repo)
        if original != (repo / relative).read_bytes():
            raise SystemExit('audio source differs from pinned release')
    asset = next(a for a in manifest['assets'] if a['id'] == manifest['application']['asset'])
    if asset['source']['kind'] != 'release-relative':
        raise SystemExit('audio application must be local')
    path = source / asset['source']['path']
    if any(p.is_symlink() for p in (path, *path.parents)) or not path.resolve().is_relative_to(source.resolve()):
        raise SystemExit('audio application path unsafe')
    verify(path, asset['size'], asset['sha256'])
    with tarfile.open(path) as archive:
        targets = ['payload/libexec/zerospace-audio', 'payload/audio-adapter.json']
        entries = [[m for m in archive.getmembers() if m.name == target] for target in targets]
        if any(len(items) != 1 or not items[0].isfile() or items[0].size > 16 * 1024 * 1024 for items in entries):
            raise SystemExit('audio payload invalid')
        payload, descriptor = [archive.extractfile(items[0]).read() for items in entries]
    metadata = json.loads(descriptor)
    if metadata != {'schema_version': 1, 'sha256': hashlib.sha256(payload).hexdigest()}:
        raise SystemExit('audio descriptor mismatch')
    output.write_bytes(payload)
    output.chmod(0o755)
    subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(output)], check=True)


RELEASE_HEADERS = {
    "README.md": None,
    "packaging/macos/README.md": None,
    "packaging/macos/workspace/.zero.md": "Zero",
    "packaging/macos/workspace/.zero-workers.md": "Codex Worker",
    "packaging/macos/workspace/.zero-routine.md": "Routine Executor",
    "packaging/macos/workspace/.dot": "Dot",
    "packaging/macos/workspace/.dot-workers.md": "Dot Worker",
}


def release_markers(repo: Path, iteration: int, *, prepare=False, revision=None) -> None:
    """Validate all release headers before preparing a distribution commit or admitting a build."""
    if iteration < 0:
        raise SystemExit("release iteration invalid")
    target = f"Release: R{iteration}".encode()
    changes = []
    for name, role in RELEASE_HEADERS.items():
        path = repo / name
        if not path.is_file() or path.resolve() != path:
            raise SystemExit(f"{name}: missing or unsafe release file")
        data = path.read_bytes()
        markers = list(re.finditer(rb"(?m)^Release:[^\r\n]*", data))
        if len(markers) != 1:
            raise SystemExit(f"{name}: {'duplicate' if markers else 'missing'} release marker")
        marker = markers[0]
        current = marker.group()
        if not re.fullmatch(rb"Release: R[0-9]+", current):
            raise SystemExit(f"{name}: invalid release marker")
        if not re.match(rb"(?:# [^\r\n]*\r?\n)?(?:\r?\n)*Release: ", data):
            raise SystemExit(f"{name}: release marker outside the header")
        if role:
            expected = f"Role: {role}".encode()
            if (re.findall(rb"(?m)^Role:[^\r\n]*", data) != [expected]
                    or data[marker.end():].splitlines()[1:2] != [expected]):
                raise SystemExit(f"{name}: expected one header role '{role}'")
        stamped = data[:marker.start()] + target + data[marker.end():]
        if role:
            # Keep Release and Role contiguous and stamp the instruction revision
            # in the same header operation for all five release guides.
            role_end = marker.start() + len(target)
            newline = b"\r\n" if stamped[role_end:].startswith(b"\r\n") else b"\n"
            role_end += len(newline) + len(expected)
            remainder = stamped[role_end:]
            old_revision = re.match(rb"\r?\nInstructions:[^\r\n]*", remainder)
            revisions = re.findall(rb"(?m)^Instructions:[^\r\n]*", stamped)
            if len(revisions) != int(old_revision is not None):
                raise SystemExit(f"{name}: misplaced or duplicate instruction revision")
            if old_revision:
                remainder = remainder[old_revision.end():]
            instructions = f"R{iteration}.00".encode()
            if role == "Routine Executor":
                remainder = re.sub(
                    rb'(?m)^("[^"\r\n]*/zerospace-task" routine (?:start|finish) [^\r\n]*?--instructions )R[0-9]+\.[0-9]+(?=\s|$)',
                    rb"\g<1>" + instructions, remainder,
                )
            stamped = stamped[:role_end] + newline + b"Instructions: " + instructions + remainder
        if data != stamped:
            if current != target:
                detail = f"{name}: {current.decode()} -> {target.decode()}"
            else:
                detail = f"{name}: expected instruction revision R{iteration}.00"
            if not prepare:
                raise SystemExit(detail)
            changes.append((path, stamped, detail))
        if revision is not None:
            committed = subprocess.run(["git", "-C", str(repo), "show", f"{revision}:{name}"], capture_output=True)
            if committed.returncode or committed.stdout != data:
                raise SystemExit(f"{name}: release file differs from the source revision")
    for path, data, detail in changes:
        temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        try:
            with temp:
                temp.write(data)
                os.fchmod(temp.fileno(), path.stat().st_mode & 0o777)
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        print(detail)


def build(args: argparse.Namespace) -> None:
    os.umask(0o077)
    repo = Path(args.repo).resolve()
    output = Path(args.output).resolve()
    version_output = version_output_path(output, getattr(args, "version_output", None))
    changed = changed_host_inputs(repo)
    if changed:
        raise SystemExit("Protected macOS host inputs changed:\n" + "\n".join(changed))
    cache = Path(args.artifact_cache).resolve()
    if output.exists():
        raise SystemExit("output already exists")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    epoch = int(subprocess.run(["git", "-C", str(repo), "show", "-s", "--format=%ct", "HEAD"], capture_output=True, text=True, check=True).stdout.strip())
    if args.source_commit != head or args.source_date_epoch != epoch:
        raise SystemExit("source identity does not match repository HEAD")
    release_markers(repo, args.release_iteration, revision=head)
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?", args.zerospace_version):
        raise SystemExit("zerospace version invalid")
    verify(repo / "plugins/whatsapp_baileys/package-lock.json", 58_266, "afe100a99a0ddaba7f40fff63735c5d508f610695f909a4862a7523fa57f1425")
    verify(repo / "plugins/whatsapp_baileys/package.json", 384, "81809b292c312f1e68e0ac1e36a50207f3e5dbb1b04686454c458d8f62e0c75e")
    local_engine = engine_archive(repo, cache)
    sys.path.insert(0, str(repo / "packaging/macos"))
    import build_panel
    panel_files = build_panel.read_members(repo, cache)
    output.mkdir(parents=True, mode=0o700)
    python = Path(os.environ.get("ZEROSPACE_RELEASE_PYTHON", os.sys.executable)).resolve()
    work = Path(tempfile.mkdtemp(prefix="zerospace-release-build-", dir=output.parent))
    try:
        wheel_dir = work / "wheel"
        wheel_dir.mkdir()
        project_wheel = build_project_wheel(repo, python, wheel_dir, source_date_epoch=args.source_date_epoch)
        app_tar = output / f"zerospace-app-{args.zerospace_version}-darwin-arm64.tar.gz"
        audio_adapter = work / "zerospace-audio"
        audio_source = getattr(args, 'audio_from_release', None)
        audio_pin = getattr(args, 'audio_manifest_sha256', None)
        if bool(audio_source) != bool(audio_pin):
            raise SystemExit('audio release and manifest pin must be supplied together')
        if audio_source:
            reuse_audio_adapter(repo, Path(audio_source), audio_pin, audio_adapter)
        else:
            subprocess.run(["/bin/sh", str(repo / "packaging/macos/native/audio/build.sh"), str(audio_adapter)], check=True)
        gateway_node_dir = work / "gateway-node"
        gateway_node_dir.mkdir()
        verify(cache / NODE_NAME, NODE_SIZE, NODE_SHA)
        with tarfile.open(cache / NODE_NAME, "r:xz") as archive:
            archive.extractall(gateway_node_dir, filter="data")
        gateway_node = next(gateway_node_dir.glob("*/bin/node"))
        gateway_dependencies = prepare_model_gateway(repo, work, node=gateway_node, npm_cache=cache / "model-gateway-npm")
        native_service = work / "zerospace-native-service"
        lifecycle_service = work / "zerospace-service"
        gateway_bundle = work / 'libexec/ModelGateway.app'
        subprocess.run(["/bin/sh", str(repo / "packaging/macos/services/build.sh"), str(native_service)], check=True)
        subprocess.run(["/bin/sh", str(repo / "packaging/macos/services/lifecycle/build.sh"), str(lifecycle_service)], check=True)
        subprocess.run(['/bin/sh', str(repo / 'packaging/macos/services/gateway/build.sh'), str(gateway_bundle)], check=True)
        bundled = make_app_tar(repo, project_wheel, app_tar, args.source_date_epoch,
                               audio_adapter=audio_adapter, native_service=native_service, lifecycle_service=lifecycle_service,
                               development_assets=task_development_assets(repo, cache), model_gateway_dependencies=gateway_dependencies,
                               gateway_bundle=gateway_bundle, engine=local_engine, panel_files=panel_files)
        installer = output / "zerospace-installer-1.1.0.pyz"
        make_zipapp(repo, installer)
        bootstrap = output / "zerospace-bootstrap-1.1.0.sh"
        shutil.copyfile(repo / "packaging/macos/bootstrap.sh", bootstrap)
        os.chmod(bootstrap, 0o755)
        native_source = output / "zerospace-native-host-source.tar.gz"
        license_trial = getattr(args, "license_trial", False)
        host_version = build_native_source_archive(repo, native_source, license_trial=license_trial)
        signed_host = output / "zerospace-native-host-bundle.tar.gz"
        shutil.copyfile(repo / "packaging/macos/release" / signed_host.name, signed_host)
        verify_permission_host(signed_host, work / "permission-host")
        from installer import license_runtime
        verifier = output / license_runtime.NAME
        mode = "--trial" if license_trial else "--production"
        subprocess.run(["/bin/sh", str(repo / "packaging/macos/license/build.sh"), mode, str(verifier)], check=True)
        if (sha256(verifier), verifier.stat().st_size) != (license_runtime.TRIAL if license_trial else license_runtime.PRODUCTION):
            raise SystemExit("Signed license tool differs from the reviewed build")
        lock = output / "python-runtime-lock-v1.json"
        shutil.copyfile(repo / "packaging/macos/release/python-runtime-lock.json", lock)
        package_lock = output / "whatsapp-baileys-package-lock-afe100a99a0d.json"
        shutil.copyfile(repo / "plugins/whatsapp_baileys/package-lock.json", package_lock)
        audit = output / "node-audit-afe100a99a0d.json"
        copy_verified(cache / PYTHON_NAME, output / PYTHON_NAME, PYTHON_SIZE, PYTHON_SHA)
        copy_verified(cache / NODE_NAME, output / NODE_NAME, NODE_SIZE, NODE_SHA)
        inventory = output / "node-package-assets-v1.json"
        npm_rows = whatsapp_packages(json.loads(package_lock.read_bytes()), cache / "npm")
        gateway_lock = json.loads((repo / "packaging/model-gateway/package-lock.json").read_bytes())
        node_notices = npm_notices(npm_rows, gateway_lock, bundled)
        inventory.write_bytes(canonical({"schema_version": 1, "package_lock_sha256": "afe100a99a0ddaba7f40fff63735c5d508f610695f909a4862a7523fa57f1425", "npm_version": "11.19.0", "packages": npm_rows}))
        audit.write_bytes(canonical(validate_node_closure(output / NODE_NAME, repo / "plugins/whatsapp_baileys", npm_rows, cache, work)))
        notices = output / f"THIRD_PARTY_NOTICES-{args.zerospace_version}.txt"
        for name in ("pip-26.2.1-py3-none-any.whl", "setuptools-84.0.0-py3-none-any.whl"):
            shutil.copyfile(repo / "packaging/macos/build-tools" / name, output / name)
        wheels_out = output / "wheels"
        wheels_out.mkdir()
        lock_data = json.loads(lock.read_text(encoding="utf-8"))
        for package in lock_data["packages"]:
            copy_verified(cache / package["filename"], wheels_out / package["filename"], package["size"], package["sha256"])
        use_locked_packaging(lock_data, wheels_out)
        validate_python_wheel_closure(lock_data, wheels_out)
        import claude_sdk_release as claude_sdk
        sdk_lock_data = claude_sdk.load(repo)
        sdk_wheel = claude_sdk.build_wheel(repo, python, cache, work, sdk_lock_data)
        sdk_lock = output / "claude-sdk-lock-v1.json"
        shutil.copyfile(repo / claude_sdk.LOCK, sdk_lock)
        for package in sdk_lock_data["packages"]:
            copy_verified(cache / package["filename"], wheels_out / package["filename"], package["size"], package["sha256"])
        shutil.copyfile(sdk_wheel, wheels_out / sdk_wheel.name)
        claude_sdk.check_built(wheels_out / sdk_wheel.name, sdk_lock_data)
        claude_sdk.validate_closure(sdk_lock_data, wheels_out, wheels_out / sdk_wheel.name)
        assets: list[dict[str, object]] = []
        assets.append(asset("bootstrap", bootstrap, "1.1.0", "staging/bootstrap", "none", "any", "first-party", redistribution="first-party", executable=True))
        assets.append(asset("installer", installer, "1.1.0", "app/zerospace_installer.pyz", "zipapp", "any", "first-party", redistribution="first-party"))
        assets.append(asset("native-host-bundle", signed_host, host_version, "staging/native-host", "tar.gz", "arm64", "first-party", redistribution="first-party"))
        assets.append(asset("native-host-source", native_source, host_version, "staging/native-source", "tar.gz", "arm64", "first-party", redistribution="first-party"))
        assets.append(asset("license-runtime", verifier, args.zerospace_version, "app/libexec/zerospace-license",
                            "none", "arm64", "first-party", redistribution="first-party", executable=True))
        assets.append(asset("application", app_tar, args.zerospace_version, "app/", "tar.gz", "arm64", "first-party", redistribution="first-party"))
        memory_lock = output / "memory-embedding-lock.json"
        shutil.copyfile(repo / "packaging/macos/release" / memory_lock.name, memory_lock)
        memory_asset = json.loads(memory_lock.read_text())["asset"]
        verify(cache / memory_asset["name"], memory_asset["size"], memory_asset["sha256"])
        # The release pins the model lock. Fetch the weights only when the installed bundle needs them.
        assets.append(asset("memory-embedding-lock", memory_lock, memory_asset["version"], "staging/memory-embedding-lock",
                            "json", "any", "first-party", redistribution="first-party"))
        assets.append(asset("python", output / PYTHON_NAME, "3.13.15", "toolchain/python/", "tar.gz", "arm64", "MPL-2.0"))
        assets.append(asset("node", output / NODE_NAME, "24.21.0", "toolchain/node/", "tar.xz", "arm64", "MIT"))
        assets.append(asset("python-lock", lock, "1", "staging/python-lock", "json", "any", "first-party", redistribution="first-party"))
        assets.append(asset("node-lock", package_lock, "3", "staging/node-lock", "json", "any", "MIT"))
        assets.append(asset("node-assets", inventory, "1", "staging/node-assets", "json", "any", "first-party", redistribution="first-party"))
        assets.append(asset("node-audit", audit, "1", "staging/node-audit", "json", "any", "first-party", redistribution="first-party"))
        assets.append(asset("build-pip", output / "pip-26.2.1-py3-none-any.whl", "26.2.1", "staging/wheels/", "wheel", "any", "MIT"))
        assets.append(asset("build-setuptools", output / "setuptools-84.0.0-py3-none-any.whl", "84.0.0", "staging/build/", "wheel", "any", "MIT"))
        for package in lock_data["packages"]:
            wheel = wheels_out / package["filename"]
            item = asset(f"wheel-{package['name'].replace('_','-')}", wheel, package["version"], "staging/wheels/", "wheel", "arm64" if "arm64" in package["platform_tag"] else "any", package["license"])
            item["source"]["path"] = f"wheels/{wheel.name}"
            item["required"] = package["scope"] == "core"  # Remaining wheels are specific to Whisper.
            assets.append(item)
        assets.append(asset("claude-sdk-lock", sdk_lock, "1", "staging/claude-sdk-lock", "json", "any", "first-party", redistribution="first-party"))
        for package in [*sdk_lock_data["packages"], {"name": "claude-agent-sdk", "version": sdk_lock_data["source"]["version"],
                                                    "filename": sdk_wheel.name, "platform_tag": "py3-none-any", "license": "MIT"}]:
            wheel = wheels_out / package["filename"]
            item = asset(f"sdk-wheel-{package['name']}", wheel, package["version"], "staging/wheels/", "wheel",
                         "arm64" if "arm64" in package["platform_tag"] else "any", package["license"])
            item["source"]["path"] = f"wheels/{wheel.name}"
            assets.append(item)            # required: the internal channel reads Claude only through the official SDK
        notice_lines = [
            "ZeroSpace third-party notices", "",
            "Python 3.13.15 standalone distribution: MPL-2.0 plus bundled CPython/component notices retained in the archive.",
            "Node.js 24.21.0 (including npm 11.19.0): MIT plus bundled dependency notices retained in the archive.",
        ]
        devkit = json.loads((repo / "packaging/macos/release/task-development-lock.json").read_bytes())
        notice_lines.extend(python_notices(assets, lock_data, sdk_lock_data, devkit, bundled))
        notice_lines.extend(node_notices)
        engine_lock = json.loads((repo / "packaging/macos/release/llama-engine-lock.json").read_text())
        notice_lines.append(f"llama.cpp b{engine_lock['build_number']} ({engine_lock['commit']}): MIT, with "
                            + ", ".join(f"{p['title']} ({p['license']})" for p in engine_lock["patches"])
                            + ". License texts are in app/libexec/llama-server-LICENSES.txt.")
        notice_lines.append("ZeroSpace Panel: Rust dependency licenses and sources in "
                            "ZeroSpace Panel.app/Contents/Resources/LICENSES.txt and Rust.html.")
        notice_lines.append("EmbeddingGemma 2 text INT8: Apache-2.0. Private runtime licenses are included in the model bundle.")
        notice_lines.extend(["", "FFmpeg n8.1.2-1: GPL-3.0-or-later (vendor-direct)", "Whisper model: NOASSERTION (vendor-direct)", ""])
        notices.write_text("\n".join(notice_lines), encoding="utf-8")
        for index, row in enumerate(npm_rows):
            tarball = cache / "npm" / str(row["filename"])
            npm_asset = asset(
                f"npm-{index:03d}", tarball, str(row["version"]), "staging/npm/", "none", "any",
                str(row["license"]), source_kind="vendor-https", url=str(row["resolved"]),
                redistribution="vendor-direct", allowed_hosts=["registry.npmjs.org"],
            )
            assets.append(npm_asset)
        ffmpeg_cache = cache / FFMPEG_NAME
        verify(ffmpeg_cache, FFMPEG_SIZE, FFMPEG_SHA)
        assets.append(asset("ffmpeg", ffmpeg_cache, "8.1.2-1", "toolchain/ffmpeg/bin/ffmpeg", "none", "arm64", "GPL-3.0-or-later", source_kind="vendor-https", url="https://github.com/shaka-project/static-ffmpeg-binaries/releases/download/n8.1.2-1/ffmpeg-osx-arm64", redistribution="vendor-direct", executable=True, allowed_hosts=["github.com", "release-assets.githubusercontent.com"], required=True))
        model_ids = []
        for name, (size, digest) in MODEL_FILES.items():
            path = cache / name
            verify(path, size, digest)
            asset_id = "model-config" if name == "config.json" else "model-weights"
            model_ids.append(asset_id)
            assets.append(asset(asset_id, path, MODEL_REVISION, f"models/{name}", "json" if name.endswith(".json") else "none", "any", "NOASSERTION", source_kind="vendor-https", url=f"https://huggingface.co/mlx-community/whisper-large-v3-turbo/resolve/{MODEL_REVISION}/{name}?download=true", redistribution="vendor-direct", allowed_hosts=["huggingface.co", "hf.co", "*.huggingface.co", "*.hf.co", "cas-bridge.xethub.hf.co"], required=False))
        sums = output / "SHA256SUMS"
        sum_lines = [f"{sha256(path)}  {path.relative_to(output).as_posix()}" for path in sorted(output.rglob("*")) if path.is_file() and path.name not in {"manifest.json", "SHA256SUMS"}]
        sums.write_text("\n".join(sum_lines) + "\n", encoding="utf-8")
        assets.append(asset("sha256sums", sums, "1", "staging/SHA256SUMS", "text", "any", "first-party", redistribution="first-party"))
        assets.append(asset("third-party-notices", notices, args.zerospace_version, "staging/notices", "text", "any", "first-party", redistribution="first-party"))
        release_id = f"zerospace-{args.zerospace_version}-darwin-arm64.{args.release_iteration}+{args.source_commit[:12]}"
        manifest = {
            "schema_version": 1, "zerospace_version": args.zerospace_version, "release_id": release_id,
            "source_commit": args.source_commit, "architecture": "arm64", "macos_min": "14.0",
            "created_at": datetime.fromtimestamp(args.source_date_epoch, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "bootstrap": {"version": "1.1.0", "asset": "bootstrap"}, "installer": {"version": "1.1.0", "asset": "installer"},
            "application": {"version": args.zerospace_version, "asset": "application"}, "python": {"version": "3.13.15", "asset": "python"},
            "node": {"version": "24.21.0", "asset": "node"}, "npm": {"version": "11.19.0"}, "ffmpeg": {"version": "8.1.2-1", "asset": "ffmpeg"},
            "python_dependencies": {"lock_version": 1, "lock_asset": "python-lock", "install_mode": "no-index-no-deps-require-hashes", "count": 35},
            "node_lock": {"asset": "node-lock", "package_assets_lock": "node-assets", "audit_asset": "node-audit", "lockfile_version": 3, "install_command": "npm ci --ignore-scripts=false", "audit_expected": 0},
            "asr_model": {"provider": "huggingface", "repository": "mlx-community/whisper-large-v3-turbo", "revision": MODEL_REVISION, "files": model_ids, "offline_required": True},
            "compatibility": {"min_installer": "1.1.0", "max_manifest_schema": 1, "from_release": [], "migration": "none"},
            "assets": assets,
        }
        (output / "manifest.json").write_bytes(canonical(manifest))
        write_version_descriptor(output / "manifest.json", version_output)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--prepare-release-markers", action="store_true", help="Update the seven headers before committing")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--release-iteration", required=True, type=int)
    if "--prepare-release-markers" in sys.argv[1:]:
        return parser.parse_args()
    parser.add_argument("--artifact-cache", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--zerospace-version", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--source-date-epoch", required=True, type=int)
    parser.add_argument("--version-output", help="Informational descriptor outside the release; default: sibling version.json")
    parser.add_argument('--audio-from-release', help='Reuse audio bytes from this authenticated release when its audio source matches')
    parser.add_argument('--audio-manifest-sha256', help='Required manifest pin for --audio-from-release')
    parser.add_argument("--license-trial", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.prepare_release_markers:
        release_markers(Path(args.repo).resolve(), args.release_iteration, prepare=True)
    else:
        build(args)
