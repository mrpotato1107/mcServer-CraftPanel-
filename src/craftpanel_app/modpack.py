"""Install a Modrinth modpack (.mrpack) on a server, keeping only what a server needs.

A .mrpack is a zip with `modrinth.index.json`. Every file in the index says where each side needs it:
`env.server` is "required", "optional" or "unsupported". Files that are "unsupported" on the server are
client-only and are skipped. The zip's `overrides/` folder holds configuration and extra content for the
game; `server-overrides/` holds server-only content and wins over `overrides/`. Client-only items (options,
shader and resource packs, saves, screenshots) are skipped, and so are files that would replace the server's
own files (server.properties, eula.txt, the access lists and the server jar).
"""
from __future__ import annotations

import json
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath

from . import catalog, modrinth
from .modcheck import read_jar_metadata, required_java_major
from .util import (
    ExternalServiceError,
    PanelError,
    UnsupportedError,
    ValidationError,
    download_file,
    http_post_json,
    human_size,
    utc_now_iso,
)

INDEX_NAME = "modrinth.index.json"
OVERRIDE_PREFIXES = ("overrides/", "server-overrides/")
TRUSTED_HOSTS = ("https://cdn.modrinth.com/", "https://cdn-raw.modrinth.com/", "https://github.com/", "https://raw.githubusercontent.com/")

# Client-only items. These are never installed on a server, even inside overrides.
CLIENT_ONLY = {
    "options.txt", "optionsof.txt", "optionsshaders.txt", "servers.dat", "realms_persistence.json",
    "shaderpacks", "resourcepacks", "screenshots", "saves", "logs", "crash-reports", "config-backup",
    "fabric-client-only", "emotes",
}
# Files that belong to the server itself. A pack never replaces them.
PROTECTED = {
    "server.properties", "eula.txt", "ops.json", "whitelist.json", "banned-players.json", "banned-ips.json",
    "usercache.json", "server.jar", "user_jvm_args.txt", "craftpanel-server.json",
}
# Overrides may not bring mod or plugin jars: their side is unknown there, so only the index decides.
JAR_FOLDERS = ("mods", "plugins")


def safe_relative(path: str) -> str:
    """A relative, normalised path inside the server folder (raises for anything unsafe)."""
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
        raise ValidationError("The modpack contains a file with an unsafe name.")
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part in ("..", "") for part in pure.parts) or not pure.parts:
        raise ValidationError("The modpack contains a file with an unsafe path.")
    return str(pure)


def _top(rel: str) -> str:
    return PurePosixPath(rel).parts[0]


def _skip_reason(rel: str) -> str | None:
    top = _top(rel)
    if top in CLIENT_ONLY:
        return "client only"
    if top in PROTECTED and len(PurePosixPath(rel).parts) == 1:
        return "server file"
    return None


def plan_index(index: dict, mc_version: str) -> dict:
    """Decide which index files the server installs. Pure function: no network, no disk writes."""
    if not isinstance(index, dict) or not isinstance(index.get("files"), list):
        raise ExternalServiceError("The modpack file is not in the format CraftPanel understands.")
    deps = index.get("dependencies") or {}
    if isinstance(deps, dict) and deps.get("minecraft") and str(deps["minecraft"]) != mc_version:
        raise UnsupportedError(f"This modpack is for Minecraft {deps['minecraft']}, not {mc_version}.")
    install, skipped = [], {"client": 0, "protected": 0, "unsafe": 0}
    not_installed: list[dict] = []
    for entry in index["files"]:
        if not isinstance(entry, dict):
            continue
        try:
            rel = safe_relative(str(entry.get("path", "")))
        except ValidationError:
            skipped["unsafe"] += 1
            continue
        env = entry.get("env") or {}
        urls = [u for u in (entry.get("downloads") or []) if isinstance(u, str) and u.startswith(TRUSTED_HOSTS)]
        hashes = entry.get("hashes") or {}
        item = {
            "path": rel,
            "url": urls[0] if urls else None,
            "sha512": hashes.get("sha512"),
            "sha1": hashes.get("sha1"),
            "size": int(entry.get("fileSize") or 0),
            "side": str(env.get("server", "required")).lower(),
        }
        if str(env.get("server", "required")).lower() == "unsupported":
            skipped["client"] += 1
            not_installed.append(item)
            continue
        reason = _skip_reason(rel)
        if reason:
            skipped["client" if reason == "client only" else "protected"] += 1
            continue
        if not urls:
            skipped["unsafe"] += 1
            continue
        install.append(item)
    return {"files": install, "skipped": skipped, "not_installed": not_installed,
            "dependencies": deps if isinstance(deps, dict) else {}}


