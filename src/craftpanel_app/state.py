"""Application state: servers on disk, live processes, mods, backups and config."""
from __future__ import annotations

import ipaddress
import os
import re
import secrets
import shutil
import threading
import time
import traceback
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import __version__, catalog, modrinth
from .access import AccessManager
from .auth import PanelAuth
from .remote import RemoteAccess
from .installer import _escape_property, install_server
from .server_proc import ServerRuntime
from .tunnel import TunnelManager
from . import gamerules as gamerules_mod
from .util import (
    utc_now_iso,
    ConflictError,
    InternalError,
    NGROK_TOKEN_URL,
    EULA_URL,
    NotFoundError,
    PanelError,
    UnsupportedError,
    ValidationError,
    atomic_write_json,
    http_json,
    atomic_write_text,
    default_ram_mb,
    download_file,
    find_available_port,
    find_java,
    human_size,
    is_safe_plain_filename,
    java_install_hint,
    java_status,
    max_ram_slider_mb,
    lan_ip as _lan_ip,
    port_is_available,
    read_json_file,
    safe_mod_filename,
    slugify,
    total_memory_mb,
    unique_id,
    update_properties,
    utc_now_iso,
    validate_jar,
    validate_port,
)

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
_RUNTIME_KEYS = {"ram_mb", "port", "max_players", "online_mode", "java_override"}


def _noop(_message: str) -> None:
    return None


def _error_message(exc: Exception) -> str:
    return exc.message if hasattr(exc, "message") else str(exc)


def _clean_single_line(value, *, name: str, max_len: int, default: str | None = None) -> str:
    if value is None:
        if default is not None:
            return default
        raise ValidationError(f"{name} is required.")
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be text.")
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    if not cleaned and default is not None:
        return default
    if not cleaned:
        raise ValidationError(f"{name} cannot be empty.")
    if len(cleaned) > max_len:
        raise ValidationError(f"{name} is too long (maximum {max_len} characters).")
    return cleaned


