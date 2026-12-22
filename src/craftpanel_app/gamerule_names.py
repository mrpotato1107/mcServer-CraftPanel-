"""Game rule names differ between Minecraft versions (1.21 uses keepInventory, 26.x uses keep_inventory),
and some rules are removed. This module finds out what the running server accepts, so the panel uses
the right names and skips rules the version does not have.
"""
from __future__ import annotations

import re
import time

from . import gamerules
from .util import PanelError

REPLY_RE = re.compile(r"Game ?rule (\S+) is (?:currently |now )?set to:? (\S+)", re.I)
FAIL_RE = re.compile(r"gamerule (\S+)<--\[HERE\]")


# Minecraft 26.x names (taken from the server's own registry). Entry: (26.x name, value is inverted).
# Rules that are missing from this table do not exist in 26.x and are marked unsupported there.
V26 = {
    "doDaylightCycle": ("advance_time", False),
    "doWeatherCycle": ("advance_weather", False),
    "keepInventory": ("keep_inventory", False),
    "doImmediateRespawn": ("immediate_respawn", False),
    "naturalRegeneration": ("natural_health_regeneration", False),
    "fallDamage": ("fall_damage", False),
    "drowningDamage": ("drowning_damage", False),
    "fireDamage": ("fire_damage", False),
    "doMobSpawning": ("spawn_mobs", False),
    "mobGriefing": ("mob_griefing", False),
    "doPatrolSpawning": ("spawn_patrols", False),
    "doTraderSpawning": ("spawn_wandering_traders", False),
    "doInsomnia": ("spawn_phantoms", False),
    "disableRaids": ("raids", True),
    "doEntityDrops": ("entity_drops", False),
    "doTileDrops": ("block_drops", False),
    "spawnRadius": ("respawn_radius", False),
    "randomTickSpeed": ("random_tick_speed", False),
    "playersSleepingPercentage": ("players_sleeping_percentage", False),
    "maxEntityCramming": ("max_entity_cramming", False),
    "showDeathMessages": ("show_death_messages", False),
    "announceAdvancements": ("show_advancement_messages", False),
    "sendCommandFeedback": ("send_command_feedback", False),
    "logAdminCommands": ("log_admin_commands", False),
    "commandBlockOutput": ("command_block_output", False),
}


def actual_name(camel: str, style: str | None) -> str | None:
    """The name this server uses for a rule, or None if the server has no such rule."""
    if style == "snake":
        entry = V26.get(camel)
        return entry[0] if entry else None
    return camel


def inverted(camel: str, style: str | None) -> bool:
    return style == "snake" and V26.get(camel, (None, False))[1]


def query(runtime, names: list[str], timeout: float = 12.0) -> tuple[dict, set]:
    """Ask the running server about each rule name.

    Returns (values, rejected): values maps name -> reply text; rejected holds the names the server
    refused ("Incorrect argument"). Names that did not answer in time are in neither.
    """
    seq = runtime.snapshot_logs(since=0, limit=1)["last_seq"]
    for name in names:
        try:
            runtime.command(f"gamerule {name}")
        except PanelError:
            return {}, set()
        time.sleep(0.02)
    deadline = time.monotonic() + timeout
    values: dict[str, str] = {}
    rejected: set[str] = set()
    while True:
        lines = runtime.snapshot_logs(since=seq, limit=1000)["lines"]
        values, rejected = {}, set()
        for entry in lines:
            text = entry["text"]
            match = REPLY_RE.search(text)
            if match:
                values[match.group(1)] = match.group(2)
            fail = FAIL_RE.search(text)
            if fail:
                rejected.add(fail.group(1))
        if len(set(values) | rejected) >= len(names) or time.monotonic() > deadline or not runtime.is_alive():
            break
        time.sleep(0.15)
    return values, rejected


def detect_style(runtime) -> str | None:
    values, _ = query(runtime, ["keep_inventory", "keepInventory"], timeout=10)
    if "keep_inventory" in values:
        return "snake"
    if "keepInventory" in values:
        return "camel"
    return None


def resolve(runtime) -> dict:
    """{"style": "snake"|"camel", "unsupported": [rule ids]} for a running server (None style if unknown)."""
    style = detect_style(runtime)
    if style is None:
        return {"style": None, "unsupported": []}
    names = {}
    unsupported = []
    for rule in gamerules.RULES:
        name = actual_name(rule["id"], style)
        if name is None:
            unsupported.append(rule["id"])
        else:
            names[rule["id"]] = name
    values, rejected = query(runtime, sorted(set(names.values())), timeout=25)
    for rule_id, name in names.items():
        if name in rejected:
            unsupported.append(rule_id)
    complete = len(values) + len(rejected) >= len(set(names.values()))
    return {"style": style, "unsupported": sorted(set(unsupported)), "complete": complete}
