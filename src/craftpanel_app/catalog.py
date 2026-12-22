"""Dynamic Minecraft version and server-software catalog.

Nothing is hard-coded to a particular Minecraft release: versions and loader
builds are resolved from the official metadata services and cached in memory.
"""
from __future__ import annotations

import copy
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from .util import ExternalServiceError, NotFoundError, UnsupportedError, http_json

MOJANG_MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
PAPER_PROJECT = "https://fill.papermc.io/v3/projects/paper"
PAPER_BUILDS = "https://fill.papermc.io/v3/projects/paper/versions/{version}/builds"
PURPUR_PROJECT = "https://api.purpurmc.org/v2/purpur"
PURPUR_VERSION = "https://api.purpurmc.org/v2/purpur/{version}"
PURPUR_DOWNLOAD = "https://api.purpurmc.org/v2/purpur/{version}/{build}/download"
FABRIC_LOADERS = "https://meta.fabricmc.net/v2/versions/loader/{version}"
FABRIC_INSTALLERS = "https://meta.fabricmc.net/v2/versions/installer"
FABRIC_SERVER_JAR = (
    "https://meta.fabricmc.net/v2/versions/loader/{version}/{loader}/{installer}/server/jar"
)
FORGE_PROMOTIONS = "https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json"
FORGE_INSTALLER = (
    "https://maven.minecraftforge.net/net/minecraftforge/forge/{version}-{loader}/"
    "forge-{version}-{loader}-installer.jar"
)
NEOFORGE_METADATA = "https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml"
NEOFORGE_INSTALLER = (
    "https://maven.neoforged.net/releases/net/neoforged/neoforge/{loader}/"
    "neoforge-{loader}-installer.jar"
)

LOADERS: list[dict] = [
    {
        "id": "vanilla",
        "name": "Vanilla",
        "tagline": "The official Minecraft server. Simple, stable and no mods needed.",
        "kind": "vanilla",
        "mod_kind": None,
        "mod_type": None,
        "section": None,
        "accent": "#7dd3fc",
    },
    {
        "id": "paper",
        "name": "Paper",
        "tagline": "Fast, optimised server software with support for Bukkit/Paper plugins.",
        "kind": "plugins",
        "mod_kind": "plugins",
        "mod_type": "plugin",
        "section": "Plugins",
        "accent": "#fbbf24",
    },
    {
        "id": "purpur",
        "name": "Purpur",
        "tagline": "Paper-compatible with extra gameplay options and plugins.",
        "kind": "plugins",
        "mod_kind": "plugins",
        "mod_type": "plugin",
        "section": "Plugins",
        "accent": "#c084fc",
    },
    {
        "id": "fabric",
        "name": "Fabric",
        "tagline": "Lightweight mod loader. Great for performance and modern modpacks.",
        "kind": "mods",
        "mod_kind": "mods",
        "mod_type": "mod",
        "section": "Mods",
        "accent": "#e2cfa8",
    },
    {
        "id": "neoforge",
        "name": "NeoForge",
        "tagline": "The modern Forge fork used by many big modpacks.",
        "kind": "mods",
        "mod_kind": "mods",
        "mod_type": "mod",
        "section": "Mods",
        "accent": "#fb923c",
    },
    {
        "id": "forge",
        "name": "Forge",
        "tagline": "The classic modding platform with a huge library of mods.",
        "kind": "mods",
        "mod_kind": "mods",
        "mod_type": "mod",
        "section": "Mods",
        "accent": "#f87171",
    },
]
LOADER_BY_ID = {loader["id"]: loader for loader in LOADERS}

POPULAR_VERSIONS = [
    "1.21.11",
    "1.21.8",
    "1.21.4",
    "1.21.1",
    "1.20.6",
    "1.20.4",
    "1.20.1",
    "1.19.2",
    "1.18.2",
    "1.16.5",
    "1.12.2",
    "1.8.9",
]