def _hash_versions(sha1_list: list[str]) -> dict[str, dict]:
    """Modrinth version info for each SHA-1 (files Modrinth does not know are left out)."""
    found: dict[str, dict] = {}
    unique = sorted({h for h in sha1_list if h})
    for start in range(0, len(unique), 200):
        data = http_post_json(f"{modrinth.MODRINTH}/version_files",
                              {"hashes": unique[start:start + 200], "algorithm": "sha1"})
        for key, value in (data or {}).items():
            if isinstance(value, dict):
                found[key] = value
    return found


def complete_dependencies(plan: dict, mc_version: str, loader_id: str, log=None) -> dict:
    """Add the required dependencies of the server files: from the pack when it has them, else from Modrinth.

    The pack marks some libraries as client-only even though a server mod needs them; following the
    required dependencies on Modrinth fixes that. Changes `plan["files"]` in place.
    """
    log = log or (lambda _m: None)
    candidates = plan["files"] + plan.get("not_installed", [])
    versions = _hash_versions([c.get("sha1") for c in candidates])
    by_project = {}
    for item in plan.get("not_installed", []):
        version = versions.get(item.get("sha1") or "")
        if version and version.get("project_id") and item.get("url"):
            by_project.setdefault(version["project_id"], item)
    server_projects: set[str] = set()
    queue: list[dict] = []
    for item in plan["files"]:
        version = versions.get(item.get("sha1") or "")
        if version:
            server_projects.add(version.get("project_id"))
            queue.append(version)
    added, notes = [], []
    added_projects: set[str] = set()
    folder = catalog.LOADER_BY_ID[loader_id]["mod_kind"] or "mods"
    while queue and len(added) < 40:
        version = queue.pop(0)
        for dep in version.get("dependencies") or []:
            if not isinstance(dep, dict) or dep.get("dependency_type") != "required" or not dep.get("project_id"):
                continue
            project_id = dep["project_id"]
            if project_id in server_projects:
                continue
            server_projects.add(project_id)
            if project_id in by_project:
                item = by_project.pop(project_id)
                added_projects.add(project_id)
                plan["files"].append(dict(item, reason="needed by another server mod"))
                added.append({"path": item["path"], "source": "modpack"})
                dep_version = versions.get(item.get("sha1") or "")
                if dep_version:
                    queue.append(dep_version)
                continue
            try:
                project, dep_version = modrinth._resolve_project_version(project_id, mc_version, loader_id)  # noqa: SLF001
                if project.get("server_side") == "unsupported":
                    notes.append(f"{project.get('title', project_id)} is needed but is client-only; it was not installed.")
                    continue
                file_info = modrinth._pick_file(dep_version)  # noqa: SLF001
                path = f"{folder}/{file_info['filename']}"
                plan["files"].append({"path": path, "url": file_info["url"],
                                      "sha512": file_info["hashes"].get("sha512"),
                                      "sha1": file_info["hashes"].get("sha1"), "size": file_info["size"],
                                      "side": "required", "reason": "needed by another server mod"})
                added.append({"path": path, "source": "modrinth"})
                added_projects.add(project_id)
                queue.append(dep_version)
                log(f"Adding {project.get('title', project_id)} from Modrinth (a required dependency).")
            except PanelError as exc:
                notes.append(f"A required dependency ({project_id}) could not be added: {exc.message}")
    # Every Modrinth project whose file is in the pack (used to avoid installing the same mod twice).
    projects = {versions[item["sha1"]].get("project_id") for item in plan["files"]
                if item.get("sha1") in versions and versions[item["sha1"]].get("project_id")}
    projects |= added_projects
    return {"added": added, "notes": notes, "projects": sorted(p for p in projects if p)}


