"""Offline, reproducible packaging of the official Claude Agent SDK (T-000045 X).

The official macOS wheels embed the Claude Code executable, which is not redistributable under the SDK's MIT license, so the release
builds claude-agent-sdk from its official MIT sdist (pinned by PyPI sha256) with locked build tools, without network and with a fixed
SOURCE_DATE_EPOCH, and refuses the result unless it is byte-identical to the locked wheel and carries no executable. Its runtime
closure is the locked set of official PyPI wheels. Nothing here runs at install time; the installer installs only these verified files.
"""
from __future__ import annotations

import email.parser
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import zipfile
from urllib.parse import urlsplit

LOCK = Path("packaging/macos/release/claude-sdk-lock.json")
SDK = "claude-agent-sdk"
ENV_MARKERS = {
    "python_version": "3.13", "python_full_version": "3.13.15", "implementation_version": "3.13.15",
    "sys_platform": "darwin", "platform_machine": "arm64", "platform_system": "Darwin",
    "os_name": "posix", "implementation_name": "cpython", "platform_python_implementation": "CPython",
    # Neither the kernel build nor the host running the builder is a target input.
    "platform_release": "", "platform_version": "",
}


def canonical_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def verify(path: Path, size: int, digest: str) -> None:
    if not path.is_file() or path.is_symlink() or path.stat().st_size != size or _sha256(path) != digest:
        raise SystemExit(f"claude sdk artifact invalid: {path.name}")


def load(repo: Path) -> dict:
    data = json.loads((repo / LOCK).read_text(encoding="utf-8"))
    if data.get("lock_version") != 1 or data.get("python_version") != "3.13.15" or data.get("target") != "cp313-cp313-macosx_14_0_arm64":
        raise SystemExit("claude sdk lock invalid")
    for row in [*data["packages"], *data["build_tools"], data["source"]]:
        if urlsplit(str(row["url"])).hostname != "files.pythonhosted.org" or not row.get("license"):
            raise SystemExit(f"claude sdk lock row invalid: {row.get('name')}")
    names = [canonical_name(r["name"]) for r in data["packages"]]
    if names != sorted(names) or len(names) != len(set(names)) or SDK in names:
        raise SystemExit("claude sdk lock order or names invalid")
    return data


