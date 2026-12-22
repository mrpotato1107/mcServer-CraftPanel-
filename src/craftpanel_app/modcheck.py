"""Mod update checks, compatibility checks and fixes for a Fabric / Forge / NeoForge / Paper server.

Compatibility is checked at three levels:
1. Minecraft version: each mod's Modrinth version must list the server's Minecraft version.
2. Loader: the mod's loader must match the server, and the mod's own metadata (fabric.mod.json)
   must accept the installed loader version.
3. Other mods: every required dependency must be installed, and no installed mod may be
   marked incompatible. Dependency ids and version ranges come from Modrinth and from the jar.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

from . import catalog
from .util import (
    ConflictError,
    ExternalServiceError,
    NotFoundError,
    PanelError,
    UnsupportedError,
    ValidationError,
    download_file,
    http_json,
    http_post_json,
)

MODRINTH = "https://api.modrinth.com/v2"
NON_MOD_IDS = {"minecraft", "java", "fabricloader", "fabric", "forge", "neoforge", "mcforge", "fml"}


def required_java_major(depends) -> int | None:
    """The Java major version a Fabric mod asks for in its metadata (for example ">=25" -> 25)."""
    if not isinstance(depends, dict):
        return None
    spec = str(depends.get("java") or "")
    numbers = [int(n) for n in re.findall(r"(\d{1,2})", spec)]
    return max(numbers) if numbers else None


def _overrides(zip_path: Path) -> tuple[list[tuple[str, str, str]], dict]:
    """(source name inside the zip, destination path, kind) for every override file, in apply order."""
    found: dict[str, tuple[str, str, str]] = {}
    skipped = {"client": 0, "protected": 0, "jars": 0}
    with zipfile.ZipFile(zip_path) as archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        for prefix in OVERRIDE_PREFIXES:
            for name in names:
                if not name.startswith(prefix):
                    continue
                rel = safe_relative(name[len(prefix):])
                if _skip_reason(rel):
                    skipped["client" if _skip_reason(rel) == "client only" else "protected"] += 1
                    continue
                if prefix == "overrides/" and _top(rel) in JAR_FOLDERS and rel.endswith(".jar"):
                    skipped["jars"] += 1
                    continue
                found[rel] = (name, rel, prefix)  # server-overrides/ comes later and replaces overrides/
    ordered = sorted(found.values(), key=lambda item: item[1])
    return ordered, skipped


def _modpack_file(version: dict) -> dict:
    """The .mrpack file of a version. (Mod jars are checked by name elsewhere; this file is a .mrpack.)"""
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

        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(fetch, item): item for item in plan["files"]}
                for future in as_completed(futures):
                    item = futures[future]
                    future.result()  # re-raises the first failure (after every other download has finished)
                    done += 1
                    log(f"[{done}/{total}] {item['path']}")
            java_needed = 0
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
    meta["modpack"] = {
        "project_id": project.get("id"),
        "title": project.get("title"),
        "version_id": version.get("id"),
        "version_number": version.get("version_number"),
        "installed_at": utc_now_iso(),
        "server_files": total,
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


# ----------------------------------------------------------------- version ranges
def _parse_version(text: str) -> tuple:
    numbers = re.findall(r"\d+", str(text))
    return tuple(int(n) for n in numbers[:6]) + (0,) * max(0, 6 - len(numbers[:6]))


def _cmp(a: str, b: str) -> int:
    x, y = _parse_version(a), _parse_version(b)
    return (x > y) - (x < y)


def version_satisfies(version: str, spec: str | None) -> bool:
    """True if `version` is inside a range such as ">=0.15.0 <1.0.0" or "1.21.1 || 1.21.2" (best effort)."""
    if spec is None or str(spec).strip() in ("", "*"):
        return True
    if not version:
        return True  # unknown version: do not block on what we cannot read
    for alternative in str(spec).split("||"):
        clauses = re.findall(r"(>=|<=|==|>|<|=|~|\^)?\s*([0-9][^\s,]*)", alternative)
        if not clauses:
            continue
        ok = True
        for op, target in clauses:
            if re.search(r"[xX*]", target):
                # Wildcard such as 1.21.x: the numbers before the wildcard must match.
                prefix = []
                for part in target.split("."):
                    if not part.isdigit():
                        break
                    prefix.append(int(part))
                ok &= _parse_version(version)[:len(prefix)] == tuple(prefix)
                continue
            c = _cmp(version, target)
            if op in ("", "="):
                ok &= (c == 0) or (not op and _parse_version(version)[:len(_parse_version(target))] == _parse_version(target))
            elif op == "==":
                ok &= c == 0
            elif op == ">=":
                ok &= c >= 0
            elif op == ">":
                ok &= c > 0
            elif op == "<=":
                ok &= c <= 0
            elif op == "<":
                ok &= c < 0
            elif op == "~":
                ok &= c >= 0 and _parse_version(version)[:2] == _parse_version(target)[:2]
            elif op == "^":
                ok &= c >= 0 and _parse_version(version)[0] == _parse_version(target)[0]
        if ok:
            return True
    return False


# ----------------------------------------------------------------- jar metadata
def read_jar_metadata(path: Path) -> dict:
    """Mod id, version and dependency ranges from a mod jar (Fabric or Forge/NeoForge)."""
    info = {"mod_id": None, "version": None, "depends": {}, "loader": None, "provides": []}
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if "fabric.mod.json" in names:
                data = _load_fabric_json(archive.read("fabric.mod.json"))
                info.update(loader="fabric", mod_id=data.get("id"), version=data.get("version"))
                depends = data.get("depends") or {}
                if isinstance(depends, dict):
                    info["depends"] = {str(k): _range_text(v) for k, v in depends.items()}
                info["provides"] = [str(p) for p in data.get("provides") or [] if isinstance(p, str)]
                # Libraries can be bundled inside the jar (META-INF/jars/*.jar); they count as installed.
                info["bundled"] = _bundled_ids(archive, names)
            else:
                toml_name = next((n for n in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml") if n in names), None)
                if toml_name:
                    text = archive.read(toml_name).decode("utf-8", errors="replace")
                    info["loader"] = "neoforge" if "neoforge" in toml_name else "forge"
                    mod_id = re.search(r'modId\s*=\s*"([^"]+)"', text)
                    version = re.search(r'version\s*=\s*"([^"]+)"', text)
                    info["mod_id"] = mod_id.group(1) if mod_id else None
                    info["version"] = version.group(1) if version else None
                    for dep in re.finditer(r'\[\[dependencies\.([^\]]+)\]\](.*?)(?=\n\[|\Z)', text, re.S):
                        block = dep.group(2)
                        dep_id = re.search(r'modId\s*=\s*"([^"]+)"', block)
                        dep_range = re.search(r'versionRange\s*=\s*"([^"]+)"', block)
                        if dep_id:
                            info["depends"][dep_id.group(1)] = dep_range.group(1) if dep_range else "*"
    except (OSError, zipfile.BadZipFile, ValueError, KeyError):
        pass
    return info


def _load_fabric_json(raw: bytes) -> dict:
    """Fabric accepts some files that strict JSON rejects (for example a raw line break inside a string)."""
    text = raw.decode("utf-8", errors="replace")
    return json.loads(text, strict=False)


def _range_text(value) -> str:
    """A version requirement as text. Fabric allows a list (any of them), e.g. ["=1.21.1", "=1.21"]."""
    if isinstance(value, list):
        return " || ".join(str(item) for item in value) or "*"
    return str(value)


def _bundled_ids(archive, names) -> list[str]:
    ids: list[str] = []
    for name in names:
        if not (name.startswith("META-INF/jars/") and name.endswith(".jar")):
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as inner:
                if "fabric.mod.json" in inner.namelist():
                    data = _load_fabric_json(inner.read("fabric.mod.json"))
                    if data.get("id"):
                        ids.append(str(data["id"]))
                    ids.extend(str(p) for p in data.get("provides") or [] if isinstance(p, str))
        except (zipfile.BadZipFile, ValueError, KeyError, OSError):
            continue
    return ids


def _sha1(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _titles(project_ids: list[str]) -> dict[str, str]:
    ids = sorted({p for p in project_ids if p})
    if not ids:
        return {}
    try:
        data = http_json(f"{MODRINTH}/projects?ids={quote(json.dumps(ids))}", timeout=25)
    except PanelError:
        return {}
    return {str(item.get("id")): str(item.get("title") or item.get("slug") or item.get("id"))
            for item in data if isinstance(item, dict)}


# ----------------------------------------------------------------- the check
def _context(state, server_id: str):
    meta = state.get_server_meta(server_id)
    definition = catalog.LOADER_BY_ID.get(meta.get("loader"), {})
    folder = definition.get("mod_kind")
    if not folder:
        raise UnsupportedError("Vanilla servers do not have mods or plugins to check.")
    facets = catalog.search_facets(meta["version"], meta["loader"])
    directory = state.server_dir(server_id) / folder
    directory.mkdir(exist_ok=True)
    return meta, facets, directory


def check_mods(state, server_id: str) -> dict:
    meta, facets, directory = _context(state, server_id)
    loader_version = str(meta.get("loader_version") or "")
    mc_version = meta["version"]
    jars = sorted(p for p in directory.iterdir() if p.is_file() and p.name.endswith(".jar"))
    jars_disabled = sorted(p.name for p in directory.iterdir() if p.is_file() and p.name.endswith(".jar.disabled"))
    if not jars:
        return {"items": [], "disabled": jars_disabled, "summary": {"total": 0}, "checked_at": None}

    hashes = {jar.name: _sha1(jar) for jar in jars}
    try:
        current = http_post_json(f"{MODRINTH}/version_files", {"hashes": list(hashes.values()), "algorithm": "sha1"})
        latest = http_post_json(f"{MODRINTH}/version_files/update", {
            "hashes": list(hashes.values()), "algorithm": "sha1",
            "loaders": facets["accepted_loaders"], "game_versions": [mc_version],
        })
    except ExternalServiceError as exc:
        raise ExternalServiceError("Could not check Modrinth for updates right now. Try again in a moment.",
                                   detail=exc.detail) from exc
    project_ids = []
    for version in list(current.values()) + list(latest.values()):
        if isinstance(version, dict):
            project_ids.append(version.get("project_id"))
            project_ids.extend(d.get("project_id") for d in version.get("dependencies") or [] if isinstance(d, dict))
    titles = _titles(project_ids)

    installed_projects = {str((current.get(h) or {}).get("project_id")) for h in hashes.values() if current.get(h)}
    installed_mod_ids = set()
    metadata = {}
    for jar in jars:
        info = read_jar_metadata(jar)
        metadata[jar.name] = info
        if info.get("mod_id"):
            installed_mod_ids.add(str(info["mod_id"]))
            installed_mod_ids.update(info.get("provides") or [])
            installed_mod_ids.update(info.get("bundled") or [])

    items = []
    for jar in jars:
        digest = hashes[jar.name]
        cur = current.get(digest) if isinstance(current.get(digest), dict) else None
        new = latest.get(digest) if isinstance(latest.get(digest), dict) else None
        info = metadata[jar.name]
        item = {
            "filename": jar.name,
            "title": titles.get(str(cur.get("project_id"))) if cur else None,
            "project_id": cur.get("project_id") if cur else None,
            "current_version": cur.get("version_number") if cur else None,
            "current_version_id": cur.get("id") if cur else None,
            "latest_version": new.get("version_number") if new else None,
            "latest_version_id": new.get("id") if new else None,
            "mod_id": info.get("mod_id"),
            "mod_version": info.get("version"),
            "source": "modrinth" if cur else "custom",
            "status": "custom",
            "issues": [],
        }
        if item["title"] is None:
            item["title"] = info.get("mod_id") or jar.stem
        if cur is None:
            item["status"] = "unknown"
            item["issues"].append({"kind": "unknown_source", "fixable": False, "message":
                "This file is not on Modrinth, so CraftPanel cannot check it for updates. Check its download page."})
        elif new is None:
            item["status"] = "no_version"
            item["issues"].append({"kind": "no_compatible_version", "fixable": False, "message":
                f"No version of this mod is listed for Minecraft {mc_version} with {meta['loader_name']}. Keep the current version or wait for an update."})
        elif new.get("id") == cur.get("id"):
            item["status"] = "up_to_date"
        else:
            item["status"] = "update"

        # Dependencies of the version that would be used (the new one if updating, else the current one).
        target = new or cur or {}
        for dep in target.get("dependencies") or []:
            if not isinstance(dep, dict):
                continue
            dep_project = str(dep.get("project_id") or "")
            kind = dep.get("dependency_type")
            if kind == "required" and dep_project and dep_project not in installed_projects:
                name = titles.get(dep_project) or dep_project
                newer = bool(new and cur and new.get("id") != cur.get("id") and target is new)
                item["issues"].append({
                    "kind": "missing_dependency", "fixable": True, "fix": "install_dependency",
                    "project_id": dep_project, "title": name,
                    "message": (f"The newer version needs {name}, which is not installed. Install it to update this mod."
                                if newer else f"Needs {name}, which is not installed."),
                })
            if kind == "incompatible" and dep_project in installed_projects:
                name = titles.get(dep_project) or dep_project
                item["issues"].append({
                    "kind": "conflict", "fixable": False,
                    "message": f"Does not work together with {name}, which is installed. Remove one of them.",
                })

        # Requirements written in the mod's own metadata.
        for dep_id, dep_range in (info.get("depends") or {}).items():
            if dep_id == "fabricloader":
                if loader_version and not version_satisfies(loader_version, dep_range):
                    item["issues"].append({
                        "kind": "loader_too_old", "fixable": meta.get("loader") == "fabric", "fix": "upgrade_loader",
                        "message": f"Needs Fabric Loader {dep_range}, but the server has {loader_version}.",
                    })
            elif dep_id == "minecraft":
                if not version_satisfies(mc_version, dep_range):
                    item["issues"].append({
                        "kind": "minecraft_version", "fixable": False,
                        "message": f"Made for Minecraft {dep_range}, not {mc_version}.",
                    })
            elif dep_id == "java":
                needed = required_java_major({"java": dep_range})
                server_java = int(meta.get("java_major") or 21)
                if needed and needed > server_java:
                    from .javainstall import SUPPORTED_MAJORS

                    item["issues"].append({
                        "kind": "java_too_old", "fixable": needed in SUPPORTED_MAJORS, "fix": "upgrade_java",
                        "major": needed,
                        "message": f"Needs Java {needed}, but the server uses Java {server_java}.",
                    })
            elif dep_id not in NON_MOD_IDS and dep_id not in installed_mod_ids:
                item["issues"].append({
                    "kind": "missing_mod", "fixable": False,
                    "message": f"Needs the mod '{dep_id}' ({dep_range}), which is not installed. Install it from Mods > Find.",
                })
        items.append(item)

    summary = {
        "total": len(items),
        "updates": sum(1 for i in items if i["status"] == "update"),
        "up_to_date": sum(1 for i in items if i["status"] == "up_to_date"),
        "problems": sum(1 for i in items if i["issues"]),
        "unknown": sum(1 for i in items if i["status"] in ("unknown", "custom")),
    }
    return {"items": items, "disabled": jars_disabled, "summary": summary, "checked_at": time_now(),
            "server": {"version": mc_version, "loader": meta["loader"], "loader_version": loader_version}}


def time_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ----------------------------------------------------------------- backup
def backup_mods(state, server_id: str) -> str:
    """Zip the mods folder (enabled and disabled files) into the server's backups before any change."""
    from datetime import datetime

    _meta, _facets, directory = _context(state, server_id)
    backups = state.server_dir(server_id) / "backups"
    backups.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"mods-backup-{stamp}.zip"
    counter = 2
    while (backups / name).exists():
        name = f"mods-backup-{stamp}-{counter}.zip"
        counter += 1
    temp = backups / f".{name}.tmp"
    with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(directory.iterdir()):
            if path.is_file() and not path.is_symlink():
                archive.write(path, f"{directory.name}/{path.name}")
        meta = state.get_server_meta(server_id)
        archive.writestr("craftpanel-server.json", json.dumps({
            "version": meta["version"], "loader": meta["loader"], "loader_version": meta.get("loader_version"),
        }, indent=2))
    temp.replace(backups / name)
    return name