def _validate_int(value, *, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{name} must be a number.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{name} must be a number.") from None
    if number < minimum or number > maximum:
        raise ValidationError(f"{name} must be between {minimum} and {maximum}.")
    return number


class AppState:
    def __init__(self, data_dir: str | os.PathLike | None = None):
        env_dir = os.environ.get("CRAFTPANEL_HOME")
        chosen = data_dir or env_dir or (Path.home() / ".craftpanel")
        self.data_dir = Path(chosen).expanduser().resolve()
        self.servers_dir = self.data_dir / "servers"
        self.bin_dir = self.data_dir / "bin"
        self.tmp_dir = self.data_dir / "tmp"
        for folder in (self.data_dir, self.servers_dir, self.bin_dir, self.tmp_dir):
            folder.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        self._config_lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._lock = threading.RLock()
        self._pending_ids: set[str] = set()
        self._jobs: dict[str, dict] = {}
        self._jobs_lock = threading.Lock()
        self.config_path = self.data_dir / "config.json"
        loaded = read_json_file(self.config_path, {})
        self.config = {"ngrok_token": ""}
        if isinstance(loaded, dict):
            if isinstance(loaded.get("ngrok_token"), str):
                self.config["ngrok_token"] = loaded["ngrok_token"]
        if not self.config_path.exists():
            self.save_config()
        self._servers: dict[str, dict] = {}
        self._runtimes: dict[str, ServerRuntime] = {}
        self._load_servers()
        self.tunnels = TunnelManager(self)
        from . import util as _util
        from .javainstall import JavaInstaller

        self.java = JavaInstaller(self.data_dir)
        if self.java.java_dir not in _util.EXTRA_JAVA_DIRS:
            _util.EXTRA_JAVA_DIRS.append(self.java.java_dir)
        self.access = AccessManager(self)
        self.auth = PanelAuth(self)
        self.remote = RemoteAccess(self)
        self._clean_tmp()

    # ------------------------------------------------------------------ storage
    def _clean_tmp(self) -> None:
        try:
            for path in self.tmp_dir.iterdir():
                if path.is_file() and time.time() - path.stat().st_mtime > 3600:
                    path.unlink(missing_ok=True)
        except OSError:
            pass

    def _load_servers(self) -> None:
        if not self.servers_dir.is_dir():
            return
        for child in sorted(self.servers_dir.iterdir()):
            if not child.is_dir():
                continue
            meta = read_json_file(child / "server.json")
            if not isinstance(meta, dict) or not meta.get("id") or not meta.get("loader"):
                continue
            if meta["id"] != child.name:
                continue
            meta.setdefault("installed_mods", [])
            meta.setdefault("online_mode", True)
            self._servers[child.name] = meta

    def save_config(self) -> None:
        with self._config_lock:
            atomic_write_json(self.config_path, self.config, mode=0o600)

    def save_server(self, meta: dict) -> None:
        with self._save_lock:
            server_dir = self.servers_dir / meta["id"]
            atomic_write_json(server_dir / "server.json", meta)
        with self._lock:
            self._servers[meta["id"]] = meta
            runtime = self._runtimes.get(meta["id"])
        if runtime is not None:
            runtime.update_meta(meta)

    def server_dir(self, server_id: str) -> Path:
        with self._lock:
            if server_id not in self._servers:
                raise NotFoundError("That server no longer exists.")
        return self.servers_dir / server_id

    def get_server_meta(self, server_id: str) -> dict:
        with self._lock:
            meta = self._servers.get(server_id)
            if meta is None:
                raise NotFoundError("That server could not be found. It may have been deleted.")
            return dict(meta)

    def runtime(self, server_id: str) -> ServerRuntime:
        with self._lock:
            if server_id not in self._servers:
                raise NotFoundError("That server could not be found. It may have been deleted.")
            runtime = self._runtimes.get(server_id)
            if runtime is None:
                runtime = ServerRuntime(self, self._servers[server_id])
                runtime.on_crash = lambda text, sid=server_id: self._auto_recover(sid, text)
                self._runtimes[server_id] = runtime
            return runtime

    def _managed_ports(self, exclude: str | None = None) -> set[int]:
        with self._lock:
            return {
                int(meta["port"])
                for server_id, meta in self._servers.items()
                if server_id != exclude and meta.get("port") is not None
            }

    def _content_count(self, meta: dict) -> int:
        folder = meta.get("mod_kind")
        if not folder:
            return 0
        directory = self.servers_dir / meta["id"] / folder
        try:
            return sum(
                1
                for entry in os.scandir(directory)
                if entry.is_file() and (entry.name.endswith(".jar") or entry.name.endswith(".jar.disabled"))
            )
        except OSError:
            return 0

    def decorate_server(self, meta: dict) -> dict:
        server_id = meta["id"]
        runtime = self.runtime(server_id)
        status = runtime.status()
        definition = catalog.LOADER_BY_ID.get(meta.get("loader"), {})
        lan = _lan_ip()
        return {
            "id": server_id,
            "name": meta.get("name") or server_id,
            "version": meta.get("version"),
            "loader": meta.get("loader"),
            "loader_name": meta.get("loader_name") or definition.get("name") or meta.get("loader"),
            "loader_version": meta.get("loader_version"),
            "loader_detail": meta.get("loader_detail"),
            "kind": meta.get("kind") or definition.get("kind"),
            "mod_kind": meta.get("mod_kind"),
            "section": definition.get("section") or ("Plugins" if meta.get("mod_kind") == "plugins" else "Mods"),
            "ram_mb": meta.get("ram_mb"),
            "port": meta.get("port"),
            "motd": meta.get("motd"),
            "max_players": meta.get("max_players"),
            "online_mode": meta.get("online_mode", True),
            "java_major": meta.get("java_major"),
            "java_override": meta.get("java_override"),
            "created_at": meta.get("created_at"),
            "server_dir": str(self.servers_dir / server_id),
            "local_address": f"localhost:{meta.get('port')}",
            "lan_address": f"{lan}:{meta.get('port')}" if lan else None,
            "content_count": self._content_count(meta),
            "status": status["state"],
            "running": status["running"],
            "restarting": status["restarting"],
            "players": status["players"],
            "pid": status["pid"],
            "uptime_seconds": status["uptime_seconds"],
            "exit_code": status["exit_code"],
            "last_error": status["last_error"],
            "java_path": status["java_path"],
            "modpack": meta.get("modpack"),
            "auto_repairs": (meta.get("auto_repairs") or [])[-10:],
            "tunnel": self.tunnels.get_status(server_id),
        }

    def list_servers(self) -> list[dict]:
        with self._lock:
            metas = list(self._servers.values())
        metas.sort(key=lambda item: (str(item.get("created_at") or ""), item["id"]))
        return [self.decorate_server(meta) for meta in metas]

    def get_server(self, server_id: str) -> dict:
        return self.decorate_server(self.get_server_meta(server_id))

    def bootstrap(self) -> dict:
        total = total_memory_mb()
        avoid = self._managed_ports()
        try:
            default_port = find_available_port(25565, avoid)
        except PanelError:
            default_port = 25565
        return {
            "version": __version__,
            "data_dir": str(self.data_dir),
            "total_memory_mb": total,
            "default_ram_mb": default_ram_mb(total),
            "max_ram_mb": max_ram_slider_mb(total),
            "default_port": default_port,
            "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
            "java": [
                {"major": item["major"], "path": item["path"], "version": item["version"]}
                for item in self._available_javas()
            ],
            "ngrok": {
                "installed": self.tunnels.is_installed(),
                "configured": self.tunnels.has_token(),
                "token_url": NGROK_TOKEN_URL,
            },
            "eula_url": EULA_URL,
            "lan_url": self._lan_url(),
            "servers": self.list_servers(),
        }

    def _lan_url(self) -> str | None:
        from .util import lan_ip

        address = lan_ip()
        port = self.remote.panel_port
        return f"http://{address}:{port}" if address and port else None

    @staticmethod
    def _available_javas() -> list[dict]:
        from .util import available_javas

        return available_javas()

    def free_port(self, start: int = 25565) -> dict:
        try:
            preferred = int(start)
        except (TypeError, ValueError):
            preferred = 25565
        if not (1024 <= preferred <= 65535):
            preferred = 25565
        port = find_available_port(preferred, self._managed_ports())
        return {"port": port}

    def java_for_version(self, version: str, override: str | None = None) -> dict:
        major = catalog.required_java_major(version)
        return java_status(major, override)

    # ------------------------------------------------------------ create + edit
    def create_server(self, payload: dict, log: Callable[[str], None] | None = None) -> dict:
        log = log or _noop
        if not isinstance(payload, dict):
            raise ValidationError("Server details are missing.")
        name = _clean_single_line(payload.get("name"), name="Server name", max_len=48, default="My Minecraft Server")
        version = str(payload.get("version") or "").strip()
        if not version:
            raise ValidationError("Choose a Minecraft version.")
        versions = catalog.get_versions()
        if version not in versions["releases"]:
            raise UnsupportedError(
                f"Minecraft {version} is not in Mojang's release list. Choose a release version."
            )
        loader = str(payload.get("loader") or "").strip().lower()
        if loader not in catalog.LOADER_BY_ID:
            raise ValidationError("Choose Vanilla, Paper, Purpur, Fabric, NeoForge or Forge.")
        try:
            resolved = catalog.resolve_loader(version, loader)
        except UnsupportedError as exc:
            raise UnsupportedError(
                f"{catalog.LOADER_BY_ID[loader]['name']} is not available for Minecraft {version}."
            ) from exc

        total = total_memory_mb()
        ram_raw = payload.get("ram_mb", default_ram_mb(total))
        ram_mb = _validate_int(ram_raw, name="RAM", minimum=512, maximum=max(512, total))
        port = validate_port(payload.get("port", 25565))
        game_rules = gamerules_mod.normalize(payload.get("gamerules"))
        motd = _clean_single_line(payload.get("motd"), name="MOTD", max_len=120, default="A Minecraft Server")
        max_players = _validate_int(payload.get("max_players", 20), name="Max players", minimum=1, maximum=10000)
        online_mode_raw = payload.get("online_mode", True)
        if not isinstance(online_mode_raw, bool):
            raise ValidationError("Online mode must be true or false.")
        online_mode = online_mode_raw

        java_major = int(resolved["java_major"])
        java_override = payload.get("java_override")
        if isinstance(java_override, str):
            java_override = java_override.strip() or None
        else:
            java_override = None
        if java_override:
            java = find_java(java_major, java_override)
            if not java:
                raise UnsupportedError(java_install_hint(java_major))
            java_override = java["path"]
        else:
            if not find_java(java_major):
                raise UnsupportedError(java_install_hint(java_major))

        with self._lock:
            for other in self._servers.values():
                if int(other.get("port", -1)) == port:
                    raise ConflictError(
                        f"Port {port} is already assigned to {other.get('name', other['id'])}. "
                        "Pick another port."
                    )
            server_id = unique_id(slugify(name), set(self._servers) | self._pending_ids)
            self._pending_ids.add(server_id)
        if not port_is_available(port):
            with self._lock:
                self._pending_ids.discard(server_id)
            raise ConflictError(
                f"Port {port} is already in use by another program. Pick another port."
            )
        server_dir = self.servers_dir / server_id
        spec = {
            "id": server_id,
            "name": name,
            "version": version,
            "loader": loader,
            "ram_mb": ram_mb,
            "port": port,
            "motd": motd,
            "max_players": max_players,
            "online_mode": online_mode,
            "java_override": java_override,
        }
        try:
            meta = install_server(server_dir, spec, log=log)
            meta["gamerules_pending"] = game_rules
            # Server properties chosen in the wizard (only the keys this Minecraft version has).
            from . import properties as props

            # Written in full: the installer's first file does not have every key, and Minecraft ignores
            # keys its version does not know, so the choices always reach the server.
            props.write(server_dir, props.normalize(payload.get("properties")))
            atomic_write_json(server_dir / "server.json", meta)
        except BaseException:
            if server_id not in self._servers:
                shutil.rmtree(server_dir, ignore_errors=True)
            raise
        finally:
            with self._lock:
                self._pending_ids.discard(server_id)
        with self._lock:
            self._servers[server_id] = meta
        return self.get_server(server_id)

    # ------------------------------------------------------------------- jobs
    # Long operations (installing Forge/NeoForge can take minutes) run in a background
    # thread so the browser never waits on one slow HTTP request.
    _MAX_FINISHED_JOBS = 20

    def _job_log(self, job: dict, message: str) -> None:
        with self._jobs_lock:
            job["seq"] += 1
            job["lines"].append({"seq": job["seq"], "text": str(message)})
            if len(job["lines"]) > 500:
                del job["lines"][: len(job["lines"]) - 500]

    def _job_view(self, job: dict, since: int = 0) -> dict:
        with self._jobs_lock:
            return {
                "id": job["id"],
                "kind": job["kind"],
                "title": job["title"],
                "status": job["status"],
                "error": job["error"],
                "detail": job["detail"],
                "summary": job.get("summary"),
                "server_id": job["server_id"],
                "lines": [dict(line) for line in job["lines"] if line["seq"] > since],
                "last_seq": job["seq"],
            }

    def start_create_job(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValidationError("Server details are missing.")
        name = _clean_single_line(payload.get("name"), name="Server name", max_len=48, default="My Minecraft Server")
        job = {
            "id": secrets.token_hex(8),
            "kind": "create",
            "title": f"Installing {name}",
            "status": "running",
            "error": None,
            "detail": None,
            "server_id": None,
            "seq": 0,
            "lines": [],
        }
        with self._jobs_lock:
            finished = [item for item in self._jobs.values() if item["status"] != "running"]
            for old in finished[: max(0, len(finished) - self._MAX_FINISHED_JOBS)]:
                self._jobs.pop(old["id"], None)
            self._jobs[job["id"]] = job
        self._job_log(job, "Starting the installation...")

        def worker() -> None:
            try:
                server = self.create_server(payload, log=lambda message: self._job_log(job, message))
                job["server_id"] = server["id"]
                self._job_log(job, "Done! The server is ready.")
                job["status"] = "done"
            except PanelError as exc:
                job["error"] = exc.message
                job["detail"] = str(exc.detail)[:4000] if exc.detail else None
                job["status"] = "error"
                self._job_log(job, "Installation stopped: " + exc.message)
            except Exception:  # noqa: BLE001 - report instead of killing the worker silently
                traceback.print_exc()
                job["error"] = "Something went wrong while installing. Check the terminal for details."
                job["status"] = "error"
                self._job_log(job, job["error"])

        threading.Thread(target=worker, name=f"craftpanel-install-{job['id']}", daemon=True).start()
        return self._job_view(job)

    def start_modpack_job(self, server_id: str, project_ref: str | None, version_id: str | None) -> dict:
        """Install a modpack in the background (the page shows its log while it runs)."""
        from .modpack import install_modpack

        self.get_server_meta(server_id)
        self._require_stopped(server_id, "installing a modpack in")
        job = {
            "id": secrets.token_hex(8), "kind": "modpack", "title": "Installing a modpack",
            "status": "running", "error": None, "detail": None, "server_id": server_id, "seq": 0, "lines": [],
        }
        with self._jobs_lock:
            self._jobs[job["id"]] = job
        self._job_log(job, "Starting the modpack installation...")

        def worker() -> None:
            try:
                summary = install_modpack(self, server_id, project_ref, version_id,
                                          log=lambda message: self._job_log(job, message))
                job["summary"] = summary
                job["status"] = "done"
                self._job_log(job, "Done.")
            except PanelError as exc:
                job["error"] = exc.message
                job["detail"] = str(exc.detail)[:4000] if exc.detail else None
                job["status"] = "error"
                self._job_log(job, "Stopped: " + exc.message)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                job["error"] = "Something went wrong while installing the modpack. Check the terminal for details."
                job["status"] = "error"
                self._job_log(job, job["error"])

        threading.Thread(target=worker, name=f"craftpanel-modpack-{job['id']}", daemon=True).start()
        return self._job_view(job)

    def get_job(self, job_id: str, since: int = 0) -> dict:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise NotFoundError("That task could not be found. It may have expired.")
        return self._job_view(job, since=since)

    def update_server(self, server_id: str, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValidationError("Settings are missing.")
        meta = self.get_server_meta(server_id)
        runtime = self.runtime(server_id)
        status = runtime.status()
        active = status["state"] in ("starting", "running", "stopping")
        changed: list[str] = []
        restart_required = False

        if "name" in payload:
            name = _clean_single_line(payload["name"], name="Server name", max_len=48)
            if name != meta["name"]:
                meta["name"] = name
                changed.append("name")
        if "motd" in payload:
            motd = _clean_single_line(payload["motd"], name="MOTD", max_len=120, default="A Minecraft Server")
            if motd != meta.get("motd"):
                meta["motd"] = motd
                changed.append("motd")
                restart_required = True
        if "max_players" in payload:
            max_players = _validate_int(payload["max_players"], name="Max players", minimum=1, maximum=10000)
            if max_players != int(meta.get("max_players", 20)):
                meta["max_players"] = max_players
                changed.append("max_players")
                restart_required = True
        if "online_mode" in payload:
            if not isinstance(payload["online_mode"], bool):
                raise ValidationError("Online mode must be true or false.")
            if payload["online_mode"] != bool(meta.get("online_mode", True)):
                meta["online_mode"] = payload["online_mode"]
                changed.append("online_mode")
                restart_required = True
        if "ram_mb" in payload:
            total = total_memory_mb()
            ram_mb = _validate_int(payload["ram_mb"], name="RAM", minimum=512, maximum=max(512, total))
            if ram_mb != int(meta["ram_mb"]):
                meta["ram_mb"] = ram_mb
                changed.append("ram_mb")
                restart_required = True
        if "port" in payload:
            port = validate_port(payload["port"])
            if port != int(meta["port"]):
                if active:
                    raise ConflictError("Stop the server before changing its port.")
                with self._lock:
                    for other_id, other in self._servers.items():
                        if other_id != server_id and int(other.get("port", -1)) == port:
                            raise ConflictError(
                                f"Port {port} is already assigned to {other.get('name', other_id)}."
                            )
                if not port_is_available(port):
                    raise ConflictError(f"Port {port} is already in use by another program.")
                meta["port"] = port
                changed.append("port")
                restart_required = False
        applied_now: list[str] = []
        if "gamerules" in payload:
            from .settings_sync import gamerules_view

            incoming = gamerules_mod.normalize(payload["gamerules"])
            current = {name: info["value"] for name, info in gamerules_view(self, server_id).items()}
            changed_rules = {name: value for name, value in incoming.items() if current.get(name) != value}
            if changed_rules:
                changed.append("gamerules")
                if not active:
                    # Applied the next time the server starts.
                    meta["gamerules_pending"] = {**(meta.get("gamerules_pending") or {}), **changed_rules}
                if active:
                    from .settings_sync import _server_names

                    names = _server_names(self, server_id, runtime)
                    for line in gamerules_mod.command_lines(changed_rules, names.get("style"),
                                                            names.get("unsupported") or []):
                        try:
                            runtime.command(line)
                            applied_now.append(line)
                        except PanelError:
                            break
        if "java_override" in payload:
            raw = payload["java_override"]
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                override = None
            elif isinstance(raw, str):
                raw = raw.strip()
                java = find_java(int(meta["java_major"]), raw)
                if not java:
                    raise ValidationError(java_install_hint(int(meta["java_major"])))
                override = java["path"]
            else:
                raise ValidationError("Java path must be text.")
            if override != meta.get("java_override"):
                meta["java_override"] = override
                changed.append("java_override")
                restart_required = True

        if changed:
            updates: dict[str, object] = {}
            if "port" in changed:
                updates["server-port"] = meta["port"]
            if "motd" in changed:
                updates["motd"] = _escape_property(meta["motd"])
            if "max_players" in changed:
                updates["max-players"] = meta["max_players"]
            if "online_mode" in changed:
                updates["online-mode"] = "true" if meta["online_mode"] else "false"
            if updates:
                update_properties(self.server_dir(server_id) / "server.properties", updates)
            self.save_server(meta)
        result = self.get_server(server_id)
        result["changed"] = changed
        result["restart_required"] = bool(restart_required and active and changed)
        result["applied_now"] = applied_now
        return result

    # ------------------------------------------------------------- lifecycle ops
    def start_server(self, server_id: str) -> dict:
        meta = self.get_server_meta(server_id)
        runtime = self.runtime(server_id)
        if not runtime.is_alive():
            with self._lock:
                for other_id, other in self._runtimes.items():
                    if other_id == server_id or not other.is_alive():
                        continue
                    if int(other.meta.get("port", -1)) == int(meta["port"]):
                        raise ConflictError(
                            f"Port {meta['port']} is being used by {other.meta.get('name', other_id)}. "
                            "Stop that server first."
                        )
        runtime.restarting = False
        runtime.start()
        return self.get_server(server_id)

    # ------------------------------------------------------------ server.properties editor
    def properties_view(self, server_id: str) -> dict:
        from . import properties as props

        meta = self.get_server_meta(server_id)
        server_dir = self.server_dir(server_id)
        present = props.present_keys(server_dir)
        world = (server_dir / "world" / "level.dat").is_file()
        items = [dict(item) for item in props.SCHEMA if item["key"] in present]
        return {
            "running": self.runtime(server_id).is_alive(),
            "world_exists": world,
            "values": props.read_values(server_dir),
            "items": items,
            "server_name": meta.get("name"),
        }

    def update_properties(self, server_id: str, payload) -> dict:
        from . import properties as props

        if not isinstance(payload, dict) or not isinstance(payload.get("values"), dict):
            raise ValidationError("Send the settings as {\"values\": {...}}.")
        server_dir = self.server_dir(server_id)
        self.get_server_meta(server_id)
        present = props.present_keys(server_dir)
        current = props.read_values(server_dir)
        incoming = props.normalize(payload["values"], present)
        changed = {key: value for key, value in incoming.items() if str(current.get(key)).lower() != value.lower()}
        runtime = self.runtime(server_id)
        running = runtime.is_alive()
        applied_now: list[str] = []
        if changed and running and "difficulty" in changed:
            try:
                runtime.command(f"difficulty {changed['difficulty']}")
                applied_now.append(f"difficulty {changed['difficulty']}")
            except PanelError:
                pass
        props.write(server_dir, changed)
        restart_required = bool(running and any(props.BY_KEY[k]["restart"] for k in changed if k not in applied_now))
        return {
            "changed": sorted(changed),
            "restart_required": restart_required,
            "applied_now": applied_now,
            "properties": self.properties_view(server_id),
        }

    # ------------------------------------------------------------ automatic recovery after a crash
    MAX_AUTO_FIX_ROUNDS = 10

    def _auto_recover(self, server_id: str, log_text: str) -> None:
        """Fix what a crash log names (see autofix.py), then start the server again, all in the background."""
        from . import autofix

        try:
            runtime = self.runtime(server_id)
        except PanelError:
            return
        if runtime.repair_rounds >= self.MAX_AUTO_FIX_ROUNDS:
            runtime._append("[CraftPanel] The server stopped again and automatic fixes are exhausted. Check the console.", to_file=True)
            return
        actions = autofix.plan(log_text)
        if not actions:
            return
        runtime.repair_rounds += 1
        applied = []
        disabled_ids = {entry.get("mod_id") for entry in (self.get_server_meta(server_id).get("auto_repairs") or [])
                        if entry.get("action") == "disabled"}
        for action in actions:
            try:
                if action["kind"] == "java":
                    done = self._auto_java(server_id, action["major"])
                    if done:
                        applied.append(f"switched to Java {action['major']}")
                    continue
                if action["kind"] == "missing":
                    if action["missing"] not in disabled_ids:
                        try:
                            self.install_mod(server_id, action["missing"], include_dependencies=True)
                            applied.append(f"installed {action['missing']}")
                            self._record_repair(server_id, "installed", action["missing"], action["reason"])
                            continue
                        except PanelError:
                            pass
                    target = action["dependent"]
                    reason = f"it needs {action['missing']}, which could not be installed"
                else:
                    target = action["mod"]
                    reason = action["reason"]
                file = self._disable_mod_by_id(server_id, target)
                if file:
                    applied.append(f"turned off {file}")
                    self._record_repair(server_id, "disabled", target, reason, file)
                    disabled_ids.add(target)
            except PanelError as exc:
                runtime._append(f"[CraftPanel] Could not apply an automatic fix: {exc.message}", to_file=True)
        if not applied:
            runtime._append("[CraftPanel] The server stopped and CraftPanel could not fix it automatically. See the lines above.", to_file=True)
            return
        runtime._append("[CraftPanel] Automatic fix: " + "; ".join(applied) + ". Starting the server again.", to_file=True)
        try:
            self.start_server(server_id)
        except PanelError as exc:
            runtime._append(f"[CraftPanel] Could not start it again: {exc.message}", to_file=True)

    def _record_repair(self, server_id: str, action: str, mod_id: str, reason: str, file: str | None = None) -> None:
        meta = self.get_server_meta(server_id)
        entries = list(meta.get("auto_repairs") or [])
        entries.append({"action": action, "mod_id": mod_id, "file": file, "reason": reason, "at": utc_now_iso()})
        meta["auto_repairs"] = entries[-50:]
        self.save_server(meta)

    def _disable_mod_by_id(self, server_id: str, mod_id: str) -> str | None:
        from .modcheck import read_jar_metadata

        meta, _definition, directory = self._mod_context(server_id)
        for jar in sorted(directory.glob("*.jar")):
            if not jar.is_file() or jar.is_symlink():
                continue
            info = read_jar_metadata(jar)
            ids = {str(info.get("mod_id") or "")} | set(info.get("provides") or []) | set(info.get("bundled") or [])
            if mod_id in ids:
                jar.rename(jar.with_name(jar.name + ".disabled"))
                return jar.name + ".disabled"
        return None

    def _auto_java(self, server_id: str, major: int) -> bool:
        from .javainstall import SUPPORTED_MAJORS
        from .util import find_java

        meta = self.get_server_meta(server_id)
        if major <= int(meta.get("java_major") or 21) or major not in SUPPORTED_MAJORS:
            return False
        if not find_java(major):
            self.java.install(major)
        meta["java_major"] = major
        self.save_server(meta)
        self._record_repair(server_id, "java", f"java{major}", f"mods need Java {major}")
        return True

    def remember_gamerule_names(self, server_id: str, style, unsupported) -> None:
        with self._lock:
            meta = self._servers.get(server_id)
            if meta is None:
                return
            meta = dict(meta)
        meta["gamerule_style"] = style
        meta["gamerule_unsupported"] = sorted(unsupported)
        meta["gamerule_checked"] = True
        meta["gamerule_names_for"] = meta.get("version")
        self.save_server(meta)

    def consume_pending_rules(self, server_id: str) -> None:
        """Forget the pending game rules once the server has been given them."""
        with self._lock:
            meta = self._servers.get(server_id)
            if meta is None or not meta.get("gamerules_pending"):
                return
            meta = dict(meta)
            meta.pop("gamerules_pending", None)
        self.save_server(meta)

    def stop_server(self, server_id: str, wait: bool = False, reason: str | None = None) -> dict:
        self.get_server_meta(server_id)
        self.tunnels.stop(server_id, wait=True)
        runtime = self.runtime(server_id)
        runtime.stop(wait=wait, reason=reason)
        return self.get_server(server_id)

    def restart_server(self, server_id: str) -> dict:
        self.get_server_meta(server_id)
        runtime = self.runtime(server_id)
        if not runtime.is_alive():
            runtime.restarting = False
            runtime.start()
            return self.get_server(server_id)
        with runtime._lock:  # noqa: SLF001 - restart flag is guarded by the runtime lock
            if runtime.restarting:
                return self.get_server(server_id)
            runtime.restarting = True
        runtime.request_stop("restart requested")

        def worker() -> None:
            try:
                self.tunnels.stop(server_id, wait=True)
                stopped = runtime.wait_stopped(50)
                if not stopped:
                    runtime.force_kill()
                    runtime.wait_stopped(5)
                runtime.start()
            except Exception as exc:  # noqa: BLE001 - report failure in server status
                runtime.last_error = _error_message(exc)
                if not runtime.is_alive():
                    runtime.state_name = "stopped"
                runtime._append(f"[CraftPanel] Restart failed: {runtime.last_error}", to_file=False)  # noqa: SLF001
            finally:
                runtime.restarting = False

        threading.Thread(target=worker, name=f"craftpanel-restart-{server_id}", daemon=True).start()
        return self.get_server(server_id)

    def delete_server(self, server_id: str, confirm: str) -> dict:
        meta = self.get_server_meta(server_id)
        if not isinstance(confirm, str) or confirm.strip() != meta["name"]:
            raise ValidationError("Type the server name exactly to confirm deletion.")
        self.tunnels.stop(server_id, wait=True)
        runtime = self.runtime(server_id)
        if runtime.is_alive():
            runtime.stop(wait=True, timeout=50)
        if runtime.is_alive():
            runtime.force_kill()
            runtime.wait_stopped(5)
        with self._lock:
            self._runtimes.pop(server_id, None)
        try:
            shutil.rmtree(self.server_dir(server_id))
        except OSError as exc:
            raise InternalError(f"Could not delete the server folder: {exc}") from exc
        with self._lock:
            self._servers.pop(server_id, None)
        return {"deleted": server_id}

    def shutdown(self, timeout: float = 55) -> None:
        try:
            self.remote.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.tunnels.shutdown()
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            runtimes = list(self._runtimes.values())
        alive = [runtime for runtime in runtimes if runtime.is_alive()]
        for runtime in alive:
            try:
                runtime.request_stop("CraftPanel is closing")
            except Exception:  # noqa: BLE001
                pass
        deadline = time.monotonic() + timeout
        for runtime in alive:
            remaining = max(0.5, deadline - time.monotonic())
            runtime.wait_stopped(remaining)
        for runtime in alive:
            if runtime.is_alive():
                runtime.force_kill()
                runtime.wait_stopped(5)

    # -------------------------------------------------------------------- mods
    def _mod_context(self, server_id: str) -> tuple[dict, dict, Path]:
        meta = self.get_server_meta(server_id)
        definition = catalog.LOADER_BY_ID.get(meta["loader"])
        if not definition or not definition.get("mod_kind"):
            raise UnsupportedError(
                "Vanilla servers do not load mods or plugins. Install Paper/Purpur for plugins "
                "or Fabric/NeoForge/Forge for mods."
            )
        directory = self.server_dir(server_id) / definition["mod_kind"]
        directory.mkdir(exist_ok=True)
        return meta, definition, directory

    def _require_stopped(self, server_id: str, verb: str) -> ServerRuntime:
        runtime = self.runtime(server_id)
        if runtime.status()["state"] in ("starting", "running", "stopping") or runtime.is_alive():
            raise ConflictError(f"Stop the server before {verb} mods or plugins.")
        return runtime

    def list_mods(self, server_id: str) -> dict:
        meta = self.get_server_meta(server_id)
        definition = catalog.LOADER_BY_ID.get(meta["loader"], {})
        folder = definition.get("mod_kind")
        if not folder:
            return {
                "supported": False,
                "section": "Mods",
                "folder": None,
                "can_edit": False,
                "entries": [],
                "message": "Vanilla servers do not load mods or plugins.",
            }
        directory = self.server_dir(server_id) / folder
        directory.mkdir(exist_ok=True)
        tracked = {
            entry["filename"]: entry
            for entry in (meta.get("installed_mods") or [])
            if isinstance(entry, dict) and entry.get("filename")
        }
        entries: list[dict] = []
        try:
            children = sorted(directory.iterdir(), key=lambda path: path.name.lower())
        except OSError:
            children = []
        for path in children:
            if not path.is_file() or path.is_symlink():
                continue
            name = path.name
            if name.endswith(".jar"):
                enabled = True
                base = name
            elif name.endswith(".jar.disabled"):
                enabled = False
                base = name[: -len(".disabled")]
            else:
                continue
            info = tracked.get(base)
            stat = path.stat()
            entries.append(
                {
                    "filename": name,
                    "base_filename": base,
                    "enabled": enabled,
                    "size": stat.st_size,
                    "size_human": human_size(stat.st_size),
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "source": "modrinth" if info else "custom",
                    "title": info.get("title") if info else None,
                    "version_number": info.get("version_number") if info else None,
                    "project_id": info.get("project_id") if info else None,
                }
            )
        entries.sort(key=lambda item: (not item["enabled"], (item["title"] or item["base_filename"]).lower()))
        runtime = self.runtime(server_id)
        can_edit = runtime.status()["state"] not in ("starting", "running", "stopping") and not runtime.is_alive()
        return {
            "supported": True,
            "section": definition.get("section") or "Mods",
            "folder": folder,
            "loader": meta["loader"],
            "version": meta["version"],
            "can_edit": can_edit,
            "entries": entries,
        }

    def search_mods(self, server_id: str, query: str = "", limit: int = 12, **filters) -> dict:
        meta = self.get_server_meta(server_id)
        definition = catalog.LOADER_BY_ID.get(meta["loader"])
        if not definition or not definition.get("mod_type"):
            raise UnsupportedError("Vanilla servers do not use mods or plugins.")
        return modrinth.search(meta["version"], meta["loader"], query, limit=limit, **filters)

    def install_mod(
        self,
        server_id: str,
        project_ref: str,
        version_id: str | None = None,
        include_dependencies: bool = True,
        log: Callable[[str], None] | None = None,
    ) -> dict:
        log = log or _noop
        meta, definition, directory = self._mod_context(server_id)
        self._require_stopped(server_id, "installing")
        plan = modrinth.build_install_plan(
            meta["version"],
            meta["loader"],
            project_ref,
            version_id=version_id,
            include_dependencies=bool(include_dependencies),
        )
        items = plan["items"]
        warnings: list[str] = list(plan["warnings"])
        installed: list[dict] = []
        tracked = [
            dict(entry) for entry in (meta.get("installed_mods") or []) if isinstance(entry, dict)
        ]
        # Anything the installed modpack already contains is not downloaded a second time.
        pack = meta.get("modpack") or {}
        pack_projects = set(pack.get("project_ids") or [])
        already = [item for item in items if item["project_id"] in pack_projects]
        items = [item for item in items if item["project_id"] not in pack_projects]
        if already and not items:
            warnings.append(f"{already[0]['title']} is already included in the modpack {pack.get('title', 'you installed')}. Nothing was downloaded.")
        for index, item in enumerate(items):
            try:
                log(
                    f"Downloading {item['title']} {item['version_number']} "
                    f"({human_size(item.get('size') or 0)})..."
                )
                download_file(
                    item["download_url"],
                    directory / item["filename"],
                    sha512=item.get("sha512"),
                    sha1=item.get("sha1"),
                    timeout=120,
                    max_bytes=250 * 1024 * 1024,
                )
            except Exception as exc:  # noqa: BLE001
                if index == 0:
                    raise
                warnings.append(f"Could not install dependency {item['title']}: {_error_message(exc)}")
                continue
            disabled_copy = directory / (item["filename"] + ".disabled")
            try:
                disabled_copy.unlink()
            except FileNotFoundError:
                pass
            for entry in list(tracked):
                if entry.get("project_id") != item["project_id"]:
                    continue
                if entry.get("filename") != item["filename"]:
                    for old_name in (entry.get("filename"), str(entry.get("filename")) + ".disabled"):
                        try:
                            (directory / str(old_name)).unlink()
                        except FileNotFoundError:
                            pass
                tracked.remove(entry)
            entry = {
                "project_id": item["project_id"],
                "slug": item.get("slug"),
                "title": item["title"],
                "version_id": item["version_id"],
                "version_number": item["version_number"],
                "filename": item["filename"],
                "installed_at": utc_now_iso(),
                "dependency": index > 0,
            }
            tracked.append(entry)
            installed.append(entry)
        if installed:
            meta["installed_mods"] = tracked
            self.save_server(meta)
        # Keep warning order stable and avoid duplicates.
        unique_warnings = list(dict.fromkeys(warnings))
        return {
            "installed": installed,
            "warnings": unique_warnings,
            "mods": self.list_mods(server_id),
        }

    def upload_mod(self, server_id: str, filename: str, temp_path: Path) -> dict:
        meta, _definition, directory = self._mod_context(server_id)
        self._require_stopped(server_id, "uploading")
        safe_name = safe_mod_filename(filename)
        temp_path = Path(temp_path)
        try:
            size = temp_path.stat().st_size
        except OSError:
            raise ValidationError("The upload did not finish.") from None
        if size <= 0:
            raise ValidationError("That file is empty.")
        if size > MAX_UPLOAD_BYTES:
            raise ValidationError(
                f"That file is larger than the {human_size(MAX_UPLOAD_BYTES)} upload limit."
            )
        if not validate_jar(temp_path):
            raise ValidationError(
                "That file is not a valid .jar. Use the .jar file exported by the mod or plugin author."
            )
        destination = directory / safe_name
        disabled_copy = directory / (safe_name + ".disabled")
        if destination.is_symlink() or disabled_copy.is_symlink():
            raise ValidationError("That filename is not allowed.")
        if destination.is_dir():
            raise ConflictError("A folder with that name already exists in the mods folder.")
        os.replace(temp_path, destination)
        try:
            (directory / (safe_name + ".disabled")).unlink()
        except FileNotFoundError:
            pass
        tracked = [
            entry
            for entry in (meta.get("installed_mods") or [])
            if isinstance(entry, dict) and entry.get("filename") != safe_name
        ]
        meta["installed_mods"] = tracked
        self.save_server(meta)
        return {"uploaded": safe_name, "size": size, "mods": self.list_mods(server_id)}

    def _existing_mod_path(self, directory: Path, filename: str) -> Path:
        if not is_safe_plain_filename(filename):
            raise ValidationError("That filename is not valid.")
        if not (filename.endswith(".jar") or filename.endswith(".jar.disabled")):
            raise ValidationError("That is not a mod or plugin file.")
        path = directory / filename
        if not path.is_file() or path.is_symlink():
            raise NotFoundError("That file is no longer in the mods folder.")
        return path

    def toggle_mod(self, server_id: str, filename: str) -> dict:
        meta, _definition, directory = self._mod_context(server_id)
        self._require_stopped(server_id, "enabling or disabling")
        path = self._existing_mod_path(directory, filename)
        if path.name.endswith(".jar.disabled"):
            target = directory / path.name[: -len(".disabled")]
        else:
            target = directory / (path.name + ".disabled")
        if target.exists():
            raise ConflictError(
                f"Both {path.name} and {target.name} exist. Delete one of them first."
            )
        path.rename(target)
        return {"mods": self.list_mods(server_id)}

    def delete_mod(self, server_id: str, filename: str) -> dict:
        meta, _definition, directory = self._mod_context(server_id)
        self._require_stopped(server_id, "deleting")
        path = self._existing_mod_path(directory, filename)
        base = path.name[: -len(".disabled")] if path.name.endswith(".jar.disabled") else path.name
        path.unlink()
        tracked = [
            entry
            for entry in (meta.get("installed_mods") or [])
            if not (isinstance(entry, dict) and entry.get("filename") == base)
        ]
        if len(tracked) != len(meta.get("installed_mods") or []):
            meta["installed_mods"] = tracked
            self.save_server(meta)
        return {"deleted": filename, "mods": self.list_mods(server_id)}

    # ----------------------------------------------------------------- backups
    def _backups_dir(self, server_id: str) -> Path:
        meta = self.get_server_meta(server_id)
        definition = catalog.LOADER_BY_ID.get(meta["loader"])
        directory = self.server_dir(server_id) / "backups"
        directory.mkdir(exist_ok=True)
        return directory

    def list_backups(self, server_id: str) -> dict:
        self.get_server_meta(server_id)
        directory = self._backups_dir(server_id)
        backups = []
        for path in sorted(list(directory.glob("world-backup-*.zip")) + list(directory.glob("mods-backup-*.zip")),
                           reverse=True):
            if not path.is_file() or path.is_symlink():
                continue
            stat = path.stat()
            backups.append(
                {
                    "filename": path.name,
                    "size": stat.st_size,
                    "size_human": human_size(stat.st_size),
                    "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z"),
                }
            )
        return {"backups": backups}

    def create_backup(self, server_id: str) -> dict:
        self.get_server_meta(server_id)
        self._require_stopped(server_id, "backing up the world of")
        root = self.server_dir(server_id)
        world_dirs = sorted(
            path
            for path in root.iterdir()
            if path.is_dir() and path.name.startswith("world") and not path.name.startswith("world_backup")
        )
        if not world_dirs or not any(any(path.iterdir()) for path in world_dirs):
            raise ConflictError("Start the server once to generate a world before making a backup.")
        backups_dir = self._backups_dir(server_id)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = f"world-backup-{stamp}.zip"
        counter = 2
        while (backups_dir / filename).exists():
            filename = f"world-backup-{stamp}-{counter}.zip"
            counter += 1
        destination = backups_dir / filename
        temp = backups_dir / f".{filename}.{os.getpid()}.tmp"
        try:
            with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                for world_dir in world_dirs:
                    for current, dirs, files in os.walk(world_dir, followlinks=False):
                        dirs[:] = sorted(d for d in dirs if not (Path(current) / d).is_symlink())
                        for file_name in sorted(files):
                            file_path = Path(current) / file_name
                            if file_path.is_symlink() or not file_path.is_file():
                                continue
                            archive.write(file_path, file_path.relative_to(root).as_posix())
                for extra in ("server.properties", "eula.txt"):
                    extra_path = root / extra
                    if extra_path.is_file():
                        archive.write(extra_path, extra)
            os.replace(temp, destination)
        except Exception:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
            raise
        stat = destination.stat()
        return {
            "backup": {
                "filename": filename,
                "size": stat.st_size,
                "size_human": human_size(stat.st_size),
                "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
            }
        }

    def backup_path(self, server_id: str, filename: str) -> Path:
        self.get_server_meta(server_id)
        if (
            not is_safe_plain_filename(filename)
            or not filename.startswith(("world-backup-", "mods-backup-"))
            or not filename.endswith(".zip")
        ):
            raise NotFoundError("That backup could not be found.")
        path = self._backups_dir(server_id) / filename
        if not path.is_file() or path.is_symlink():
            raise NotFoundError("That backup could not be found.")
        return path

    def delete_backup(self, server_id: str, filename: str) -> dict:
        path = self.backup_path(server_id, filename)
        path.unlink()
        return {"deleted": filename, **self.list_backups(server_id)}

    # ----------------------------------------------------------------- tunnels
    def public_ip(self) -> str | None:
        """This computer's public IP address (what a friend would connect to). Cached for 10 minutes."""
        cached = getattr(self, "_public_ip", None)
        if cached and time.monotonic() - cached[0] < 600:
            return cached[1]
        ip = None
        try:
            data = http_json("https://api.ipify.org?format=json", timeout=8)
            value = str(data.get("ip", "")).strip()
            ipaddress.ip_address(value)
            ip = value
        except (PanelError, ValueError, AttributeError, TypeError):
            ip = None
        self._public_ip = (time.monotonic(), ip)
        return ip

    def start_ngrok_download(self) -> None:
        """Download the ngrok agent in the background (the install steps are shown if this fails)."""
        def worker():
            try:
                self.tunnels.download_portable(log=lambda message: self._ngrok_log.append(message))
                self._ngrok_error = None
            except PanelError as exc:
                self._ngrok_error = exc.message
            except Exception as exc:  # noqa: BLE001
                self._ngrok_error = f"The download failed: {exc}"

        self._ngrok_error = None
        self._ngrok_log: list[str] = []
        threading.Thread(target=worker, name="craftpanel-ngrok-download", daemon=True).start()

    def save_ngrok_token(self, token: str) -> dict:
        self.tunnels.set_token(token)
        return {"configured": self.tunnels.has_token()}

    def remove_ngrok_token(self) -> dict:
        self.tunnels.clear_token()
        return {"configured": self.tunnels.has_token()}

    def start_tunnel(self, server_id: str, log=None) -> dict:
        self.get_server_meta(server_id)
        self.tunnels.start(server_id, log=log)
        return self.get_server(server_id)

    def stop_tunnel(self, server_id: str) -> dict:
        self.get_server_meta(server_id)
        self.tunnels.stop(server_id, wait=True)
        return self.get_server(server_id)
