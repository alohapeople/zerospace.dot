from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import re
from typing import Any
from urllib.parse import urlsplit

from .errors import fail


SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
RELEASE_RE = re.compile(r"^zerospace-[0-9A-Za-z.+-]+-darwin-arm64\.[0-9]+\+[0-9a-f]{12}$")
LEGACY_RE = re.compile(r"^legacy-[0-9a-f]{12}$")
ASSET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]+$")
CLAUDE_SDK_LOCK = "claude-sdk-lock"
TOP_LEVEL = {
    "schema_version", "zerospace_version", "release_id", "source_commit", "architecture",
    "macos_min", "created_at", "bootstrap", "installer", "application", "python", "node",
    "npm", "ffmpeg", "python_dependencies", "node_lock", "asr_model", "compatibility", "assets",
}
ASSET_FIELDS = {
    "id", "name", "version", "source", "size", "sha256", "compression", "destination",
    "architecture", "license", "executable", "required",
}
KNOWN_DOWNLOAD_HOSTS = {
    "github.com", "release-assets.githubusercontent.com", "registry.npmjs.org", "huggingface.co",
    "cdn-lfs.hf.co", "cdn-lfs-us-1.hf.co", "cdn-lfs-eu-1.hf.co", "cas-bridge.xethub.hf.co",
    "us.aws.cdn.hf.co",
    "hf.co",
}