# ----------------------------------------------------------------- update & fix
def update_mods(state, server_id: str, filenames: list[str] | None = None) -> dict:
    state._require_stopped(server_id, "updating")  # noqa: SLF001 - same rule as the other mod actions
    report = check_mods(state, server_id)
    wanted = set(filenames) if filenames else None
    candidates = [i for i in report["items"] if i["status"] == "update" and not i["issues"]
                  and (wanted is None or i["filename"] in wanted)]
    skipped = []
    for item in report["items"]:
        if wanted is not None and item["filename"] not in wanted:
            continue
        if item["status"] != "update" or item["issues"]:
            reason = item["issues"][0]["message"] if item["issues"] else "Already up to date."
            skipped.append({"filename": item["filename"], "reason": reason})
    if not candidates:
        return {"backup": None, "updated": [], "skipped": skipped, "errors": [], "mods": state.list_mods(server_id)}
    backup = backup_mods(state, server_id)
    updated, errors = [], []
    for item in candidates:
        try:
            old = item["filename"]
            result = state.install_mod(server_id, item["project_id"], version_id=item["latest_version_id"],
                                       include_dependencies=False)
            new_names = [entry["filename"] for entry in result["installed"]]
            if old not in new_names:
                folder = catalog.LOADER_BY_ID[state.get_server_meta(server_id)["loader"]]["mod_kind"]
                old_path = state.server_dir(server_id) / folder / old
                if old_path.is_file():
                    old_path.unlink()
            updated.append({"filename": old, "to": ", ".join(new_names), "version": item["latest_version"]})
        except PanelError as exc:
            errors.append({"filename": item["filename"], "error": exc.message})
    return {"backup": backup, "updated": updated, "skipped": skipped, "errors": errors,
            "mods": state.list_mods(server_id)}


