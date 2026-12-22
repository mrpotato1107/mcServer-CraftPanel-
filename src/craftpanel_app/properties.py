"""Server properties (server.properties) that the web panel can edit.

Only keys that exist in the server's own file are offered, because the keys differ between
Minecraft versions. Values are validated here and written with the server's own file format.
"""
from __future__ import annotations

from pathlib import Path

from .util import ValidationError, read_properties, update_properties

# key, label, group, kind, options: {"choices"} / {"min","max"}, description, restart, new_world_only
_S = [
    ("gamemode", "Default game mode", "Gameplay", "enum", {"choices": ["survival", "creative", "adventure", "spectator"]},
     "Game mode for players who join.", True, False),
    ("difficulty", "Difficulty", "Gameplay", "enum", {"choices": ["peaceful", "easy", "normal", "hard"]},
     "Changes apply immediately when the server is running.", False, False),
    ("hardcore", "Hardcore", "Gameplay", "bool", {}, "Players who die are banned from the world.", True, False),
    ("force-gamemode", "Force default game mode", "Gameplay", "bool", {},
     "Players joining always get the default game mode.", True, False),
    ("pvp", "Player vs player combat", "Gameplay", "bool", {}, "Players can damage each other.", True, False),
    ("allow-flight", "Allow flight", "Gameplay", "bool", {}, "Stops players being kicked for flying (needed for some mods).", True, False),
    ("spawn-protection", "Spawn protection (blocks)", "Gameplay", "int", {"min": 0, "max": 10000},
     "Area around spawn that only operators can change. 0 turns it off.", True, False),
    ("enable-command-block", "Command blocks", "Gameplay", "bool", {}, "Allows command blocks to run.", True, False),
    ("allow-nether", "Nether", "World", "bool", {}, "Allows travel to the Nether.", True, False),
    ("spawn-monsters", "Spawn hostile mobs", "World", "bool", {}, "Hostile mobs spawn naturally.", True, False),
    ("spawn-animals", "Spawn animals", "World", "bool", {}, "Animals spawn naturally.", True, False),
    ("spawn-npcs", "Spawn villagers", "World", "bool", {}, "Villagers spawn naturally.", True, False),
    ("generate-structures", "Generate structures", "World", "bool", {},
     "Villages, dungeons and other structures in new terrain.", True, True),
    ("level-type", "World type", "World", "enum",
     {"choices": ["minecraft:normal", "minecraft:flat", "minecraft:large_biomes", "minecraft:amplified"]},
     "Only used when a world is created.", True, True),
    ("level-seed", "World seed", "World", "text", {"max": 120},
     "Leave empty for a random world. Only used when a world is created.", True, True),
    ("max-world-size", "Max world radius (blocks)", "World", "int", {"min": 1, "max": 29999984},
     "Limits how far the world extends from spawn.", True, False),
    ("view-distance", "View distance (chunks)", "Performance", "int", {"min": 2, "max": 32},
     "How far players can see. Higher values need more memory.", False, False),
    ("simulation-distance", "Simulation distance (chunks)", "Performance", "int", {"min": 3, "max": 32},
     "How far mobs and crops are simulated around players.", False, False),
    ("entity-broadcast-range-percentage", "Entity visibility (%)", "Performance", "int", {"min": 10, "max": 1000},
     "How far away entities are shown to players.", True, False),
    ("network-compression-threshold", "Network compression threshold", "Performance", "int", {"min": -1, "max": 65535},
     "Packets above this size are compressed. -1 turns compression off.", True, False),
    ("player-idle-timeout", "Kick idle players after (minutes)", "Players", "int", {"min": 0, "max": 10000},
     "0 means players are never kicked for being idle.", False, False),
    ("hide-online-players", "Hide player list from server list", "Players", "bool", {},
     "Players are not shown in the public server list.", True, False),
    ("prevent-proxy-connections", "Block proxy connections", "Players", "bool", {},
     "Rejects players connecting through a proxy or VPN. Keep off for ngrok or other tunnels.", True, False),
]

