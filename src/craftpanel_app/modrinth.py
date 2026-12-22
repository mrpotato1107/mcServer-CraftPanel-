"""Modrinth search and installation planning."""
from __future__ import annotations

import json
import re
from urllib.parse import quote, urlencode

from . import catalog
from .util import (
    ExternalServiceError,
    NotFoundError,
    UnsupportedError,
    ValidationError,
    http_json,
    safe_mod_filename,
)

MODRINTH = "https://api.modrinth.com/v2"
_REF_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _encode(value: str) -> str:
    return quote(value, safe="")


def _icon_url(value) -> str | None:
    if isinstance(value, str) and value.startswith("https://"):
        return value
    return None


def _validated_ref(value: str) -> str:
    if not isinstance(value, str) or not _REF_RE.fullmatch(value.strip()):
        raise ValidationError("That Modrinth project reference is not valid.")
    return value.strip()


# Loader names are Modrinth categories too; they are not genres, so they are left out of the genre list.
LOADER_TAGS = {
    "fabric", "forge", "neoforge", "quilt", "liteloader", "rift", "risugami", "modloader",
    "paper", "purpur", "spigot", "bukkit", "folia", "velocity", "waterfall", "bungeecord", "sponge",
    "minecraft", "datapack", "iris", "optifine", "canvas", "vanilla",
}
KINDS = ("mod", "modpack")
# Modrinth's search index values. Modrinth has no star rating in its API; "follows" (followers) is the
# closest signal for "highly rated".
SORTS = ("relevance", "downloads", "follows", "updated", "newest")


def categories(kind: str = "mod") -> list[str]:
    """Genre categories Modrinth uses for mods or modpacks (loader tags excluded), cached."""
    if kind not in KINDS:
        raise ValidationError("Choose mods or modpacks.")

    def fetch():
        data = http_json(f"{MODRINTH}/tag/category", timeout=25)
        if not isinstance(data, list):
            raise ExternalServiceError("Modrinth returned an unexpected category list.")
        return [item for item in data if isinstance(item, dict)]

    tags = catalog._cached("modrinth-categories", fetch)  # noqa: SLF001 - shared TTL cache
    names = sorted({
        str(item.get("name")) for item in tags
        if item.get("header") == "categories" and item.get("project_type") == kind
        and str(item.get("name")) not in LOADER_TAGS
    })
    return names


def search(
    version: str,
    loader_id: str,
    query: str = "",
    limit: int = 12,
    offset: int = 0,
    *,
    kind: str = "mod",
    categories: list[str] | None = None,
    server_only: bool = True,
    any_version: bool = False,
    sort: str | None = None,
) -> dict:
    """Search Modrinth for mods, plugins or modpacks that fit this server.

    - kind: "mod" (mods or plugins, depending on the loader) or "modpack".
    - categories: genre filters; any of them matches (one facet group, so they are OR'ed).
    - server_only: hide projects that do not run on a server (Modrinth's server_side == unsupported).
    - any_version: when False, only projects that support `version` are shown.
    """
    if kind not in KINDS:
        raise ValidationError("Choose mods or modpacks.")
    facets = catalog.search_facets(version, loader_id)
    try:
        limit = max(1, min(int(limit or 12), 30))
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        limit, offset = 12, 0
    query = (query or "").strip()[:120]
    if kind == "modpack":
        project_types = ["modpack"]
    else:
        project_types = facets["project_types"]
    facet_groups: list[list[str]] = [["project_type:" + item for item in project_types]]
    if not any_version:
        facet_groups.append(["versions:" + version])
    for category in facets["categories"]:
        facet_groups.append(["categories:" + category])
    genres = [c for c in (categories or []) if re.fullmatch(r"[a-z0-9-]{1,40}", str(c))]
    if genres:
        facet_groups.append(["categories:" + genre for genre in genres])
    if server_only:
        facet_groups.append(["server_side!=unsupported"])
    if sort not in SORTS:
        sort = "relevance" if query else "downloads"
    params = {
        "query": query,
        "limit": limit,
        "offset": offset,
        "facets": json.dumps(facet_groups),
        "index": sort,
    }
    data = http_json(f"{MODRINTH}/search?{urlencode(params)}", timeout=25)
    hits = []
    for hit in data.get("hits", [])[:limit]:
        if not isinstance(hit, dict) or not hit.get("project_id"):
            continue
        hits.append(
            {
                "project_id": hit.get("project_id"),
                "slug": hit.get("slug"),
                "title": hit.get("title") or hit.get("slug") or "Untitled",
                "description": hit.get("description") or "",
                "icon_url": _icon_url(hit.get("icon_url")),
                "downloads": int(hit.get("downloads") or 0),
                "categories": [str(item) for item in (hit.get("categories") or []) if str(item) not in LOADER_TAGS][:5],
                "author": hit.get("author"),
                "project_type": hit.get("project_type"),
                "server_side": hit.get("server_side") or "unknown",
                "client_side": hit.get("client_side") or "unknown",
            }
        )
    return {
        "hits": hits,
        "total_hits": int(data.get("total_hits") or len(hits)),
        "offset": offset,
        "limit": limit,
        "section": "Modpacks" if kind == "modpack" else facets["section"],
        "kind": kind,
        "sort": sort,
    }


