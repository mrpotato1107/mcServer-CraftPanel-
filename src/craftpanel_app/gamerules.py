"""Common Minecraft game rules offered in the UI, with validation.

Rules are stored per server and applied with the `gamerule` console command: once after the
server finishes starting, and immediately when changed while the server is running.
"""
from __future__ import annotations

from .util import ValidationError

# (id, label, group, type, default)
_RULES = [
    ("keepInventory", "Keep inventory when a player dies", "Survival", "bool", False),
    ("doImmediateRespawn", "Respawn immediately (skip the death screen)", "Survival", "bool", False),
    ("naturalRegeneration", "Players regenerate health naturally", "Survival", "bool", True),
    ("fallDamage", "Falling causes damage", "Survival", "bool", True),
    ("drowningDamage", "Drowning causes damage", "Survival", "bool", True),
    ("fireDamage", "Fire causes damage", "Survival", "bool", True),
    ("doDaylightCycle", "Day and night cycle", "Time & weather", "bool", True),
    ("doWeatherCycle", "Weather changes", "Time & weather", "bool", True),
    ("doMobSpawning", "Mobs spawn naturally", "Mobs", "bool", True),
    ("mobGriefing", "Mobs can change blocks (creepers, endermen...)", "Mobs", "bool", True),
    ("doPatrolSpawning", "Pillager patrols spawn", "Mobs", "bool", True),
    ("doTraderSpawning", "Wandering traders spawn", "Mobs", "bool", True),
    ("doInsomnia", "Phantoms spawn", "Mobs", "bool", True),
    ("disableRaids", "Disable raids", "Mobs", "bool", False),
    ("doFireTick", "Fire spreads and burns out", "World", "bool", True),
    ("doEntityDrops", "Entities drop items", "World", "bool", True),
    ("doTileDrops", "Blocks drop items", "World", "bool", True),
    ("spawnRadius", "Spawn radius around world spawn (blocks)", "World", "int", 10),
    ("randomTickSpeed", "Random tick speed (crops, leaves, growth)", "World", "int", 3),
    ("playersSleepingPercentage", "Percent of players needed to skip the night", "World", "int", 100),
    ("maxEntityCramming", "Max entities crammed in one spot (0 = no limit)", "World", "int", 24),
    ("showDeathMessages", "Show death messages in chat", "Chat", "bool", True),
    ("announceAdvancements", "Announce advancements in chat", "Chat", "bool", True),
    ("sendCommandFeedback", "Show command feedback to operators", "Admin", "bool", True),
    ("logAdminCommands", "Log operator commands", "Admin", "bool", True),
    ("commandBlockOutput", "Command blocks show output", "Admin", "bool", True),
]

RULES = [
    {"id": rid, "label": label, "group": group, "type": kind, "default": default}
    for rid, label, group, kind, default in _RULES
]
BY_ID = {rule["id"]: rule for rule in RULES}
_INT_MAX = 2_147_483_647


def defaults() -> dict:
    return {rule["id"]: rule["default"] for rule in RULES}


def _as_command_value(rule: dict, value) -> str:
    if rule["type"] == "bool":
        return "true" if value else "false"
    return str(int(value))


def normalize(raw) -> dict:
    """Validate a {rule: value} mapping. Returns {rule: value} with Python bool/int values."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError("Game rules must be sent as a list of rule values.")
    result: dict = {}
    for name, value in raw.items():
        rule = BY_ID.get(name)
        if rule is None:
            raise ValidationError(f"Unknown game rule: {name}.")
        if rule["type"] == "bool":
            if isinstance(value, bool):
                result[name] = value
            elif isinstance(value, str) and value.lower() in ("true", "false"):
                result[name] = value.lower() == "true"
            else:
                raise ValidationError(f"{rule['label']} must be on or off.")
        else:
            if isinstance(value, bool):
                raise ValidationError(f"{rule['label']} must be a number.")
            try:
                number = int(value)
            except (TypeError, ValueError):
                raise ValidationError(f"{rule['label']} must be a whole number.") from None
            if number < 0 or number > _INT_MAX:
                raise ValidationError(f"{rule['label']} must be between 0 and {_INT_MAX}.")
            result[name] = number
    return result


def stored(meta_rules) -> dict:
    """Effective rules for a server: defaults overlaid with what is stored."""
    merged = defaults()
    for name, value in (meta_rules or {}).items():
        if name in BY_ID:
            merged[name] = value
    return merged


def command_lines(rules: dict, style: str | None = None, unsupported=()) -> list[str]:
    """`gamerule` commands for the given {rule: value} mapping, using the server's naming style."""
    from .gamerule_names import actual_name, inverted

    lines = []
    for name, value in rules.items():
        rule = BY_ID.get(name)
        if rule is None or name in unsupported:
            continue
        server_name = actual_name(name, style)
        if server_name is None:
            continue
        if inverted(name, style) and isinstance(value, bool):
            value = not value
        lines.append(f"gamerule {server_name} {_as_command_value(rule, value)}")
    return lines
