"""Download and install server software into a server directory."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from . import catalog
from .util import (
    ConflictError,
    InternalError,
    UnsupportedError,
    download_file,
    find_java,
    java_install_hint,
    update_properties,
    utc_now_iso,
)


def _noop(_message: str) -> None:
    return None


def _escape_property(value) -> str:
    """Escape a value for Java .properties files (non-ASCII becomes \\uXXXX)."""
    out = []
    for char in str(value):
        code = ord(char)
        if char == "\\":
            out.append("\\\\")
        elif char in ("\n", "\r"):
            out.append(" ")
        elif 32 <= code < 127:
            out.append(char)
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04x}")
        else:
            code -= 0x10000
            out.append(f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}")
    return "".join(out)


def _write_initial_files(root: Path, spec: dict) -> None:
    root.joinpath("eula.txt").write_text(
        "# By changing the setting below to TRUE you are indicating your agreement to the "
        "Minecraft EULA (https://aka.ms/MinecraftEULA).\n"
        "# CraftPanel sets this after you confirm the EULA during setup.\n"
        "eula=true\n",
        encoding="utf-8",
    )
    update_properties(
        root / "server.properties",
        {
            "server-port": spec["port"],
            "motd": _escape_property(spec["motd"]),
            "max-players": spec["max_players"],
            "online-mode": "true" if spec["online_mode"] else "false",
            "enable-status": "true",
            "enable-query": "false",
            "enable-rcon": "false",
        },
    )
    for folder in ("logs", "backups"):
        root.joinpath(folder).mkdir(exist_ok=True)


def _write_jvm_args(root: Path, ram_mb: int) -> None:
    initial = min(ram_mb, 1024)
    root.joinpath("user_jvm_args.txt").write_text(
        "# Managed by CraftPanel. RAM can be changed from the web panel or the guided menu.\n"
        f"-Xms{initial}M\n"
        f"-Xmx{ram_mb}M\n",
        encoding="utf-8",
    )


def _tail_lines(text: str, count: int = 18) -> str:
    lines = [line.rstrip() for line in (text or "").splitlines() if line.strip()]
    return "\n".join(lines[-count:])


def _find_launch_target(root: Path) -> dict:
    run_sh = root / "run.sh"
    if run_sh.is_file():
        try:
            run_sh.chmod(run_sh.stat().st_mode | 0o111)
        except OSError:
            pass
        return {"type": "run_sh", "file": "run.sh"}
    patterns = (
        "neoforge-*-server.jar",
        "forge-*-server.jar",
        "neoforge-*-universal.jar",
        "forge-*-universal.jar",
        "neoforge-*.jar",
        "forge-*.jar",
    )
    for pattern in patterns:
        candidates = [
            path
            for path in sorted(root.glob(pattern))
            if path.is_file()
            and "installer" not in path.name.lower()
            and "shim" not in path.name.lower()
            and not path.name.endswith(("-sources.jar", "-javadoc.jar"))
        ]
        if candidates:
            target = candidates[-1]
            return {"type": "jar", "file": target.name}
    raise InternalError(
        "The mod loader installer finished, but CraftPanel could not find its launch script. "
        "Try installing a different loader version or check the installer output.",
        detail="No run.sh or launch jar was produced.",
    )


def install_server(server_dir: Path, spec: dict, log: Callable[[str], None] | None = None) -> dict:
    """Create a ready-to-start server in server_dir and return its metadata."""
    log = log or _noop
    server_dir = Path(server_dir)
    if server_dir.exists():
        raise ConflictError("That server folder already exists.")
    version = spec["version"]
    loader_id = spec["loader"]
    definition = catalog.LOADER_BY_ID.get(loader_id)
    if not definition:
        raise UnsupportedError(f"Unknown server software: {loader_id}.")

    log(f"Checking {definition['name']} for Minecraft {version}...")
    resolved = catalog.resolve_loader(version, loader_id)
    java_major = int(resolved["java_major"])
    java_override = spec.get("java_override") or None
    java = find_java(java_major, java_override)
    if not java:
        raise UnsupportedError(java_install_hint(java_major))

    server_dir.mkdir(parents=True)
    try:
        _write_initial_files(server_dir, spec)
        for folder in (definition["mod_kind"], "mods", "plugins"):
            if folder:
                server_dir.joinpath(folder).mkdir(exist_ok=True)

        launch = resolved["launch"]
        if launch == "jar":
            jar_name = resolved["jar_name"]
            log(f"Downloading {definition['name']} for Minecraft {version}...")
            download_file(
                resolved["url"],
                server_dir / jar_name,
                sha256=resolved.get("sha256"),
                sha1=resolved.get("sha1"),
                timeout=90,
            )
            log("Download complete.")
            launch_info = {"type": "jar", "file": jar_name}
        elif launch == "installer":
            installer_path = server_dir / "installer.jar"
            log(
                f"Downloading the {definition['name']} installer"
                f" ({resolved['loader_version']})..."
            )
            download_file(resolved["url"], installer_path, timeout=90, max_bytes=150 * 1024 * 1024)
            log(
                f"Installing {definition['name']} {resolved['loader_version']}. "
                "This can take a few minutes on the first run..."
            )
            command = [java["path"], "-jar", str(installer_path), "--installServer"]
            try:
                proc = subprocess.run(
                    command,
                    cwd=str(server_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    timeout=1500,
                )
            except subprocess.TimeoutExpired as exc:
                tail = _tail_lines(
                    (exc.stdout or "") if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
                    if exc.stdout
                    else ""
                )
                raise InternalError(
                    f"The {definition['name']} installer timed out after 25 minutes.",
                    detail=tail,
                ) from exc
            except OSError as exc:
                raise InternalError(
                    f"Could not start the {definition['name']} installer: {exc}"
                ) from exc
            if proc.returncode != 0:
                raise InternalError(
                    f"The {definition['name']} installer failed (exit code {proc.returncode}).",
                    detail=_tail_lines(proc.stdout),
                )
            for junk in ("installer.jar", "installer.jar.log", "installer.jar.log.lck"):
                try:
                    server_dir.joinpath(junk).unlink()
                except FileNotFoundError:
                    pass
            launch_info = _find_launch_target(server_dir)
            if launch_info["type"] == "run_sh":
                _write_jvm_args(server_dir, int(spec["ram_mb"]))
            log(f"{definition['name']} installed.")
        else:
            raise InternalError(f"Unsupported install method: {launch}")

        meta = {
            "id": spec["id"],
            "name": spec["name"],
            "version": version,
            "loader": loader_id,
            "loader_name": definition["name"],
            "loader_version": resolved["loader_version"],
            "loader_detail": None,
            "kind": definition["kind"],
            "mod_kind": definition["mod_kind"],
            "created_at": utc_now_iso(),
            "ram_mb": int(spec["ram_mb"]),
            "port": int(spec["port"]),
            "motd": spec["motd"],
            "max_players": int(spec["max_players"]),
            "online_mode": bool(spec["online_mode"]),
            "java_major": java_major,
            "java_override": java_override,
            "launch": launch_info,
            "installed_mods": [],
        }
        if loader_id == "vanilla":
            meta["loader_detail"] = f"Official server {version}"
        elif loader_id == "paper":
            channel = "stable" if resolved.get("channel") == "STABLE" else "experimental"
            meta["loader_detail"] = f"Build {resolved['loader_version']} ({channel})"
        elif loader_id == "purpur":
            meta["loader_detail"] = f"Build {resolved['loader_version']}"
        elif loader_id == "fabric":
            meta["loader_detail"] = f"Loader {resolved['loader_version']}"
        elif loader_id == "forge":
            meta["loader_detail"] = f"Forge {resolved['loader_version']}"
        elif loader_id == "neoforge":
            channel = "beta" if resolved.get("channel") == "BETA" else "stable"
            meta["loader_detail"] = f"NeoForge {resolved['loader_version']} ({channel})"
        return meta
    except BaseException:
        shutil.rmtree(server_dir, ignore_errors=True)
        raise