def _project(project_ref: str) -> dict:
    ref = _validated_ref(project_ref)
    data = http_json(f"{MODRINTH}/project/{_encode(ref)}", timeout=20)
    if not isinstance(data, dict) or not data.get("id"):
        raise NotFoundError("That Modrinth project could not be found.")
    return data


def _compatible(version: dict, mc_version: str, accepted_loaders: list[str]) -> bool:
    game_versions = version.get("game_versions") or []
    loaders = version.get("loaders") or []
    return mc_version in game_versions and any(loader in accepted_loaders for loader in loaders)


def _choose_version(project_id: str, mc_version: str, loader_id: str, exact_version_id: str | None = None) -> dict:
    facets = catalog.search_facets(mc_version, loader_id)
    if exact_version_id:
        data = http_json(f"{MODRINTH}/version/{_encode(exact_version_id)}", timeout=20)
        if not isinstance(data, dict):
            raise NotFoundError("That Modrinth version could not be found.")
        if data.get("project_id") and data.get("project_id") != project_id:
            raise ValidationError("That version does not belong to the selected project.")
        if not _compatible(data, mc_version, facets["accepted_loaders"]):
            raise UnsupportedError(
                f"{data.get('name', 'That version')} is not compatible with Minecraft {mc_version} "
                f"on {catalog.LOADER_BY_ID[loader_id]['name']}."
            )
        return data
    params = {"game_versions": json.dumps([mc_version])}
    versions = http_json(
        f"{MODRINTH}/project/{_encode(project_id)}/version?{urlencode(params)}", timeout=25
    )
    if not isinstance(versions, list):
        versions = []
    compatible = [
        item
        for item in versions
        if isinstance(item, dict) and _compatible(item, mc_version, facets["accepted_loaders"])
    ]
    if not compatible:
        raise UnsupportedError(
            f"No version of this project is compatible with Minecraft {mc_version} on "
            f"{catalog.LOADER_BY_ID[loader_id]['name']}."
        )
    releases = [item for item in compatible if item.get("version_type") == "release"]
    pool = releases if releases else compatible
    pool.sort(key=lambda item: str(item.get("date_published") or ""), reverse=True)
    return pool[0]


def _pick_file(version: dict) -> dict:
    files = [item for item in (version.get("files") or []) if isinstance(item, dict)]
    if not files:
        raise UnsupportedError("That Modrinth version does not have a downloadable file.")
    chosen = next((item for item in files if item.get("primary")), files[0])
    url = chosen.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ExternalServiceError("Modrinth returned an unexpected download link.")
    return {
        "url": url,
        "filename": safe_mod_filename(str(chosen.get("filename") or "")),
        "size": int(chosen.get("size") or 0),
        "hashes": chosen.get("hashes") or {},
        "file_id": chosen.get("id"),
    }


def _side_check(project: dict, *, dependency: bool = False) -> list[str]:
    warnings: list[str] = []
    title = project.get("title") or project.get("slug") or "This project"
    if project.get("project_type") == "mod":
        server_side = (project.get("server_side") or "unknown").lower()
        client_side = (project.get("client_side") or "unknown").lower()
        if server_side == "unsupported":
            raise UnsupportedError(
                f"{title} is a client-only mod, so it cannot be installed on a server."
            )
        if client_side == "required" and server_side != "required":
            warnings.append(f"{title} must also be installed on each player's client.")
        elif server_side == "unknown":
            warnings.append(
                f"Modrinth does not say whether {title} works on a server. Test it after installing."
            )
    if dependency and project.get("project_type") in ("resourcepack", "shader", "modpack", "datapack"):
        raise UnsupportedError(f"{title} is not a mod or plugin.")
    return warnings