class _TTLCache:
    def __init__(self, ttl: float = 600):
        self.ttl = ttl
        self._items: dict = {}
        self._lock = threading.Lock()
        self._generation: dict = {}

    def get(self, key):
        with self._lock:
            item = self._items.get(key)
            if item and time.monotonic() - item[0] < self.ttl:
                return item[1]
        return None

    def set(self, key, value):
        with self._lock:
            self._items[key] = (time.monotonic(), value)

    def clear(self):
        with self._lock:
            self._items.clear()


_cache = _TTLCache(600)
_inflight_lock = threading.Lock()


def _cached(key, loader_fn):
    value = _cache.get(key)
    if value is not None:
        return copy.deepcopy(value)
    # A small per-key lock keeps parallel browser requests from stampeding upstream APIs.
    with _inflight_lock:
        key_lock = _inflight_locks.setdefault(key, threading.Lock())
    with key_lock:
        value = _cache.get(key)
        if value is None:
            value = loader_fn()
            _cache.set(key, value)
    return copy.deepcopy(value)


_inflight_locks: dict = {}


def clear_caches() -> None:
    _cache.clear()


def _mojang_manifest() -> dict:
    data = http_json(MOJANG_MANIFEST, timeout=25)
    if not isinstance(data, dict) or "versions" not in data:
        raise ExternalServiceError("Mojang's version list looked unexpected.")
    return data


def get_versions() -> dict:
    def fetch():
        manifest = _mojang_manifest()
        releases = [item["id"] for item in manifest["versions"] if item.get("type") == "release"]
        if not releases:
            raise ExternalServiceError("Mojang did not return any Minecraft releases.")
        latest = manifest.get("latest", {}).get("release") or releases[0]
        popular: list[str] = []
        for version in [latest, *POPULAR_VERSIONS]:
            if version in releases and version not in popular:
                popular.append(version)
        popular = popular[:10]
        return {
            "latest": latest,
            "releases": releases,
            "popular": popular,
        }

    return _cached("versions", fetch)


def _version_metadata(version: str) -> dict:
    def fetch():
        manifest = _mojang_manifest()
        entry = next((item for item in manifest["versions"] if item["id"] == version), None)
        if not entry:
            raise NotFoundError(f"Minecraft {version} is not in Mojang's release list.")
        data = http_json(entry["url"], timeout=25)
        return {"entry": entry, "metadata": data}

    return _cached(f"mojang-meta:{version}", fetch)


def _paper_versions() -> list[str]:
    def fetch():
        data = http_json(PAPER_PROJECT, timeout=25)
        versions: list[str] = []
        for group in data.get("versions", {}).values():
            for version in group:
                if version not in versions:
                    versions.append(version)
        return versions

    return _cached("paper:versions", fetch)


def _paper_latest_build(version: str) -> dict:
    def fetch():
        if version not in _paper_versions():
            raise UnsupportedError(f"Paper does not have a build for Minecraft {version}.")
        builds = http_json(PAPER_BUILDS.format(version=quote(version, safe="")), timeout=30)
        if not isinstance(builds, list) or not builds:
            raise UnsupportedError(f"Paper has no builds for Minecraft {version} yet.")
        usable = [build for build in builds if "server:default" in build.get("downloads", {})]
        if not usable:
            raise UnsupportedError(f"Paper has no downloadable server build for Minecraft {version}.")
        stable = [build for build in usable if build.get("channel") == "STABLE"]
        chosen = stable[0] if stable else usable[0]
        download = chosen["downloads"]["server:default"]
        return {
            "loader": "paper",
            "loader_version": str(chosen["id"]),
            "url": download["url"],
            "sha256": download.get("checksums", {}).get("sha256"),
            "size": download.get("size"),
            "channel": chosen.get("channel"),
        }

    return _cached(f"paper:build:{version}", fetch)


def _purpur_versions() -> list[str]:
    def fetch():
        data = http_json(PURPUR_PROJECT, timeout=25)
        versions = data.get("versions", [])
        if not isinstance(versions, list):
            return []
        return list(versions)

    return _cached("purpur:versions", fetch)