def fix_mod(state, server_id: str, kind: str, project_id: str | None = None, filename: str | None = None,
            payload_major=None) -> dict:
    state._require_stopped(server_id, "fixing")  # noqa: SLF001
    meta = state.get_server_meta(server_id)
    if kind == "install_dependency":
        if not project_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(project_id)):
            raise ValidationError("Choose the dependency to install.")
        backup = backup_mods(state, server_id)
        result = state.install_mod(server_id, str(project_id), include_dependencies=True)
        return {"backup": backup, "installed": [i["title"] for i in result["installed"]],
                "warnings": result["warnings"], "mods": result["mods"]}
    if kind == "upgrade_java":
        from .javainstall import SUPPORTED_MAJORS

        try:
            major = int(payload_major)
        except (TypeError, ValueError):
            raise ValidationError("Choose the Java version to use.") from None
        if major not in SUPPORTED_MAJORS:
            raise UnsupportedError(f"CraftPanel can install Java {' or '.join(map(str, SUPPORTED_MAJORS))} only.")
        current = int(meta.get("java_major") or 21)
        if major <= current:
            return {"backup": None, "java_major": current, "message": f"The server already uses Java {current} or newer."}
        from .util import find_java

        if not find_java(major):
            state.java.install(major)
        meta["java_major"] = major
        state.save_server(meta)
        return {"backup": None, "java_major": major, "message": f"The server now uses Java {major}."}
    if kind == "upgrade_loader":
        if meta.get("loader") != "fabric":
            raise UnsupportedError("Automatic loader upgrades are only available for Fabric servers. "
                                   "For Forge or NeoForge, create a new server with the newer loader.")
        launch = meta.get("launch") or {}
        if launch.get("type") != "jar" or not launch.get("file"):
            raise UnsupportedError("This server's launch file is not a simple jar, so it cannot be upgraded in place.")
        resolved = catalog.resolve_loader(meta["version"], "fabric")
        if str(resolved["loader_version"]) == str(meta.get("loader_version")):
            return {"backup": None, "loader_version": resolved["loader_version"], "warnings": [],
                    "message": "The Fabric loader is already the latest version."}
        backup = backup_mods(state, server_id)
        target = state.server_dir(server_id) / launch["file"]
        with tempfile.TemporaryDirectory(prefix="craftpanel-loader-") as tmp:
            new_jar = Path(tmp) / "server.jar"
            download_file(resolved["url"], new_jar, timeout=180, max_bytes=120 * 1024 * 1024)
            if target.exists():
                target.replace(target.with_name(target.name + ".previous"))
            new_jar.replace(target)
        meta = state.get_server_meta(server_id)
        meta["loader_version"] = resolved["loader_version"]
        meta["loader_detail"] = f"Loader {resolved['loader_version']}"
        state.save_server(meta)
        return {"backup": backup, "loader_version": resolved["loader_version"], "warnings": []}
    raise ValidationError("Unknown fix.")
