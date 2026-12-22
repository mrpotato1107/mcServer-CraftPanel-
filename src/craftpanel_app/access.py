"""Whitelist, banned players (the blacklist) and banned IP addresses.

The server's own files are the source of truth:
  whitelist.json, banned-players.json, banned-ips.json and the white-list / enforce-whitelist
  settings in server.properties.
While the server is stopped these files are edited directly. While it runs, the same changes are
sent as console commands so the server updates its lists (and kicks banned players) immediately.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
import time
import uuid as uuidlib
from datetime import datetime, timezone
from pathlib import Path

from .util import (
    ConflictError,
    ExternalServiceError,
    NotFoundError,
    PanelError,
    ValidationError,
    atomic_write_json,
    http_json,
    read_json_file,
    read_properties,
    update_properties,
)

NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")
MOJANG_PROFILE = "https://api.mojang.com/users/profiles/minecraft/{name}"


def _clean_reason(reason) -> str:
    if reason is None:
        return ""
    if not isinstance(reason, str):
        raise ValidationError("The reason must be text.")
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", reason).strip()
    if len(cleaned) > 200:
        raise ValidationError("Keep the reason to 200 characters or fewer.")
    return cleaned


def clean_name(name) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name.strip()):
        raise ValidationError("Minecraft usernames are 1-16 letters, numbers or underscores.")
    return name.strip()


def clean_ip(value) -> str:
    if not isinstance(value, str):
        raise ValidationError("Enter an IP address.")
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        raise ValidationError(f"'{value}' is not a valid IP address.") from None


def offline_uuid(name: str) -> str:
    """The UUID Minecraft uses for players on servers with online mode turned off."""
    digest = bytearray(hashlib.md5(("OfflinePlayer:" + name).encode("utf-8")).digest())
    digest[6] = (digest[6] & 0x0F) | 0x30
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuidlib.UUID(bytes=bytes(digest)))


def online_uuid(name: str) -> str:
    """Look up the real Minecraft account UUID (used when online mode is on)."""
    try:
        data = http_json(MOJANG_PROFILE.format(name=name), timeout=15, not_found=None)
    except NotFoundError:
        data = None
    except ExternalServiceError as exc:
        raise ExternalServiceError(
            f"Could not look up {name} on Mojang's servers. Check the connection and try again.",
            detail=exc.detail,
        ) from exc
    if not isinstance(data, dict) or not data.get("id"):
        raise NotFoundError(f"There is no Minecraft account called {name}.")
    raw = str(data["id"])
    return str(uuidlib.UUID(raw))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S %z")


class AccessManager:
    def __init__(self, state):
        self.state = state

    # ------------------------------------------------------------- helpers
    def _dir(self, server_id: str) -> Path:
        return self.state.server_dir(server_id)

    def _runtime(self, server_id: str):
        return self.state.runtime(server_id)

    def _running(self, server_id: str) -> bool:
        return self._runtime(server_id).is_alive()

    def _run(self, server_id: str, command: str) -> None:
        try:
            self._runtime(server_id).command(command)
        except PanelError as exc:
            raise ConflictError(f"The server did not accept the change: {exc.message}") from exc
        # The server writes its list files a moment after the command; give it time so the
        # answer reflects the change.
        time.sleep(0.6)

    def _list(self, server_id: str, filename: str) -> list:
        data = read_json_file(self._dir(server_id) / filename, [])
        return data if isinstance(data, list) else []

    def _save_list(self, server_id: str, filename: str, entries: list) -> None:
        atomic_write_json(self._dir(server_id) / filename, entries)

    def _online_mode(self, server_id: str) -> bool:
        return bool(self.state.get_server_meta(server_id).get("online_mode", True))

    # ------------------------------------------------------------- read
    def snapshot(self, server_id: str) -> dict:
        self.state.get_server_meta(server_id)
        props = read_properties(self._dir(server_id) / "server.properties")
        enabled = props.get("white-list", "false").lower() == "true"
        whitelist = [
            {"name": entry.get("name", ""), "uuid": entry.get("uuid", "")}
            for entry in self._list(server_id, "whitelist.json")
            if isinstance(entry, dict)
        ]
        players = [
            {
                "name": entry.get("name", ""),
                "uuid": entry.get("uuid", ""),
                "reason": entry.get("reason", ""),
                "created": entry.get("created", ""),
                "source": entry.get("source", ""),
            }
            for entry in self._list(server_id, "banned-players.json")
            if isinstance(entry, dict)
        ]
        ips = [
            {
                "ip": entry.get("ip", ""),
                "reason": entry.get("reason", ""),
                "created": entry.get("created", ""),
                "source": entry.get("source", ""),
            }
            for entry in self._list(server_id, "banned-ips.json")
            if isinstance(entry, dict)
        ]
        return {
            "running": self._running(server_id),
            "online_mode": self._online_mode(server_id),
            "whitelist": {"enabled": enabled, "entries": sorted(whitelist, key=lambda e: e["name"].lower())},
            "banned_players": sorted(players, key=lambda e: e["name"].lower()),
            "banned_ips": sorted(ips, key=lambda e: e["ip"]),
        }

    # ------------------------------------------------------------- whitelist
    def whitelist_change(self, server_id: str, action: str, name: str | None = None) -> dict:
        self.state.get_server_meta(server_id)
        if action == "enable" or action == "disable":
            enabled = action == "enable"
            update_properties(
                self._dir(server_id) / "server.properties",
                {"white-list": "true" if enabled else "false", "enforce-whitelist": "true" if enabled else "false"},
            )
            if self._running(server_id):
                self._run(server_id, "whitelist on" if enabled else "whitelist off")
            return self.snapshot(server_id)
        if action not in ("add", "remove"):
            raise ValidationError("Choose add, remove, enable or disable.")
        name = clean_name(name)
        if self._running(server_id):
            self._run(server_id, f"whitelist {action} {name}")
            return self.snapshot(server_id)
        entries = self._list(server_id, "whitelist.json")
        matches = [e for e in entries if isinstance(e, dict) and str(e.get("name", "")).lower() == name.lower()]
        if action == "add":
            if matches:
                raise ConflictError(f"{name} is already on the whitelist.")
            uuid = online_uuid(name) if self._online_mode(server_id) else offline_uuid(name)
            entries.append({"uuid": uuid, "name": name})
        else:
            if not matches:
                raise NotFoundError(f"{name} is not on the whitelist.")
            entries = [e for e in entries if e not in matches]
        self._save_list(server_id, "whitelist.json", entries)
        return self.snapshot(server_id)

    # ------------------------------------------------------------- banned players
    def player_change(self, server_id: str, action: str, name: str | None = None, reason=None) -> dict:
        self.state.get_server_meta(server_id)
        name = clean_name(name)
        reason = _clean_reason(reason)
        if self._running(server_id):
            if action == "ban":
                self._run(server_id, f"ban {name}" + (f" {reason}" if reason else ""))
            elif action == "pardon":
                self._run(server_id, f"pardon {name}")
            else:
                raise ValidationError("Choose ban or pardon.")
            return self.snapshot(server_id)
        entries = self._list(server_id, "banned-players.json")
        matches = [e for e in entries if isinstance(e, dict) and str(e.get("name", "")).lower() == name.lower()]
        if action == "ban":
            if matches:
                raise ConflictError(f"{name} is already banned.")
            uuid = online_uuid(name) if self._online_mode(server_id) else offline_uuid(name)
            entries.append({
                "uuid": uuid, "name": name, "created": _now(), "source": "CraftPanel",
                "expires": "forever", "reason": reason or "Banned by an operator.",
            })
        elif action == "pardon":
            if not matches:
                raise NotFoundError(f"{name} is not banned.")
            entries = [e for e in entries if e not in matches]
        else:
            raise ValidationError("Choose ban or pardon.")
        self._save_list(server_id, "banned-players.json", entries)
        return self.snapshot(server_id)

    # ------------------------------------------------------------- banned IPs
    def ip_change(self, server_id: str, action: str, ip=None, reason=None) -> dict:
        self.state.get_server_meta(server_id)
        ip = clean_ip(ip)
        reason = _clean_reason(reason)
        if self._running(server_id):
            if action == "ban":
                self._run(server_id, f"ban-ip {ip}" + (f" {reason}" if reason else ""))
            elif action == "pardon":
                self._run(server_id, f"pardon-ip {ip}")
            else:
                raise ValidationError("Choose ban or pardon.")
            return self.snapshot(server_id)
        entries = self._list(server_id, "banned-ips.json")
        matches = [e for e in entries if isinstance(e, dict) and e.get("ip") == ip]
        if action == "ban":
            if matches:
                raise ConflictError(f"{ip} is already banned.")
            entries.append({
                "ip": ip, "created": _now(), "source": "CraftPanel", "expires": "forever",
                "reason": reason or "Banned by an operator.",
            })
        elif action == "pardon":
            if not matches:
                raise NotFoundError(f"{ip} is not banned.")
            entries = [e for e in entries if e not in matches]
        else:
            raise ValidationError("Choose ban or pardon.")
        self._save_list(server_id, "banned-ips.json", entries)
        return self.snapshot(server_id)
