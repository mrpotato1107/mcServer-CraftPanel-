"""Recover a server that stopped at startup because of a mod.

The panel reads the server's log after an unexpected stop and recognises three failure kinds:

- a mod that fails while loading ("Could not execute entrypoint ... provided by 'X'"): the mod is turned off;
- a mod whose requirement is missing ("Mod 'A' (a) ... requires version ... of b, which is missing!"): the
  missing library is installed from Modrinth; if that is not possible, or it was already turned off earlier,
  the mod that needs it is turned off instead;
- a newer Java than the server uses ("requires version 25 ... of OpenJDK"): the server switches to that Java.

Everything here is pure text parsing; `state.py` applies the actions.
"""
from __future__ import annotations

import re

ENTRYPOINT_RE = re.compile(r"provided by '([^']+)'")
MISSING_RE = re.compile(
    r"Mod '[^']*' \(([^)]+)\)[^\n]*?requires version [^\n]*? of "
    r"(?:'([^']+)'|([^,\s]+))(?: \(([^)]+)\))?,? (which is missing|but only the wrong version is present)"
)
JAVA_VERSION_RE = re.compile(r"requires version (\d+)")
NON_MOD_IDS = {"fabricloader", "fabric", "minecraft", "java", "forge", "neoforge", "mcforge"}


def plan(log_text: str) -> list[dict]:
    """The repair actions suggested by a crash log, most specific first, without duplicates."""
    actions: list[dict] = []
    seen: set[tuple] = set()

    def add(action: dict) -> None:
        key = tuple(sorted(action.items()))
        if key not in seen:
            seen.add(key)
            actions.append(action)

    for line in (log_text or "").splitlines():
        match = MISSING_RE.search(line)
        if not match:
            continue
        dependent = match.group(1).strip()
        missing = (match.group(4) or match.group(2) or match.group(3) or "").strip().lower().replace(" ", "-")
        if "OpenJDK" in line or missing == "java":
            version = JAVA_VERSION_RE.search(line)
            if version:
                add({"kind": "java", "major": int(version.group(1)), "reason": line.strip()})
            continue
        if match.group(5) and "wrong version" in match.group(5):
            add({"kind": "disable", "mod": dependent, "reason": "its requirement is the wrong version"})
        elif missing and missing not in NON_MOD_IDS:
            add({"kind": "missing", "missing": missing, "dependent": dependent, "reason": line.strip()})

    for match in ENTRYPOINT_RE.finditer(log_text or ""):
        add({"kind": "disable", "mod": match.group(1), "reason": "it fails while the server loads it"})
    return actions