# Minecraft's own defaults, used when the wizard creates a server.
DEFAULTS = {
    "gamemode": "survival", "difficulty": "easy", "hardcore": False, "force-gamemode": False, "pvp": True,
    "allow-flight": False, "spawn-protection": 16, "enable-command-block": False, "allow-nether": True,
    "spawn-monsters": True, "spawn-animals": True, "spawn-npcs": True, "generate-structures": True,
    "level-type": "minecraft:normal", "level-seed": "", "max-world-size": 29999984, "view-distance": 10,
    "simulation-distance": 10, "entity-broadcast-range-percentage": 100, "network-compression-threshold": 256,
    "player-idle-timeout": 0, "hide-online-players": False, "prevent-proxy-connections": False,
}

SCHEMA = [
    {"key": k, "label": label, "group": group, "kind": kind, **opts, "description": desc,
     "restart": restart, "new_world_only": new_world, "default": DEFAULTS[k]}
    for k, label, group, kind, opts, desc, restart, new_world in _S
]
BY_KEY = {item["key"]: item for item in SCHEMA}


def _typed(item: dict, raw: str):
    kind = item["kind"]
    if kind == "bool":
        return raw.strip().lower() == "true"
    if kind == "int":
        try:
            return int(raw.strip())
        except ValueError:
            return None
    # Minecraft writes colons escaped (minecraft\:normal); show the plain value.
    return raw.replace("\\:", ":").replace("\\=", "=")


def read_values(server_dir: Path) -> dict:
    """Current values of the editable keys that exist in this server's file."""
    raw = read_properties(Path(server_dir) / "server.properties")
    values = {}
    for item in SCHEMA:
        if item["key"] in raw:
            value = _typed(item, raw[item["key"]])
            values[item["key"]] = value if value is not None else raw[item["key"]]
    return values


def present_keys(server_dir: Path) -> set[str]:
    return set(read_properties(Path(server_dir) / "server.properties").keys())


def normalize(updates, present: set[str] | None = None) -> dict[str, str]:
    """Validate {key: value}. Returns {key: text to write}. Keys missing from `present` are dropped."""
    if updates is None:
        return {}
    if not isinstance(updates, dict):
        raise ValidationError("Server settings must be sent as key/value pairs.")
    result: dict[str, str] = {}
    for key, value in updates.items():
        item = BY_KEY.get(key)
        if item is None:
            raise ValidationError(f"Unknown server setting: {key}.")
        if present is not None and key not in present:
            continue  # this Minecraft version does not have that setting
        label = item["label"]
        kind = item["kind"]
        if kind == "bool":
            if isinstance(value, bool):
                text = "true" if value else "false"
            elif isinstance(value, str) and value.lower() in ("true", "false"):
                text = value.lower()
            else:
                raise ValidationError(f"{label} must be on or off.")
        elif kind == "int":
            if isinstance(value, bool):
                raise ValidationError(f"{label} must be a number.")
            try:
                number = int(value)
            except (TypeError, ValueError):
                raise ValidationError(f"{label} must be a whole number.") from None
            if not item["min"] <= number <= item["max"]:
                raise ValidationError(f"{label} must be between {item['min']} and {item['max']}.")
            text = str(number)
        elif kind == "enum":
            if value not in item["choices"]:
                raise ValidationError(f"{label} must be one of: {', '.join(item['choices'])}.")
            text = str(value)
        else:  # text
            if not isinstance(value, str):
                raise ValidationError(f"{label} must be text.")
            if "\n" in value or "\r" in value:
                raise ValidationError(f"{label} must be a single line.")
            if len(value) > item.get("max", 200):
                raise ValidationError(f"{label} is too long.")
            text = value.strip()
        result[key] = text
    return result


def write(server_dir: Path, values: dict[str, str]) -> None:
    if values:
        update_properties(Path(server_dir) / "server.properties", values)