def newer_release(candidate: str, current: str) -> bool:
    """Order authenticated product releases by version, then build iteration."""
    def order(release: str):
        match = re.fullmatch(r"zerospace-(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?-darwin-arm64\.(\d+)\+[0-9a-f]{12}", release)
        if not match:
            return None
        major, minor, patch, preview, iteration = match.groups()
        identifiers = tuple((0, int(part)) if part.isdigit() else (1, part)
                            for part in preview.split(".")) if preview else ()
        return int(major), int(minor), int(patch), preview is None, identifiers, int(iteration)

    after = order(candidate)
    if current == "legacy-b5946bd71236":
        return after is not None
    before = order(current)
    return before is not None and after is not None and after > before


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def _exact_keys(value: Any, required: set[str], *, context: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != required:
        fail("manifest_invalid", component=context, phase="manifest", detail=f"{context} fields invalid")
    return value


def _version_pair(value: str) -> tuple[int, int]:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", value):
        fail("manifest_invalid", component="compatibility", phase="manifest", detail="invalid macos_min")
    major, minor = value.split(".")
    return int(major), int(minor)


@dataclass(frozen=True, slots=True)
class Asset:
    id: str
    name: str
    version: str
    source_kind: str
    source_value: str
    allowed_redirect_hosts: tuple[str, ...]
    size: int
    sha256: str
    compression: str
    destination: str
    architecture: str
    license: dict[str, Any]
    executable: bool
    required: bool = True


@dataclass(frozen=True, slots=True)
class Manifest:
    raw: dict[str, Any]
    assets: tuple[Asset, ...]

    @property
    def release_id(self) -> str:
        return self.raw["release_id"]

    @property
    def zerospace_version(self) -> str:
        return self.raw["zerospace_version"]

    @property
    def optional_asset_ids(self) -> frozenset[str]:
        """Optional audio assets: FFmpeg, the Whisper model and the Python wheels only Whisper uses."""
        return frozenset(asset.id for asset in self.assets if not asset.required)

    @property
    def whisper_asset_ids(self) -> frozenset[str]:
        """Model plus runtime wheels: installed together, only when Whisper is the selected engine."""
        return self.optional_asset_ids - {self.raw["ffmpeg"]["asset"]}

    def asset(self, asset_id: str) -> Asset:
        for asset in self.assets:
            if asset.id == asset_id:
                return asset
        fail("asset_missing", component=asset_id, phase="manifest")


def _validate_component(value: Any, name: str) -> None:
    item = _exact_keys(value, {"version", "asset"}, context=name)
    if not isinstance(item["version"], str) or not ASSET_ID_RE.fullmatch(item["asset"]):
        fail("manifest_invalid", component=name, phase="manifest")


def _validate_asset(value: Any) -> Asset:
    item = _exact_keys(value, ASSET_FIELDS, context="asset")
    if not isinstance(item["id"], str) or not ASSET_ID_RE.fullmatch(item["id"]):
        fail("manifest_invalid", component="asset", phase="manifest", detail="asset id invalid")
    if not isinstance(item["name"], str) or not item["name"] or "/" in item["name"]:
        fail("manifest_invalid", component=item["id"], phase="manifest", detail="asset name invalid")
    if not isinstance(item["version"], str) or not item["version"]:
        fail("manifest_invalid", component=item["id"], phase="manifest")
    if not isinstance(item["size"], int) or isinstance(item["size"], bool) or item["size"] <= 0:
        fail("manifest_invalid", component=item["id"], phase="manifest", detail="asset size invalid")
    limits = {
        "bootstrap": 512 * 1024,
        "native-host-source": 1024 * 1024,
        "native-host-bundle": 1024 * 1024,
        "installer": 16 * 1024 * 1024,
        "application": 128 * 1024 * 1024,
        "python": 64 * 1024 * 1024,
        "node": 64 * 1024 * 1024,
        "ffmpeg": 64 * 1024 * 1024,
        "model-config": 1024 * 1024,
        "model-weights": 2 * 1024 * 1024 * 1024,
        "embeddinggemma2": 512 * 1024 * 1024,
    }
    maximum = limits.get(item["id"], 64 * 1024 * 1024 if str(item.get("destination", "")).startswith("staging/npm/") else 128 * 1024 * 1024 if item.get("compression") == "wheel" else 16 * 1024 * 1024)
    if item["size"] > maximum:
        fail("manifest_invalid", component=item["id"], phase="manifest", detail="asset exceeds class limit")
    if not isinstance(item["sha256"], str) or not SHA_RE.fullmatch(item["sha256"]):
        fail("manifest_invalid", component=item["id"], phase="manifest", detail="asset sha invalid")
    if item["compression"] not in {"none", "tar.gz", "tar.xz", "wheel", "zipapp", "json", "text"}:
        fail("manifest_invalid", component=item["id"], phase="manifest")
    if item["architecture"] not in {"arm64", "universal2", "any"}:
        fail("manifest_invalid", component=item["id"], phase="manifest")
    if not isinstance(item["destination"], str) or not re.match(r"^(app|bin|toolchain|models|staging)/", item["destination"]):
        fail("manifest_invalid", component=item["id"], phase="manifest")
    if not isinstance(item["required"], bool) or not isinstance(item["executable"], bool):
        fail("manifest_invalid", component=item["id"], phase="manifest")
    license_value = _exact_keys(item["license"], {"spdx", "redistribution", "notice", "source_offer"}, context="license")
    if not isinstance(license_value["spdx"], str) or license_value["redistribution"] not in {"allowed", "vendor-direct", "first-party"}:
        fail("manifest_invalid", component=item["id"], phase="manifest")
    if not isinstance(license_value["notice"], bool) or not isinstance(license_value["source_offer"], bool):
        fail("manifest_invalid", component=item["id"], phase="manifest")
    source = item["source"]
    if not isinstance(source, dict) or source.get("kind") not in {"release-relative", "vendor-https"}:
        fail("manifest_invalid", component=item["id"], phase="manifest")
    if source["kind"] == "release-relative":
        source = _exact_keys(source, {"kind", "path"}, context="source")
        path = source["path"]
        if not isinstance(path, str) or path.startswith("/") or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
            fail("manifest_invalid", component=item["id"], phase="manifest", detail="release path invalid")
        source_value = path
        redirect_hosts: tuple[str, ...] = ()
    else:
        source = _exact_keys(source, {"kind", "url", "allowed_redirect_hosts"}, context="source")
        parsed = urlsplit(source["url"] if isinstance(source["url"], str) else "")
        hosts = source["allowed_redirect_hosts"]
        permitted_hosts = KNOWN_DOWNLOAD_HOSTS
        if item['id'] in {'model-config', 'model-weights'} and item['destination'].startswith('models/') and parsed.hostname == 'huggingface.co':
            permitted_hosts = permitted_hosts | {'*.hf.co', '*.huggingface.co'}
        if parsed.scheme != "https" or not parsed.hostname or parsed.hostname.lower() not in KNOWN_DOWNLOAD_HOSTS or parsed.username or parsed.password or parsed.fragment or parsed.port not in {None, 443}:
            fail("manifest_invalid", component=item["id"], phase="manifest", detail="vendor URL invalid")
        if not isinstance(hosts, list) or len(hosts) != len(set(hosts)) or not all(isinstance(host, str) and host == host.lower() and host in permitted_hosts for host in hosts):
            fail("manifest_invalid", component=item["id"], phase="manifest", detail="redirect hosts invalid")
        source_value = source["url"]
        redirect_hosts = tuple(hosts)
    return Asset(
        id=item["id"], name=item["name"], version=item["version"], source_kind=source["kind"],
        source_value=source_value, allowed_redirect_hosts=redirect_hosts, size=item["size"],
        sha256=item["sha256"], compression=item["compression"], destination=item["destination"],
        architecture=item["architecture"], license=license_value, executable=item["executable"],
        required=item["required"],
    )


def load_and_validate_manifest(data: bytes) -> Manifest:
    if len(data) > 1024 * 1024:
        fail("manifest_invalid", component="manifest", phase="manifest", detail="manifest size limit")
    try:
        raw = json.loads(data.decode("utf-8", errors="strict"), object_pairs_hook=_reject_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        fail("manifest_invalid", component="manifest", phase="manifest", detail=str(exc))
    root = _exact_keys(raw, TOP_LEVEL, context="manifest")
    if root["schema_version"] != 1:
        fail("manifest_invalid", component="manifest", phase="manifest", detail="unknown schema")
    if not isinstance(root["zerospace_version"], str) or not SEMVER_RE.fullmatch(root["zerospace_version"]):
        fail("manifest_invalid", component="manifest", phase="manifest")
    if not isinstance(root["release_id"], str) or not RELEASE_RE.fullmatch(root["release_id"]):
        fail("manifest_invalid", component="manifest", phase="manifest")
    if not isinstance(root["source_commit"], str) or not re.fullmatch(r"[0-9a-f]{40}", root["source_commit"]):
        fail("manifest_invalid", component="manifest", phase="manifest")
    if root["architecture"] != "arm64":
        fail("manifest_invalid", component="manifest", phase="manifest")
    if not root["release_id"].startswith(f"zerospace-{root['zerospace_version']}-darwin-arm64.") or not root["release_id"].endswith("+" + root["source_commit"][:12]):
        fail("manifest_invalid", component="release_id", phase="manifest", detail="release identity mismatch")
    _version_pair(root["macos_min"])
    try:
        if not isinstance(root["created_at"], str) or not root["created_at"].endswith("Z"):
            raise ValueError
        datetime.fromisoformat(root["created_at"].replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        fail("manifest_invalid", component="manifest", phase="manifest")
    for name in ("bootstrap", "installer", "application", "python", "node", "ffmpeg"):
        _validate_component(root[name], name)
    npm = _exact_keys(root["npm"], {"version"}, context="npm")
    if not isinstance(npm["version"], str):
        fail("manifest_invalid", component="npm", phase="manifest")
    python_deps = _exact_keys(root["python_dependencies"], {"lock_version", "lock_asset", "install_mode", "count"}, context="python_dependencies")
    if python_deps != {"lock_version": 1, "lock_asset": python_deps.get("lock_asset"), "install_mode": "no-index-no-deps-require-hashes", "count": 35} or not ASSET_ID_RE.fullmatch(str(python_deps["lock_asset"])):
        fail("manifest_invalid", component="python_dependencies", phase="manifest")
    node_lock = _exact_keys(root["node_lock"], {"asset", "package_assets_lock", "audit_asset", "lockfile_version", "install_command", "audit_expected"}, context="node_lock")
    if node_lock["lockfile_version"] != 3 or node_lock["install_command"] != "npm ci --ignore-scripts=false" or node_lock["audit_expected"] != 0:
        fail("manifest_invalid", component="node_lock", phase="manifest")
    model = _exact_keys(root["asr_model"], {"provider", "repository", "revision", "files", "offline_required"}, context="asr_model")
    if model["provider"] != "huggingface" or model["offline_required"] is not True or not re.fullmatch(r"[0-9a-f]{40}", str(model["revision"])):
        fail("manifest_invalid", component="asr_model", phase="manifest")
    if not isinstance(model["files"], list) or model["files"] != ["model-config", "model-weights"]:
        fail("manifest_invalid", component="asr_model", phase="manifest")
    compatibility = _exact_keys(root["compatibility"], {"min_installer", "max_manifest_schema", "from_release", "migration"}, context="compatibility")
    if not SEMVER_RE.fullmatch(str(compatibility["min_installer"])) or compatibility["max_manifest_schema"] != 1 or compatibility["migration"] not in {"none", "required-unsupported"}:
        fail("manifest_invalid", component="compatibility", phase="manifest")
    from_release = compatibility["from_release"]
    if not isinstance(from_release, list) or len(from_release) != len(set(from_release)) or not all(isinstance(value, str) and (RELEASE_RE.fullmatch(value) or LEGACY_RE.fullmatch(value)) for value in from_release):
        fail("manifest_invalid", component="compatibility", phase="manifest")
    if not isinstance(root["assets"], list) or not root["assets"]:
        fail("manifest_invalid", component="assets", phase="manifest")
    assets = tuple(_validate_asset(value) for value in root["assets"])
    ids = [asset.id for asset in assets]
    if len(ids) != len(set(ids)):
        fail("manifest_invalid", component="assets", phase="manifest", detail="duplicate asset id")
    iteration = int(root["release_id"].rsplit("+", 1)[0].rsplit(".", 1)[1])
    if "native-host-bundle" in ids or iteration >= 196:
        from .app_host import APPROVED_HOST_ARCHIVES, MINIMAL_HOST_VERSION
        inventory = {asset.id: asset for asset in assets}
        bundle = inventory.get("native-host-bundle")
        source = inventory.get("native-host-source")
        expected = APPROVED_HOST_ARCHIVES.get(bundle.sha256) if bundle is not None else None
        for name, host in (("native-host-bundle", bundle), ("native-host-source", source)):
            if (host is None or host.version != MINIMAL_HOST_VERSION or expected is None
                    or name == "native-host-source" and host.sha256 != expected[0]
                    or not host.required or host.compression != "tar.gz" or host.architecture != "arm64"):
                fail("manifest_invalid", component=name, phase="manifest", detail="unapproved native host")
    if "license-runtime" in ids or iteration >= 292:
        from . import license_runtime as tool
        # This reader also accepts authenticated future manifests. Only the
        # target installer knows the exact hashes of its two verifier builds.
        runtime = next((a for a in assets if a.id == "license-runtime"), None)
        if (runtime is None or not runtime.required or not runtime.executable or runtime.compression != "none"
                or runtime.architecture != "arm64" or runtime.source_kind != "release-relative"
                or runtime.source_value != tool.NAME or runtime.destination != "app/libexec/" + tool.NAME
                or runtime.name != tool.NAME):
            fail("manifest_invalid", component="license-runtime", phase="manifest", detail="unapproved license tool")
    references = {
        root[name]["asset"] for name in ("bootstrap", "installer", "application", "python", "node", "ffmpeg")
    }
    references.update({python_deps["lock_asset"], node_lock["asset"], node_lock["package_assets_lock"], node_lock["audit_asset"], *model["files"], "sha256sums", "third-party-notices"})
    # The Claude Agent SDK group travels inside assets only (no top-level field, so R111 and this reader accept each other's manifests):
    # a first-party lock asset "claude-sdk-lock" and its required "sdk-wheel-*" wheels. A release without it is an earlier release.
    sdk = [asset for asset in assets if asset.id.startswith("sdk-wheel-")]
    has_lock = CLAUDE_SDK_LOCK in ids
    if (has_lock != bool(sdk)) or any(asset.compression != "wheel" or not asset.required for asset in sdk) or (
            has_lock and next(a for a in assets if a.id == CLAUDE_SDK_LOCK).compression != "json"):
        fail("manifest_invalid", component="claude-sdk", phase="manifest", detail="claude sdk inventory invalid")
    missing = references - set(ids)
    if missing:
        fail("manifest_invalid", component="assets", phase="manifest", detail=f"missing references: {sorted(missing)}")
    optional = {asset.id for asset in assets if not asset.required}
    allowed = {root["ffmpeg"]["asset"], *model["files"], *(asset.id for asset in assets if asset.id.startswith("wheel-"))}
    optional_whisper = optional - {root["ffmpeg"]["asset"]}
    if not optional <= allowed or (optional_whisper and set(model["files"]) - optional_whisper):
        fail("manifest_invalid", component="assets", phase="manifest", detail="only the audio fallback may be optional")
    model_assets = {asset.id: asset for asset in assets}
    if model_assets["model-config"].name != "config.json" or model_assets["model-weights"].name != "weights.safetensors":
        fail("manifest_invalid", component="asr_model", phase="manifest", detail="model inventory invalid")
    return Manifest(raw=root, assets=assets)


def ensure_platform(manifest: Manifest, architecture: str, macos_version: str) -> None:
    if architecture != "arm64" or _version_pair(macos_version) < _version_pair(manifest.raw["macos_min"]):
        fail("unsupported_platform", component="platform", phase="bootstrap")