def _purpur_latest_build(version: str) -> dict:
    def fetch():
        if version not in _purpur_versions():
            raise UnsupportedError(f"Purpur does not support Minecraft {version}.")
        data = http_json(PURPUR_VERSION.format(version=quote(version, safe="")), timeout=25)
        latest = data.get("builds", {}).get("latest")
        if latest is None:
            raise UnsupportedError(f"Purpur has no builds for Minecraft {version} yet.")
        return {
            "loader": "purpur",
            "loader_version": str(latest),
            "url": PURPUR_DOWNLOAD.format(version=quote(version, safe=""), build=quote(str(latest), safe="")),
            "sha256": None,
            "size": None,
            "channel": "RELEASE",
        }

    return _cached(f"purpur:build:{version}", fetch)


def _fabric_installer_version() -> str:
    def fetch():
        installers = http_json(FABRIC_INSTALLERS, timeout=20)
        if not isinstance(installers, list) or not installers:
            raise ExternalServiceError("Fabric did not return any installer versions.")
        stable = [item for item in installers if item.get("stable")]
        return (stable[0] if stable else installers[0])["version"]

    return _cached("fabric:installer", fetch)


def _fabric_choice(version: str) -> dict:
    def fetch():
        loaders = http_json(FABRIC_LOADERS.format(version=quote(version, safe="")), timeout=25)
        if not isinstance(loaders, list) or not loaders:
            raise UnsupportedError(f"Fabric does not support Minecraft {version}.")
        stable = [item for item in loaders if item.get("loader", {}).get("stable")]
        chosen = stable[0] if stable else loaders[0]
        loader_version = chosen["loader"]["version"]
        installer_version = _fabric_installer_version()
        return {
            "loader": "fabric",
            "loader_version": loader_version,
            "installer_version": installer_version,
            "url": FABRIC_SERVER_JAR.format(
                version=quote(version, safe=""),
                loader=quote(loader_version, safe=""),
                installer=quote(installer_version, safe=""),
            ),
            "sha256": None,
            "size": None,
        }

    return _cached(f"fabric:choice:{version}", fetch)


def _forge_promotions() -> dict:
    def fetch():
        data = http_json(FORGE_PROMOTIONS, timeout=25)
        promos = data.get("promos")
        if not isinstance(promos, dict):
            raise ExternalServiceError("Forge's version list looked unexpected.")
        return promos

    return _cached("forge:promos", fetch)


def _forge_choice(version: str) -> dict:
    def fetch():
        promos = _forge_promotions()
        loader = promos.get(f"{version}-recommended") or promos.get(f"{version}-latest")
        if not loader:
            candidates = [
                (key, value)
                for key, value in promos.items()
                if key.startswith(f"{version}-") and key.rsplit("-", 1)[-1] not in ("recommended", "latest")
            ]
            if candidates:
                loader = candidates[0][1]
        if not loader:
            raise UnsupportedError(f"Forge does not have a build for Minecraft {version}.")
        return {
            "loader": "forge",
            "loader_version": loader,
            "url": FORGE_INSTALLER.format(
                version=quote(version, safe=""), loader=quote(loader, safe="")
            ),
            "sha256": None,
            "size": None,
        }

    return _cached(f"forge:choice:{version}", fetch)


def _neoforge_versions() -> list[str]:
    def fetch():
        request_url = NEOFORGE_METADATA
        # Maven metadata is XML; read it as text through the same retry-friendly helper.
        import urllib.request

        from .util import USER_AGENT

        last_error: Exception | None = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(request_url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=25) as response:
                    xml = response.read().decode("utf-8", errors="replace")
                break
            except Exception as exc:  # noqa: BLE001 - retried and wrapped below
                last_error = exc
                if attempt < 2:
                    time.sleep(1.2 * (attempt + 1))
                    continue
                raise ExternalServiceError(
                    "Could not read NeoForge's version list. Check your internet connection and try again.",
                    detail=str(last_error),
                ) from exc
        return re.findall(r"<version>([^<]+)</version>", xml)

    return _cached("neoforge:versions", fetch)