def _overrides(zip_path: Path) -> tuple[list[tuple[str, str, str]], dict]:
    """(source name inside the zip, destination path, folder) for every override file, in apply order."""
    found: dict[str, tuple[str, str, str]] = {}
    skipped = {"client": 0, "protected": 0, "jars": 0}
    with zipfile.ZipFile(zip_path) as archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        for prefix in OVERRIDE_PREFIXES:
            for name in names:
                if not name.startswith(prefix):
                    continue
                rel = safe_relative(name[len(prefix):])
                reason = _skip_reason(rel)
                if reason:
                    skipped["client" if reason == "client only" else "protected"] += 1
                    continue
                if prefix == "overrides/" and _top(rel) in JAR_FOLDERS and rel.endswith(".jar"):
                    skipped["jars"] += 1
                    continue
                found[rel] = (name, rel, prefix)  # server-overrides/ comes later and replaces overrides/
    ordered = sorted(found.values(), key=lambda item: item[1])
    return ordered, skipped


def _modpack_file(version: dict) -> dict:
    """The .mrpack file of a version (its name is not a .jar, so the mod-file picker is not used)."""
    files = [item for item in (version.get("files") or []) if isinstance(item, dict)]
    if not files:
        raise UnsupportedError("That modpack version does not have a downloadable file.")
    chosen = next((item for item in files if item.get("primary")), files[0])
    url = chosen.get("url")
    if not isinstance(url, str) or not url.startswith("https://cdn.modrinth.com/"):
        raise ExternalServiceError("Modrinth returned an unexpected modpack download link.")
    return {"url": url, "size": int(chosen.get("size") or 0), "hashes": chosen.get("hashes") or {}}


