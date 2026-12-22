"""Local web panel: JSON API plus the static single-page frontend."""
from __future__ import annotations

import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__, catalog, modrinth
from .state import AppState, MAX_UPLOAD_BYTES
from .auth import read_cookie
from .util import (
    lan_ip,
    ConflictError,
    InternalError,
    NotFoundError,
    PanelError,
    UnsupportedError,
    ValidationError,
    human_size,
    safe_mod_filename,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_JSON_BYTES = 1_000_000
_STATIC_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

_CSP = (
    "default-src 'self'; "
    "img-src 'self' https://cdn.modrinth.com https://cdn-raw.modrinth.com data:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _query_int(query: dict, key: str, default: int) -> int:
    raw = (query.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _mod_query(query: dict) -> str:
    return (query.get("q") or [""])[0]


def _mod_filters(query: dict) -> dict:
    """Search options from the URL: kind, genres, server-only, any version, paging."""
    kind = (query.get("kind") or ["mod"])[0]
    raw_genres = (query.get("categories") or [""])[0]
    genres = [item.strip() for item in raw_genres.split(",") if item.strip()][:10]
    return {
        "limit": _query_int(query, "limit", 12),
        "offset": _query_int(query, "offset", 0),
        "kind": kind if kind in ("mod", "modpack") else "mod",
        "categories": genres,
        "server_only": (query.get("server_only") or ["1"])[0] not in ("0", "false"),
        "any_version": (query.get("any_version") or ["0"])[0] in ("1", "true"),
        "sort": (query.get("sort") or [""])[0] or None,
    }


class LoginRequired(PanelError):
    status = 401
    auth_required = True

    def __init__(self):
        super().__init__("Please log in to the panel first.")


class PanelHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, state: AppState):
        super().__init__(address, handler)
        self.state = state
        self.bind_host = address[0]
        self.bound_port = address[1]


class PanelHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CraftPanel/" + __version__
    sys_version = ""

    # ------------------------------------------------------------- entry points
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        self._empty(405, {"error": "Method not allowed."})

    def log_message(self, fmt, *args):
        return None

    def _dispatch(self, method: str):
        self._head_only = method == "HEAD"
        self._body_consumed = False
        self._session = read_cookie(self.headers.get("Cookie"))
        try:
            self._security_checks(method)
            self._route(method)
        except PanelError as exc:
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001 - never kill the panel thread
            traceback.print_exc()
            try:
                self._send_error(
                    InternalError("Something went wrong inside CraftPanel. Check the terminal for details.")
                )
            except OSError:
                pass

    # ------------------------------------------------------------------ security
    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return False
        if self.server.state.auth.is_configured():
            # With a panel password set, every API call needs a login, so any address
            # (for example the public tunnel name) may reach the page.
            return True
        try:
            hostname = urllib.parse.urlsplit("//" + host).hostname
        except ValueError:
            return False
        if not hostname:
            return False
        hostname = hostname.lower().rstrip(".")
        if hostname in ("localhost", "127.0.0.1", "::1"):
            return True
        try:
            ipaddress.ip_address(hostname)
            return True
        except ValueError:
            pass
        bind_host = (self.server.bind_host or "").lower()
        return bind_host not in ("", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost") and hostname == bind_host

    def _security_checks(self, method: str) -> None:
        if not self._host_allowed():
            raise PanelError("CraftPanel only accepts requests addressed to localhost or this machine's IP.")
        if method not in ("GET", "HEAD"):
            host = (self.headers.get("Host") or "").strip().lower()
            origin = self.headers.get("Origin")
            if origin is not None:
                parsed = urllib.parse.urlsplit(origin)
                if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != host:
                    raise PanelError("Blocked a request from a different website.")
            fetch_site = (self.headers.get("Sec-Fetch-Site") or "").lower()
            if fetch_site and fetch_site not in ("same-origin", "none"):
                raise PanelError("Blocked a cross-site request.")

    # -------------------------------------------------------------- send helpers
    def _common_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", _CSP)

    def _empty(self, status: int, payload: dict | None = None):
        body = b""
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._common_headers()
        if payload is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body and not getattr(self, "_head_only", False):
            self.wfile.write(body)

    def _send_json(self, payload, status: int = 200, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._common_headers()
        for name, value in headers or []:
            self.send_header(name, value)
        if not getattr(self, "_body_consumed", True) and (self.headers.get("Content-Length") or "0") != "0":
            # The request body was never read (an early rejection). Closing the connection
            # stops the leftover bytes from being parsed as the next request.
            self.send_header("Connection", "close")
            self.close_connection = True
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(body)

    def _send_error(self, exc: PanelError):
        payload = {"error": exc.message}
        if exc.detail:
            payload["detail"] = str(exc.detail)[:4000]
        if getattr(exc, "auth_required", False):
            payload["auth_required"] = True
        self._send_json(payload, status=exc.status)

    def _read_json(self, *, required: bool = True) -> dict:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self._body_consumed = True
            if required:
                raise ValidationError("Request body is missing.")
            return {}
        try:
            length = int(length_header)
        except ValueError:
            raise ValidationError("Invalid request size.") from None
        if length < 0 or length > MAX_JSON_BYTES:
            raise ValidationError("That request is too large.")
        raw = self.rfile.read(length) if length else b""
        self._body_consumed = True
        if not raw:
            if required:
                raise ValidationError("Request body is missing.")
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValidationError("Request body must be valid JSON.") from None
        if not isinstance(data, dict):
            raise ValidationError("Request body must be a JSON object.")
        return data

    # ------------------------------------------------------------------- routing
    def _route(self, method: str):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        state: AppState = self.server.state

        if path == "/" or path == "/index.html":
            self._serve_static("index.html")
            return
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            if method not in ("GET", "HEAD"):
                raise NotFoundError("That page or API endpoint was not found.")
            self._serve_static(name)
            return
        if path == "/favicon.ico":
            if method in ("GET", "HEAD"):
                self._serve_static("favicon.svg")
                return
        if not path.startswith("/api/"):
            raise NotFoundError("That page or API endpoint was not found.")

        parts = [urllib.parse.unquote(part) for part in path.split("/") if part]
        # parts[0] == "api". Everything except these needs a logged-in browser.
        public = path in ("/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/setup")
        if not public and not state.auth.verify(self._session):
            raise LoginRequired()
        if method in ("GET", "HEAD"):
            self._route_get(state, parts, query)
        elif method == "POST":
            self._route_post(state, parts, query)
        elif method == "PUT":
            self._route_put(state, parts, query)
        elif method == "PATCH":
            self._route_patch(state, parts, query)
        elif method == "DELETE":
            self._route_delete(state, parts, query)
        else:
            raise NotFoundError("That page or API endpoint was not found.")

    def _route_get(self, state: AppState, parts: list[str], query: dict):
        if parts == ["api", "health"]:
            self._send_json({"ok": True, "version": __version__})
            return
        if parts == ["api", "auth", "status"]:
            self._send_json({
                "configured": state.auth.is_configured(),
                "logged_in": state.auth.verify(self._session),
                "setup_needed": not state.auth.is_configured(),
            })
            return
        if parts == ["api", "remote"]:
            self._send_json(state.remote.status())
            return
        if parts == ["api", "java"]:
            self._send_json(state.java.status())
            return
        if parts == ["api", "network"]:
            self._send_json({"public_ip": state.public_ip(), "lan_ip": lan_ip()})
            return
        if parts == ["api", "meta", "properties"]:
            from .properties import SCHEMA

            self._send_json({"settings": SCHEMA})
            return
        if len(parts) == 4 and parts[:2] == ["api", "servers"] and parts[3] == "properties":
            self._send_json(state.properties_view(parts[2]))
            return
        if parts == ["api", "ngrok"]:
            self._send_json(state.tunnels.install_info())
            return
        if len(parts) == 4 and parts[:2] == ["api", "servers"] and parts[3] == "settings":
            from .settings_sync import settings_view

            self._send_json(settings_view(state, parts[2]))
            return
        if parts == ["api", "bootstrap"]:
            self._send_json(state.bootstrap())
            return
        if parts == ["api", "servers"]:
            self._send_json({"servers": state.list_servers()})
            return
        if len(parts) == 3 and parts[:2] == ["api", "jobs"]:
            since = _query_int(query, "since", 0)
            self._send_json({"job": state.get_job(parts[2], since=since)})
            return
        if parts == ["api", "meta", "versions"]:
            self._send_json(catalog.get_versions())
            return
        if parts == ["api", "meta", "loaders"]:
            version = (query.get("version") or [""])[0].strip()
            info = catalog.loader_info(version)
            from .util import java_status

            info["java"] = java_status(int(info["java_major"]))
            self._send_json(info)
            return
        if parts == ["api", "meta", "java"]:
            version = (query.get("version") or [""])[0].strip()
            override = (query.get("java_override") or [None])[0] or None
            self._send_json(state.java_for_version(version, override))
            return
        if parts == ["api", "meta", "gamerules"]:
            from .gamerules import RULES

            self._send_json({"rules": RULES})
            return
        if parts == ["api", "meta", "port"]:
            self._send_json(state.free_port(_query_int(query, "start", 25565)))
            return
        if parts == ["api", "meta", "modrinth", "search"]:
            version = (query.get("version") or [""])[0].strip()
            loader = (query.get("loader") or [""])[0].strip().lower()
            if loader not in catalog.LOADER_BY_ID:
                raise ValidationError("Choose a valid server software first.")
            self._send_json(modrinth.search(version, loader, _mod_query(query), **_mod_filters(query)))
            return
        if parts == ["api", "meta", "categories"]:
            kind = (query.get("type") or ["mod"])[0]
            self._send_json({"categories": modrinth.categories(kind)})
            return
        if len(parts) >= 3 and parts[:2] == ["api", "servers"]:
            server_id = parts[2]
            rest = parts[3:]
            if not rest:
                self._send_json({"server": state.get_server(server_id)})
                return
            if rest == ["console"]:
                since = _query_int(query, "since", 0)
                limit = _query_int(query, "limit", 400)
                runtime = state.runtime(server_id)
                snapshot = runtime.snapshot_logs(since=since, limit=limit)
                status = runtime.status()
                server = state.get_server(server_id)
                snapshot.update(
                    {
                        "status": server["status"],
                        "running": server["running"],
                        "restarting": server["restarting"],
                        "players": server["players"],
                        "last_error": server["last_error"],
                        "tunnel": server["tunnel"],
                        "server": server,
                    }
                )
                self._send_json(snapshot)
                return
            if rest == ["mods"]:
                self._send_json(state.list_mods(server_id))
                return
            if rest == ["mods", "check"]:
                from .modcheck import check_mods

                self._send_json(check_mods(state, server_id))
                return
            if rest == ["mods", "search"]:
                self._send_json(state.search_mods(server_id, _mod_query(query), **_mod_filters(query)))
                return
            if rest == ["access"]:
                self._send_json(state.access.snapshot(server_id))
                return
            if rest == ["backups"]:
                self._send_json(state.list_backups(server_id))
                return
            if len(rest) == 2 and rest[0] == "backups":
                self._stream_backup(state, server_id, rest[1])
                return
            if rest == ["tunnel"]:
                self._send_json({"tunnel": state.get_server(server_id)["tunnel"]})
                return
        raise NotFoundError("That page or API endpoint was not found.")

    def _route_post(self, state: AppState, parts: list[str], query: dict):
        if parts[:3] == ["api", "auth", "setup"] or parts[:3] == ["api", "auth", "login"] or parts[:3] == ["api", "auth", "password"] or parts[:3] == ["api", "auth", "logout"]:
            self._auth_post(state, parts)
            return
        if parts == ["api", "remote", "start"]:
            self._read_json(required=False)
            if not state.auth.is_configured():
                raise ConflictError("Set a panel password before opening the panel to the internet.")
            state.remote.start_background(self.server.bound_port)
            self._send_json({"remote": state.remote.status()}, status=202)
            return
        if parts == ["api", "java", "install"]:
            payload = self._read_json()
            state.java.start(payload.get("major"))
            self._send_json(state.java.status(), status=202)
            return
        if parts == ["api", "ngrok", "download"]:
            self._read_json(required=False)
            state.start_ngrok_download()
            self._send_json({"ngrok": state.tunnels.install_info()}, status=202)
            return
        if parts == ["api", "remote", "stop"]:
            self._read_json(required=False)
            self._send_json({"remote": state.remote.stop()})
            return
        if parts == ["api", "servers"]:
            payload = self._read_json()
            if payload.get("agree_eula") is not True:
                raise ValidationError("Please confirm that you agree to the Minecraft EULA.")
            self._send_json({"job": state.start_create_job(payload)}, status=202)
            return
        if parts == ["api", "tunnel", "token"]:
            payload = self._read_json()
            token = payload.get("token")
            if not isinstance(token, str):
                raise ValidationError("Paste your ngrok authtoken.")
            state.save_ngrok_token(token)
            self._send_json(
                {
                    "configured": True,
                    "ngrok": {
                        "installed": state.tunnels.is_installed(),
                        "configured": state.tunnels.has_token(),
                    },
                }
            )
            return
        if len(parts) >= 4 and parts[:2] == ["api", "servers"]:
            server_id = parts[2]
            rest = parts[3:]
            if rest == ["start"]:
                self._read_json(required=False)
                self._send_json({"server": state.start_server(server_id)})
                return
            if rest == ["stop"]:
                self._read_json(required=False)
                self._send_json({"server": state.stop_server(server_id, wait=False, reason="Stop button in the web panel")})
                return
            if rest == ["restart"]:
                self._read_json(required=False)
                self._send_json({"server": state.restart_server(server_id)})
                return
            if rest == ["command"]:
                payload = self._read_json()
                state.runtime(server_id).command(payload.get("command"))
                self._send_json({"ok": True})
                return
            if rest == ["delete"]:
                payload = self._read_json()
                self._send_json(state.delete_server(server_id, payload.get("confirm")))
                return
            if rest == ["mods", "install"]:
                payload = self._read_json()
                project_ref = payload.get("project_id") or payload.get("slug")
                if not isinstance(project_ref, str) or not project_ref.strip():
                    raise ValidationError("Pick a mod or plugin first.")
                version_id = payload.get("version_id")
                if version_id is not None and not isinstance(version_id, str):
                    raise ValidationError("Invalid version selection.")
                result = state.install_mod(
                    server_id,
                    project_ref.strip(),
                    version_id=version_id,
                    include_dependencies=payload.get("include_dependencies", True) is not False,
                )
                self._send_json(result)
                return
            if rest == ["mods", "toggle"]:
                payload = self._read_json()
                self._send_json(state.toggle_mod(server_id, payload.get("filename")))
                return
            if rest == ["mods", "delete"]:
                payload = self._read_json()
                self._send_json(state.delete_mod(server_id, payload.get("filename")))
                return
            if rest == ["modpack", "install"]:
                payload = self._read_json()
                ref = payload.get("project_id") or payload.get("slug")
                version_id = payload.get("version_id")
                if (not isinstance(ref, str) or not ref.strip()) and not isinstance(version_id, str):
                    raise ValidationError("Pick a modpack first.")
                self._send_json({"job": state.start_modpack_job(server_id, (ref or "").strip() or None,
                                                                 version_id if isinstance(version_id, str) else None)},
                                status=202)
                return
            if rest == ["mods", "update"]:
                from .modcheck import update_mods

                payload = self._read_json(required=False)
                filenames = payload.get("filenames")
                if filenames is not None and (not isinstance(filenames, list) or not all(isinstance(f, str) for f in filenames)):
                    raise ValidationError("Choose the mods to update from the list.")
                self._send_json(update_mods(state, server_id, filenames))
                return
            if rest == ["mods", "fix"]:
                from .modcheck import fix_mod

                payload = self._read_json()
                self._send_json(fix_mod(state, server_id, str(payload.get("kind") or ""),
                                        payload.get("project_id"), payload.get("filename"),
                                        payload_major=payload.get("major")))
                return
            if rest and rest[0] == "access" and len(rest) == 2:
                payload = self._read_json()
                action = payload.get("action")
                if rest[1] == "whitelist":
                    result = state.access.whitelist_change(server_id, action, payload.get("name"))
                elif rest[1] == "banned-players":
                    result = state.access.player_change(server_id, action, payload.get("name"), payload.get("reason"))
                elif rest[1] == "banned-ips":
                    result = state.access.ip_change(server_id, action, payload.get("ip"), payload.get("reason"))
                else:
                    raise NotFoundError("That page or API endpoint was not found.")
                self._send_json(result)
                return
            if rest == ["backups"]:
                self._read_json(required=False)
                self._send_json(state.create_backup(server_id), status=201)
                return
            if rest == ["tunnel", "start"]:
                self._read_json(required=False)
                self._send_json({"server": state.start_tunnel(server_id)})
                return
            if rest == ["tunnel", "stop"]:
                self._read_json(required=False)
                self._send_json({"server": state.stop_tunnel(server_id)})
                return
        raise NotFoundError("That page or API endpoint was not found.")

    def _route_patch(self, state: AppState, parts: list[str], query: dict):
        if len(parts) == 4 and parts[:2] == ["api", "servers"] and parts[3] == "properties":
            self._send_json(state.update_properties(parts[2], self._read_json()))
            return
        if len(parts) == 3 and parts[:2] == ["api", "servers"]:
            payload = self._read_json()
            updated = state.update_server(parts[2], payload)
            changed = updated.pop("changed", [])
            restart_required = updated.pop("restart_required", False)
            applied_now = updated.pop("applied_now", [])
            self._send_json({
                "server": updated,
                "changed": changed,
                "restart_required": restart_required,
                "applied_now": applied_now,
            })
            return
        raise NotFoundError("That page or API endpoint was not found.")

    def _route_put(self, state: AppState, parts: list[str], query: dict):
        if len(parts) == 5 and parts[:2] == ["api", "servers"] and parts[3:] == ["mods", "upload"]:
            server_id = parts[2]
            self._read_mod_upload(state, server_id, query)
            return
        raise NotFoundError("That page or API endpoint was not found.")

    def _auth_post(self, state: AppState, parts: list[str]) -> None:
        payload = self._read_json(required=False)
        action = parts[2]
        if action == "logout":
            state.auth.logout(self._session)
            self._send_json({"ok": True}, headers=[("Set-Cookie", state.auth.clear_cookie_header())])
            return
        if action == "setup":
            token = state.auth.setup(payload.get("code"), payload.get("password"))
        elif action == "login":
            token = state.auth.login(payload.get("password"))
        else:  # password change
            token = state.auth.change_password(self._session, payload.get("current"), payload.get("new"))
        self._send_json(
            {"ok": True},
            headers=[("Set-Cookie", state.auth.cookie_header(token))],
        )

    def _route_delete(self, state: AppState, parts: list[str], query: dict):
        if len(parts) == 5 and parts[:2] == ["api", "servers"] and parts[3] == "backups":
            self._read_json(required=False)
            self._send_json(state.delete_backup(parts[2], parts[4]))
            return
        if parts == ["api", "tunnel", "token"]:
            self._read_json(required=False)
            state.remove_ngrok_token()
            self._send_json({"configured": False})
            return
        raise NotFoundError("That page or API endpoint was not found.")

    # ------------------------------------------------------------ static + files
    def _serve_static(self, name: str):
        if not _STATIC_NAME_RE.fullmatch(name or "") or ".." in name:
            raise NotFoundError("That file could not be found.")
        path = (STATIC_DIR / name).resolve()
        try:
            path.relative_to(STATIC_DIR)
        except ValueError:
            raise NotFoundError("That file could not be found.") from None
        if not path.is_file():
            raise NotFoundError("That file could not be found.")
        data = path.read_bytes()
        mime = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".json": "application/json; charset=utf-8",
        }.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self._common_headers()
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _stream_backup(self, state: AppState, server_id: str, filename: str):
        path = state.backup_path(server_id, filename)
        size = path.stat().st_size
        self.send_response(200)
        self._common_headers()
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if getattr(self, "_head_only", False):
            return
        with path.open("rb") as handle:
            shutil.copyfileobj(handle, self.wfile, length=256 * 1024)

    # -------------------------------------------------------------------- upload
    def _read_mod_upload(self, state: AppState, server_id: str, query: dict):
        filename_raw = (query.get("filename") or [""])[0]
        safe_name = safe_mod_filename(filename_raw)
        mods_info = state.list_mods(server_id)
        if not mods_info["supported"]:
            raise UnsupportedError("Vanilla servers do not load mods or plugins.")
        if not mods_info["can_edit"]:
            raise ConflictError("Stop the server before uploading mods or plugins.")
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise ValidationError("Upload size is missing.")
        try:
            length = int(length_header)
        except ValueError:
            raise ValidationError("Invalid upload size.") from None
        if length <= 0:
            raise ValidationError("Choose a .jar file to upload.")
        if length > MAX_UPLOAD_BYTES:
            raise ValidationError(
                f"That file is larger than the {human_size(MAX_UPLOAD_BYTES)} upload limit."
            )
        self._body_consumed = True
        state.tmp_dir.mkdir(parents=True, exist_ok=True)
        temp_path = state.tmp_dir / f"upload-{os.getpid()}-{secrets.token_hex(8)}.part"
        received = 0
        try:
            with temp_path.open("wb") as out:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(256 * 1024, remaining))
                    if not chunk:
                        raise ValidationError("The upload was interrupted before it finished.")
                    out.write(chunk)
                    received += len(chunk)
                    remaining -= len(chunk)
            result = state.upload_mod(server_id, safe_name, temp_path)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        self._send_json(result, status=201)


def run_web(state: AppState, host: str = "0.0.0.0", port: int = 8765, open_browser: bool = True) -> None:
    """Serve the panel until Ctrl+C or SIGTERM, then stop all servers cleanly.

    The default listens on every network interface so phones on the same Wi-Fi can connect.
    Every page except the login screen requires the panel password.
    """
    host = (host or "0.0.0.0").strip()
    try:
        requested_port = int(port)
    except (TypeError, ValueError):
        raise ValidationError("Panel port must be a number.") from None
    if not (1 <= requested_port <= 65535):
        raise ValidationError("Panel port must be between 1 and 65535.")
    httpd: PanelHTTPServer | None = None
    last_error: Exception | None = None
    candidate = requested_port
    for _ in range(20):
        try:
            httpd = PanelHTTPServer((host, candidate), PanelHandler, state)
            break
        except OSError as exc:
            last_error = exc
            if exc.errno == 13:
                raise ValidationError(f"CraftPanel is not allowed to listen on {host}:{candidate}.") from exc
            candidate = candidate + 1 if candidate < 65535 else 1024
    if httpd is None:
        raise ConflictError(
            f"Could not find a free port for the web panel near {requested_port}.",
            detail=str(last_error) if last_error else None,
        )
    actual_port = httpd.bound_port
    display_host = "localhost" if host in ("0.0.0.0", "::", "127.0.0.1", "::1") else host
    if ":" in display_host and not display_host.startswith("["):
        display_host = f"[{display_host}]"
    url = f"http://{display_host}:{actual_port}"
    if candidate != requested_port:
        print(f"Port {requested_port} was busy, so the panel is using {actual_port} instead.")
    state.remote.panel_port = actual_port
    lan = lan_ip() if host in ("0.0.0.0", "::") else None
    print()
    print("  CraftPanel web panel")
    print(f"  Open on this computer: {url}")
    if lan:
        print(f"  Open on your phone:    http://{lan}:{actual_port}  (same Wi-Fi)")
    print(f"  Data folder: {state.data_dir}")
    if not state.auth.is_configured():
        code = state.auth.new_setup_code()
        print()
        print(f"  First time? In the browser, enter this setup code: {code}")
        print("  Then choose a panel password. You will be asked for it on every device.")
    print()
    print("  Keep this terminal open while playing. Press Ctrl+C to stop the panel and its servers.")
    print()

    stop_event = threading.Event()

    def request_stop(_signum=None, _frame=None):
        stop_event.set()

    previous_handlers = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                pass

    server_thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="craftpanel-web",
        daemon=True,
    )
    server_thread.start()

    if open_browser and os.environ.get("CRAFTPANEL_NO_BROWSER") != "1":
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or sys.platform == "darwin":
            def _open():
                time.sleep(0.4)
                try:
                    webbrowser.open(url)
                except Exception:  # noqa: BLE001
                    pass

            threading.Thread(target=_open, name="craftpanel-open-browser", daemon=True).start()

    try:
        while not stop_event.wait(0.4):
            if not server_thread.is_alive():
                break
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        httpd.server_close()
        state.shutdown()
        print("\nCraftPanel stopped. Any running servers were shut down cleanly.")
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