def _neoforge_prefix(version: str) -> str:
    parts = version.split(".")
    if parts[0] == "1" and len(parts) >= 2 and parts[1].isdigit():
        if len(parts) >= 3 and parts[2].isdigit():
            return f"{parts[1]}.{parts[2]}."
        return f"{parts[1]}.0."
    return version + "."


def _neoforge_choice(version: str) -> dict:
    def fetch():
        prefix = _neoforge_prefix(version)
        candidates = [
            item
            for item in _neoforge_versions()
            if item.startswith(prefix) and len(item) > len(prefix) and item[len(prefix)].isdigit()
        ]
        if not candidates:
            raise UnsupportedError(f"NeoForge does not have a build for Minecraft {version}.")

        def numeric_key(item: str) -> tuple:
            core = item.split("-", 1)[0]
            return tuple(int(part) for part in re.findall(r"\d+", core))

        stable = [item for item in candidates if "-" not in item]
        pool = stable if stable else candidates
        loader = max(pool, key=numeric_key)
        return {
            "loader": "neoforge",
            "loader_version": loader,
            "url": NEOFORGE_INSTALLER.format(loader=quote(loader, safe="")),
            "sha256": None,
            "size": None,
            "channel": "STABLE" if stable else "BETA",
        }

    return _cached(f"neoforge:choice:{version}", fetch)


def required_java_major(version: str) -> int:
    if re.match(r"^26\.", version):
        return 25
    match = re.match(r"^1\.(\d+)(?:\.(\d+))?", version)
    if not match:
        return 21
    minor = int(match.group(1))
    patch = int(match.group(2) or 0)
    if minor >= 21:
        return 21
    if minor == 20:
        return 21 if patch >= 5 else 17
    if minor >= 18:
        return 17
    if minor == 17:
        return 16
    return 8


def _resolve(version: str, loader_id: str) -> dict:
    if loader_id not in LOADER_BY_ID:
        raise UnsupportedError(f"Unknown server software: {loader_id}.")
    if loader_id == "vanilla":
        info = _version_metadata(version)
        server = info["metadata"].get("downloads", {}).get("server")
        if not server:
            raise UnsupportedError(f"Minecraft {version} has no official server download.")
        java_major = info["metadata"].get("javaVersion", {}).get("majorVersion")
        result = {
            "loader": "vanilla",
            "loader_version": version,
            "url": server["url"],
            "sha256": server.get("sha256"),
            "sha1": server.get("sha1"),
            "size": server.get("size"),
            "launch": "jar",
            "jar_name": "server.jar",
            "java_major": required_java_major(version),
        }
        if isinstance(java_major, int) and java_major > 0:
            result["java_major"] = java_major
        return result
    if loader_id == "paper":
        resolved = _paper_latest_build(version)
        resolved.update({"launch": "jar", "jar_name": "server.jar", "java_major": required_java_major(version)})
        return resolved
    if loader_id == "purpur":
        resolved = _purpur_latest_build(version)
        resolved.update({"launch": "jar", "jar_name": "server.jar", "java_major": required_java_major(version)})
        return resolved
    if loader_id == "fabric":
        resolved = _fabric_choice(version)
        resolved.update(
            {
                "launch": "jar",
                "jar_name": "fabric-server-launch.jar",
                "java_major": required_java_major(version),
            }
        )
        return resolved
    if loader_id == "forge":
        resolved = _forge_choice(version)
        resolved.update({"launch": "installer", "java_major": required_java_major(version)})
        return resolved
    if loader_id == "neoforge":
        resolved = _neoforge_choice(version)
        resolved.update({"launch": "installer", "java_major": required_java_major(version)})
        return resolved
    raise UnsupportedError(f"Unknown server software: {loader_id}.")