def _plan_item(project: dict, version: dict, loader_id: str) -> dict:
    file_info = _pick_file(version)
    return {
        "project_id": project["id"],
        "slug": project.get("slug"),
        "title": project.get("title") or project.get("slug") or "Untitled",
        "version_id": version.get("id"),
        "version_number": version.get("version_number") or version.get("name") or "unknown",
        "version_name": version.get("name") or "",
        "filename": file_info["filename"],
        "download_url": file_info["url"],
        "sha512": file_info["hashes"].get("sha512"),
        "sha1": file_info["hashes"].get("sha1"),
        "size": file_info["size"],
        "project_type": project.get("project_type"),
        "warnings": _side_check(project),
    }


def _resolve_project_version(
    project_ref: str,
    mc_version: str,
    loader_id: str,
    exact_version_id: str | None = None,
) -> tuple[dict, dict]:
    if exact_version_id and not project_ref:
        version = http_json(f"{MODRINTH}/version/{_encode(exact_version_id)}", timeout=20)
        if not isinstance(version, dict) or not version.get("project_id"):
            raise NotFoundError("That Modrinth version could not be found.")
        project = _project(version["project_id"])
    else:
        project = _project(project_ref)
        version = _choose_version(project["id"], mc_version, loader_id, exact_version_id)
    facets = catalog.search_facets(mc_version, loader_id)
    if not _compatible(version, mc_version, facets["accepted_loaders"]):
        raise UnsupportedError(
            f"{project.get('title', 'That project')} does not have a compatible version for "
            f"Minecraft {mc_version} on {catalog.LOADER_BY_ID[loader_id]['name']}."
        )
    return project, version


def build_install_plan(
    mc_version: str,
    loader_id: str,
    project_ref: str,
    *,
    version_id: str | None = None,
    include_dependencies: bool = True,
) -> dict:
    """Resolve a mod/plugin and its required dependencies into a download plan."""
    definition = catalog.LOADER_BY_ID.get(loader_id)
    if not definition or not definition["mod_type"]:
        raise UnsupportedError("This server type does not support mods or plugins.")
    facets = catalog.search_facets(mc_version, loader_id)
    project_ref = (project_ref or "").strip()
    version_id = (version_id or "").strip() or None
    if not project_ref and not version_id:
        raise ValidationError("Pick a mod or plugin to install.")

    project, version = _resolve_project_version(project_ref, mc_version, loader_id, version_id)
    project_type = project.get("project_type")
    if project_type and project_type not in facets["project_types"]:
        expected = "plugin" if facets["project_type"] == "plugin" else "mod"
        raise UnsupportedError(
            f"{project.get('title', 'That project')} is listed as a {project_type}, not a {expected}, "
            "so it cannot be installed here."
        )
    core_warnings = _side_check(project)
    core_item = _plan_item(project, version, loader_id)
    core_item["required_by_core"] = True

    items: list[dict] = [core_item]
    warnings: list[str] = list(core_warnings)
    seen_projects: set[str] = {project["id"]}
    queue: list[tuple[dict, dict]] = [(project, version)]
    cursor = 0
    while include_dependencies and cursor < len(queue) and len(items) < 24:
        parent_project, parent_version = queue[cursor]
        cursor += 1
        for dependency in parent_version.get("dependencies") or []:
            if not isinstance(dependency, dict):
                continue
            if dependency.get("dependency_type") != "required":
                continue
            dep_project_ref = dependency.get("project_id")
            dep_version_id = dependency.get("version_id")
            dep_label = dep_project_ref or dep_version_id or "unknown"
            if dep_project_ref and dep_project_ref in seen_projects:
                continue
            if not dep_project_ref and dep_version_id and dep_version_id in {i.get("version_id") for i in items}:
                continue
            if len(items) >= 24:
                warnings.append("Stopped installing optional dependencies at the 24-item safety limit.")
                break
            try:
                dep_project, dep_version = _resolve_project_version(
                    str(dep_project_ref) if dep_project_ref else "",
                    mc_version,
                    loader_id,
                    str(dep_version_id) if dep_version_id else None,
                )
                if dep_project["id"] in seen_projects:
                    continue
                _side_check(dep_project, dependency=True)
                dep_item = _plan_item(dep_project, dep_version, loader_id)
            except Exception as exc:  # noqa: BLE001 - missing dependencies are reported as warnings
                message = exc.message if hasattr(exc, "message") else str(exc)
                warnings.append(
                    f"Required dependency {dep_label} from {parent_project.get('title', 'a project')} "
                    f"could not be installed: {message}"
                )
                continue
            seen_projects.add(dep_project["id"])
            dep_item["required_by"] = parent_project.get("title")
            items.append(dep_item)
            warnings.extend(dep_item.get("warnings") or [])
            queue.append((dep_project, dep_version))

    return {"items": items, "warnings": warnings}