def install_modpack(state, server_id: str, project_ref: str | None, version_id: str | None = None,
                    log=None) -> dict:
    """Resolve, download and install a modpack. Returns a summary for the UI."""
    log = log or (lambda _m: None)
    meta = state.get_server_meta(server_id)
    definition = catalog.LOADER_BY_ID.get(meta["loader"], {})
    if not definition.get("mod_type"):
        raise UnsupportedError("Vanilla servers cannot use modpacks. Create a Fabric, NeoForge, Forge or Paper server.")
    state._require_stopped(server_id, "installing a modpack in")  # noqa: SLF001
    project, version = modrinth._resolve_project_version(  # noqa: SLF001 - same compatibility rules as mods
        project_ref or "", meta["version"], meta["loader"], version_id
    )
    if project.get("project_type") != "modpack":
        raise UnsupportedError(f"{project.get('title', 'That project')} is not a modpack.")
    file_info = _modpack_file(version)
    log(f"Downloading the modpack {project.get('title')} {version.get('version_number', '')} "
        f"({human_size(file_info['size'])})...")
    server_dir = state.server_dir(server_id)
    with tempfile.TemporaryDirectory(prefix="craftpanel-modpack-") as tmp:
        pack_path = Path(tmp) / "pack.mrpack"
        download_file(file_info["url"], pack_path, sha512=file_info["hashes"].get("sha512"),
                      sha1=file_info["hashes"].get("sha1"), timeout=900, max_bytes=2 * 1024 ** 3)
        try:
            with zipfile.ZipFile(pack_path) as archive:
                index = json.loads(archive.read(INDEX_NAME).decode("utf-8"))
        except (KeyError, zipfile.BadZipFile, ValueError) as exc:
            raise ExternalServiceError("The downloaded modpack is damaged or not a .mrpack file.", detail=str(exc)) from exc
        plan = plan_index(index, meta["version"])
        overrides, override_skips = _overrides(pack_path)
        log("Checking the required dependencies of the server mods...")
        dependency_result = complete_dependencies(plan, meta["version"], meta["loader"], log=log)

        warnings: list[str] = list(dependency_result["notes"])
        needed = (plan["dependencies"] or {}).get("fabric-loader")
        if needed and meta["loader"] == "fabric" and meta.get("loader_version"):
            from .modcheck import version_satisfies

            if not version_satisfies(str(meta["loader_version"]), f">={needed}"):
                warnings.append(
                    f"The modpack needs Fabric Loader {needed} or newer; this server has {meta['loader_version']}. "
                    "Use Mods > Mod updates > Upgrade loader before starting it."
                )

        backup = None
        mods_folder = server_dir / (definition.get("mod_kind") or "mods")
        if mods_folder.is_dir() and any(mods_folder.iterdir()):
            from .modcheck import backup_mods

            backup = backup_mods(state, server_id)
            log(f"Backed up the existing mods to {backup}.")

        total = len(plan["files"])
        log(f"Installing {total} server file(s) from the modpack...")
        if dependency_result["added"]:
            log(f"Added {len(dependency_result['added'])} dependency file(s) the server mods need.")
        created: list[Path] = []
        done = 0

        def fetch(item: dict) -> Path:
            target = server_dir / item["path"]
            created.append(target)  # recorded before the download, so a failure removes every attempt
            target.parent.mkdir(parents=True, exist_ok=True)
            download_file(item["url"], target, sha512=item.get("sha512"), sha1=item.get("sha1"),
                          timeout=600, max_bytes=max(item.get("size") or 0, 1) * 4 + 16 * 1024 * 1024)
            return target

        java_needed = 0
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(fetch, item): item for item in plan["files"]}
                for future in as_completed(futures):
                    item = futures[future]
                    future.result()  # re-raises the first failure (after every other download has finished)
                    done += 1
                    log(f"[{done}/{total}] {item['path']}")
            for item in plan["files"]:
                if item["path"].endswith(".jar"):
                    depends = read_jar_metadata(server_dir / item["path"]).get("depends")
                    java_needed = max(java_needed, required_java_major(depends) or 0)
            if overrides:
                log(f"Applying configuration files ({len(overrides)})...")
            with zipfile.ZipFile(pack_path) as archive:
                for source, rel, _prefix in overrides:
                    target = server_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(source) as src, target.open("wb") as out:
                        out.write(src.read())
        except Exception:
            for path in created:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            raise

    meta = state.get_server_meta(server_id)
    current_java = int(meta.get("java_major") or 21)
    if java_needed > current_java:
        from .javainstall import SUPPORTED_MAJORS
        from .util import find_java

        if java_needed not in SUPPORTED_MAJORS:
            warnings.append(f"The mods need Java {java_needed}, which CraftPanel cannot install. Install it and set the Java path in Settings.")
        else:
            if not find_java(java_needed):
                log(f"The mods need Java {java_needed}. Downloading it (about 200 MB, once)...")
                state.java.install(java_needed, log=log)
            meta["java_major"] = java_needed
            warnings.append(f"The mods need Java {java_needed}, so the server now uses Java {java_needed}.")
    # A mod the user had installed separately, and that the pack now includes, is replaced by the pack's copy.
    pack_paths = {item["path"] for item in plan["files"]}
    pack_projects = set(dependency_result["projects"])
    kept = []
    for entry in list(meta.get("installed_mods") or []):
        if isinstance(entry, dict) and entry.get("project_id") in pack_projects:
            old = f"{definition.get('mod_kind') or 'mods'}/{entry.get('filename')}"
            if old not in pack_paths and entry.get("filename"):
                for name in (entry["filename"], f"{entry['filename']}.disabled"):
                    try:
                        (server_dir / definition.get("mod_kind", "mods") / name).unlink()
                    except FileNotFoundError:
                        pass
            continue
        kept.append(entry)
    meta["installed_mods"] = kept
    meta["modpack"] = {
        "project_id": project.get("id"),
        "title": project.get("title"),
        "version_id": version.get("id"),
        "version_number": version.get("version_number"),
        "installed_at": utc_now_iso(),
        "server_files": total,
        "project_ids": sorted(pack_projects),
    }
    state.save_server(meta)
    summary = {
        "title": project.get("title"),
        "version_number": version.get("version_number"),
        "server_files": total,
        "dependencies_added": dependency_result["added"],
        "java_major": meta.get("java_major"),
        "skipped": {**plan["skipped"], **override_skips},
        "overrides": len(overrides),
        "backup": backup,
        "warnings": warnings,
    }
    log(f"Modpack installed: {total} mod/plugin file(s), {len(overrides)} config file(s).")
    return summary