def resolve_loader(version: str, loader_id: str) -> dict:
    """Resolve everything the installer needs for one version + loader pair."""
    try:
        return _cached(f"resolve:{version}:{loader_id}", lambda: _resolve(version, loader_id))
    except NotFoundError as exc:
        raise UnsupportedError(
            f"Minecraft {version} is not available from Mojang's release list."
        ) from exc


def _probe(version: str, loader_id: str) -> dict:
    definition = LOADER_BY_ID[loader_id]
    result = {
        "id": loader_id,
        "name": definition["name"],
        "tagline": definition["tagline"],
        "kind": definition["kind"],
        "mod_kind": definition["mod_kind"],
        "mod_type": definition["mod_type"],
        "section": definition["section"],
        "accent": definition["accent"],
        "supported": False,
        "loader_version": None,
        "detail": None,
        "reason": None,
    }
    try:
        resolved = resolve_loader(version, loader_id)
        result["supported"] = True
        result["loader_version"] = resolved["loader_version"]
        if loader_id == "vanilla":
            result["detail"] = f"Official server {version}"
        elif loader_id == "paper":
            channel = "stable" if resolved.get("channel") == "STABLE" else "experimental"
            result["detail"] = f"Build {resolved['loader_version']} ({channel})"
        elif loader_id == "purpur":
            result["detail"] = f"Build {resolved['loader_version']}"
        elif loader_id == "fabric":
            result["detail"] = f"Loader {resolved['loader_version']}"
        elif loader_id == "forge":
            result["detail"] = f"Forge {resolved['loader_version']}"
        elif loader_id == "neoforge":
            channel = "beta" if resolved.get("channel") == "BETA" else "stable"
            result["detail"] = f"NeoForge {resolved['loader_version']} ({channel})"
    except Exception as exc:  # noqa: BLE001 - one unavailable loader must not break the others
        result["reason"] = exc.message if hasattr(exc, "message") else str(exc)
    return result


def loader_info(version: str) -> dict:
    """Return Java requirement plus availability of every supported loader for a version."""
    versions = get_versions()
    if version not in versions["releases"]:
        raise UnsupportedError(
            f"Minecraft {version} is not in Mojang's release list. Pick a release version."
        )

    def fetch():
        with ThreadPoolExecutor(max_workers=len(LOADERS)) as pool:
            probed = list(pool.map(lambda item: _probe(version, item["id"]), LOADERS))
        java_major = required_java_major(version)
        if probed[0]["supported"]:
            try:
                java_major = resolve_loader(version, "vanilla")["java_major"]
            except Exception:  # noqa: BLE001
                pass
        return {"version": version, "java_major": java_major, "loaders": probed}

    return _cached(f"loader-info:{version}", fetch)


def search_facets(version: str, loader_id: str) -> dict:
    """Modrinth search/version filters for a CraftPanel loader."""
    definition = LOADER_BY_ID.get(loader_id)
    if not definition or definition["mod_type"] is None:
        raise UnsupportedError("This server type does not support mods or plugins.")
    if loader_id == "paper":
        categories = ["paper"]
        accepted = ["paper", "spigot", "bukkit", "purpur"]
    elif loader_id == "purpur":
        categories = ["paper"]
        accepted = ["paper", "purpur", "spigot", "bukkit"]
    elif loader_id == "fabric":
        categories = ["fabric"]
        accepted = ["fabric"]
    elif loader_id == "neoforge":
        categories = ["neoforge"]
        accepted = ["neoforge"]
    elif loader_id == "forge":
        categories = ["forge"]
        accepted = ["forge"]
    else:
        raise UnsupportedError("This server type does not support mods or plugins.")
    return {
        "project_type": definition["mod_type"],
        # Modrinth files many Bukkit/Paper plugins under project type "mod" with Paper/Bukkit
        # loader categories, so plugin servers accept both types (the loader filter decides).
        "project_types": ["plugin", "mod"] if definition["mod_type"] == "plugin" else [definition["mod_type"]],
        "categories": categories,
        "accepted_loaders": accepted,
        "folder": definition["mod_kind"],
        "section": definition["section"],
    }
