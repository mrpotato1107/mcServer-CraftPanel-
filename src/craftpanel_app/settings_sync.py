"""What the server actually has: game rules and settings, read from the server itself.

- Running: each game rule is queried with `gamerule <name>` and the server's reply is read.
- Stopped: the world's level.dat is read.
- Panel changes made while the server is stopped are kept as "pending" and applied on the next
  start, so the displayed value is always the one the server will use.
"""
from __future__ import annotations

import re
import threading
import time

from . import gamerule_names, gamerules
from .nbt import game_rules_from_level
from .util import PanelError, read_properties

_query_lock = threading.Lock()
_CACHE_SECONDS = 8.0  # the server is asked at most this often (each ask is logged in the console)
_cache: dict[str, tuple] = {}


def _typed(rule: dict, text: str):
    if rule["type"] == "bool":
        return text.strip().lower() == "true"
    try:
        return int(text.strip())
    except ValueError:
        return rule["default"]


def _server_names(state, server_id: str, runtime) -> dict:
    """The server's naming style and unsupported rules (detected once, then remembered in server.json)."""
    meta = state.get_server_meta(server_id)
    # The result is only trusted for the Minecraft version it was measured on.
    if meta.get("gamerule_checked") and meta.get("gamerule_names_for") == meta.get("version"):
        return {"style": meta.get("gamerule_style"), "unsupported": meta.get("gamerule_unsupported") or []}
    found = gamerule_names.resolve(runtime)
    if found.get("complete") or found.get("style"):
        state.remember_gamerule_names(server_id, found["style"], found["unsupported"])
    return found


_refreshing: set[str] = set()


def live_gamerules(state, server_id: str) -> dict | None:
    """What a running server says for each supported game rule, without blocking the page.

    Returns the latest known answers straight away (possibly empty while the first query runs) and
    refreshes them in the background. None if the server is not running.
    """
    runtime = state.runtime(server_id)
    if not runtime.is_alive():
        return None
    cached = _cache.get(server_id)
    fresh = cached is not None and time.monotonic() - cached[0] < _CACHE_SECONDS
    if not fresh and server_id not in _refreshing:
        _refreshing.add(server_id)
        threading.Thread(target=_refresh_live, args=(state, server_id),
                         name=f"craftpanel-rules-read-{server_id}", daemon=True).start()
    return dict(cached[1]) if cached is not None else {}


def _refresh_live(state, server_id: str) -> None:
    try:
        _query_live(state, server_id)
    except Exception:  # noqa: BLE001 - a failed read is shown as "checking" and retried later
        pass
    finally:
        _refreshing.discard(server_id)


def _query_live(state, server_id: str) -> None:
    runtime = state.runtime(server_id)
    with _query_lock:
        if not runtime.is_alive():
            return
        names = _server_names(state, server_id, runtime)
        style, unsupported = names.get("style"), set(names.get("unsupported") or [])
        wanted = []
        for rule in gamerules.RULES:
            name = gamerule_names.actual_name(rule["id"], style)
            if rule["id"] not in unsupported and name:
                wanted.append(name)
        values, _rejected = gamerule_names.query(runtime, wanted, timeout=20)
    found: dict[str, str] = {}
    for rule in gamerules.RULES:
        name = gamerule_names.actual_name(rule["id"], style)
        if name and name in values:
            text = values[name]
            if gamerule_names.inverted(rule["id"], style) and text.lower() in ("true", "false"):
                text = "false" if text.lower() == "true" else "true"
            found[rule["id"]] = text
    _cache[server_id] = (time.monotonic(), found, runtime.snapshot_logs(since=0, limit=1)["last_seq"])


def world_gamerules(state, server_id: str) -> dict[str, str]:
    path = state.server_dir(server_id) / "world" / "level.dat"
    try:
        return game_rules_from_level(path) if path.is_file() else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def gamerules_view(state, server_id: str) -> dict:
    """{rule: {"value": ..., "source": "server" | "world" | "pending" | "default"}} for every rule."""
    meta = state.get_server_meta(server_id)
    live = live_gamerules(state, server_id)
    world = world_gamerules(state, server_id)
    pending = meta.get("gamerules_pending") or {}
    unsupported = set(meta.get("gamerule_unsupported") or [])
    result = {}
    for rule in gamerules.RULES:
        rid = rule["id"]
        if rid in unsupported:
            result[rid] = {"value": rule["default"], "source": "unsupported"}
            continue
        if live is not None:
            # Running: never fall back to the world file (it is only saved now and then, so it can
            # still hold old values). Rules the server has not answered yet are shown as "checking".
            if rid in live:
                value, source = _typed(rule, live[rid]), "server"
            else:
                value, source = rule["default"], "checking"
        elif rid in world:
            value, source = _typed(rule, world[rid]), "world"
        else:
            value, source = rule["default"], "default"
        if rid in pending:
            value, source = pending[rid], "pending"
        result[rid] = {"value": value, "source": source}
    return result


def settings_view(state, server_id: str) -> dict:
    meta = state.get_server_meta(server_id)
    props = read_properties(state.server_dir(server_id) / "server.properties")
    running = state.runtime(server_id).is_alive()

    def prop_int(key, default):
        try:
            return int(props.get(key, default))
        except (TypeError, ValueError):
            return default

    return {
        "running": running,
        "motd": props.get("motd", meta.get("motd", "")),
        "max_players": prop_int("max-players", meta.get("max_players", 20)),
        "online_mode": props.get("online-mode", "true").lower() == "true",
        "port": prop_int("server-port", meta.get("port", 25565)),
        "gamerules": gamerules_view(state, server_id),
        "checked_at": time.time(),
    }