def metadata(wheel: Path):
    with zipfile.ZipFile(wheel) as archive:
        names = [e for e in archive.namelist() if e.count("/") == 1 and e.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise SystemExit(f"wheel metadata invalid: {wheel.name}")
        return email.parser.BytesParser().parsebytes(archive.read(names[0]))


def dependency_parents(locked: dict, metadata_by_name: dict, roots: set[str]) -> dict[str, set[str]]:
    """Validate both release closures with the verified packaging wheel loaded by the builder."""
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version

    found = {name: set() for name in locked}
    pending = [(name, frozenset()) for name in sorted(roots)]
    seen = set()
    while pending:
        name, extras = pending.pop()
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        meta = metadata_by_name[name]
        python = meta.get("Requires-Python")
        try:
            if python and not SpecifierSet(python).contains(ENV_MARKERS["python_full_version"]):
                raise SystemExit(f"incompatible Requires-Python: {name} {python}")
        except ValueError:
            raise SystemExit(f"invalid Requires-Python: {name} {python}") from None
        for text in meta.get_all("Requires-Dist", []):
            try:
                requirement = Requirement(text)
                if requirement.marker and not any(
                    requirement.marker.evaluate({**ENV_MARKERS, "extra": extra}) for extra in extras or {""}
                ):
                    continue
            except (KeyError, ValueError):
                raise SystemExit(f"wheel requirement invalid: {name} -> {text}") from None
            dependency = canonical_name(requirement.name)
            if dependency not in found:
                raise SystemExit(f"unlocked Python dependency: {name} -> {dependency}")
            try:
                version = Version(str(metadata_by_name[dependency]["Version"]))
            except ValueError:
                raise SystemExit(f"wheel version invalid: {dependency}") from None
            if (not requirement.specifier.contains(version, prereleases=True)
                    or (requirement.url and requirement.url != locked[dependency].get("url"))):
                raise SystemExit(f"incompatible Python dependency: {name} -> {text} (locked {version})")
            found[dependency].add(name)
            pending.append((dependency, frozenset(requirement.extras)))
    return found


def parents(data: dict, wheels: Path, built: Path) -> dict[str, list[str]]:
    """Follow requested extras (mcp -> pyjwt[crypto] -> cryptography) from the SDK."""
    locked = {canonical_name(row["name"]): row for row in data["packages"]}
    records = {name: metadata(wheels / row["filename"]) for name, row in locked.items()}
    records[SDK] = metadata(built)
    found = dependency_parents(locked, records, {SDK})
    unreachable = [name for name, values in found.items() if not values]
    if unreachable:
        raise SystemExit("claude sdk lock has unreachable packages: " + ", ".join(sorted(unreachable)))
    return {name: sorted(values) for name, values in found.items()}


def validate_closure(data: dict, wheels: Path, built: Path) -> None:
    for row in data["packages"]:
        wheel = wheels / row["filename"]
        verify(wheel, int(row["size"]), str(row["sha256"]))
        meta = metadata(wheel)
        if canonical_name(str(meta["Name"])) != canonical_name(row["name"]) or str(meta["Version"]) != row["version"]:
            raise SystemExit(f"wheel identity invalid: {wheel.name}")
    computed = parents(data, wheels, built)
    for row in data["packages"]:
        if row.get("parents") != computed[canonical_name(row["name"])]:
            raise SystemExit(f"python dependency parents mismatch: {row['name']}")


def check_built(wheel: Path, data: dict) -> None:
    expected = data["built_wheel"]
    verify(wheel, int(expected["size"]), str(expected["sha256"]))
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
    bundled = [n for n in names if "/_bundled/" in n]
    if bundled != expected["allowed_bundled"] or any(n in names for n in expected["forbidden_paths"]):
        raise SystemExit("claude sdk wheel carries a bundled executable")
    meta = metadata(wheel)
    if canonical_name(str(meta["Name"])) != SDK or str(meta["Version"]) != data["source"]["version"] or meta["License"] != "MIT":
        raise SystemExit("claude sdk wheel identity invalid")


def build_wheel(repo: Path, python: Path, cache: Path, work: Path, data: dict) -> Path:
    """Build the SDK wheel from the locked sdist with the locked build tools only: no index, no build isolation, no network."""
    source = data["source"]
    verify(cache / source["filename"], int(source["size"]), str(source["sha256"]))
    for row in data["build_tools"]:
        verify(cache / row["filename"], int(row["size"]), str(row["sha256"]))
    build_tools = repo / "packaging/macos/build-tools"
    pip_wheel = build_tools / "pip-26.2.1-py3-none-any.whl"
    verify(pip_wheel, 1_816_632, "71138adf1f4ca900cdb7d289c21b7494329f2332b6d85f0e1c42108c0384ed3e")
    root = work / "claude-sdk"
    venv, home, unpack, out = root / "venv", root / "home", root / "src", root / "out"
    for path in (home, unpack, out):
        path.mkdir(parents=True, mode=0o700)
    subprocess.run([str(python), "-B", "-I", "-s", "-E", "-m", "venv", "--without-pip", str(venv)], check=True)
    launcher = [str(venv / "bin/python"), "-B", "-I", "-s", "-E", "-c",
                "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('pip',run_name='__main__')", str(pip_wheel)]
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "PYTHONNOUSERSITE": "1", "PYTHONPATH": "", "PIP_CONFIG_FILE": "/dev/null",
           "PIP_NO_INDEX": "1", "PIP_NO_CACHE_DIR": "1", "SOURCE_DATE_EPOCH": str(data["built_wheel"]["source_date_epoch"])}
    requirements = root / "build-requirements.txt"
    requirements.write_text("".join(f"{r['name']}=={r['version']} --hash=sha256:{r['sha256']}\n" for r in data["build_tools"]), encoding="utf-8")
    subprocess.run(launcher + ["install", "--no-index", "--no-deps", "--require-hashes", "--only-binary=:all:", "--find-links", str(cache),
                               "-r", str(requirements)], env=env, check=True)
    with tarfile.open(cache / source["filename"]) as archive:
        archive.extractall(unpack, filter="data")
    tree = unpack / f"claude_agent_sdk-{source['version']}"
    subprocess.run(launcher + ["wheel", "--no-deps", "--no-build-isolation", "--no-index", "--no-cache-dir", "--wheel-dir", str(out), str(tree)],
                   env=env, check=True)
    wheel = out / data["built_wheel"]["filename"]
    check_built(wheel, data)
    return wheel


def notices(data: dict, shipped: dict[tuple[str, str, str], set[str]]) -> list[str]:
    lines = ["", "Claude Agent SDK runtime (required, built offline without the Claude Code executable):",
             f"- {data['source']['name']} {data['source']['version']}: {data['source']['license']} (sdist sha256 {data['source']['sha256']})",
             "The SDK wheel and its runtime dependencies are listed in the Python inventory.",
             "", "Claude Agent SDK build tools:"]
    for row in data["build_tools"]:
        destinations = shipped.get((canonical_name(row["name"]), row["version"], row["sha256"]))
        usage = "also shipped at " + ", ".join(sorted(destinations)) if destinations else "build only"
        lines.append(f"- {row['name']} {row['version']}: {row['license']} ({usage}, sha256 {row['sha256']})")
    return lines
