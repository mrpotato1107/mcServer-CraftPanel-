"""Guided terminal interface and subcommands for CraftPanel."""
from __future__ import annotations

import argparse
import getpass
import os
import platform
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, catalog, modrinth
from .state import AppState
from .util import (
    EULA_URL,
    NGROK_TOKEN_URL,
    PanelError,
    UnsupportedError,
    available_javas,
    default_ram_mb,
    detect_java,
    find_available_port,
    find_java,
    http_json,
    java_status,
    platform_tag,
    port_is_available,
    total_memory_mb,
    validate_port,
)

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(text: str) -> str:
    return _paint(text, "1")


def dim(text: str) -> str:
    return _paint(text, "2")


def green(text: str) -> str:
    return _paint(text, "32")


def yellow(text: str) -> str:
    return _paint(text, "33")


def red(text: str) -> str:
    return _paint(text, "31")


def cyan(text: str) -> str:
    return _paint(text, "36")


class Abort(Exception):
    pass


def _print_error(exc: PanelError) -> None:
    print(red("Error: ") + exc.message)
    if exc.detail:
        lines = str(exc.detail).splitlines()
        for line in lines[-8:]:
            print(dim("  " + line[:160]))


def ask(prompt: str, default: str | None = None, allow_empty: bool = False) -> str:
    suffix = f" [{default}]" if default not in (None, "") else ""
    try:
        raw = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        raise Abort() from None
    if raw:
        return raw
    if default is not None:
        return default
    if allow_empty:
        return ""
    print("  Please enter a value.")
    return ask(prompt, default, allow_empty)


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        raw = input(f"{prompt} {suffix}: ").strip().lower()
    except EOFError:
        raise Abort() from None
    if not raw:
        return default
    if raw in ("y", "yes"):
        return True
    if raw in ("n", "no"):
        return False
    print("  Please answer y or n.")
    return ask_yes_no(prompt, default)


def ask_int(prompt: str, default: int, minimum: int, maximum: int) -> int:
    while True:
        raw = ask(prompt, str(default))
        try:
            value = int(raw)
        except ValueError:
            print(f"  Please type a number between {minimum} and {maximum}.")
            continue
        if minimum <= value <= maximum:
            return value
        print(f"  Please type a number between {minimum} and {maximum}.")


def _print_banner(state: AppState) -> None:
    print()
    print("=" * 66)
    print(f"  {bold('CraftPanel')} {dim('v' + __version__)}  -  Minecraft servers, made simple")
    print("=" * 66)
    print(f"  Data folder: {state.data_dir}")
    servers = state.list_servers()
    if servers:
        running = sum(1 for item in servers if item["running"])
        print(f"  Servers: {len(servers)} ({running} running)")
    else:
        print("  No servers yet.")
    print()


def _print_tail(runtime, count: int = 12) -> None:
    snapshot = runtime.snapshot_logs(since=0, limit=max(count, 1))
    for entry in snapshot["lines"][-count:]:
        print("    " + entry["text"][:220])


def _wait_for_ready(runtime, timeout: float = 240) -> bool:
    print("  Starting the server (the first launch generates the world)...")
    sys.stdout.write("  Waiting")
    sys.stdout.flush()
    ticks = 0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = runtime.status()
        if status["state"] == "running":
            print(" online.")
            return True
        if status["state"] in ("crashed", "stopped") and not runtime.restarting:
            print(" failed.")
            return False
        time.sleep(0.4)
        ticks += 1
        if ticks % 4 == 0:
            sys.stdout.write(".")
            sys.stdout.flush()
    print(" timed out.")
    return False


def _start_cli(state: AppState, server_id: str) -> bool:
    runtime = state.runtime(server_id)
    try:
        state.start_server(server_id)
    except PanelError as exc:
        _print_error(exc)
        return False
    if _wait_for_ready(runtime):
        server = state.get_server(server_id)
        print(green("  The server is online!"))
        print(f"  Local address: {bold(server['local_address'])}")
        return True
    if runtime.last_error:
        print(red("  " + runtime.last_error))
    print(dim("  Last console lines:"))
    _print_tail(runtime, 15)
    return False


def _stop_cli(state: AppState, server_id: str) -> None:
    print("  Stopping the server (saving the world)...")
    server = state.stop_server(server_id, wait=True)
    if server["running"]:
        print(yellow("  The server is still shutting down. Give it a few more seconds."))
    elif server["status"] == "stopped":
        print(green("  Server stopped."))
    else:
        print(yellow(f"  Server is {server['status']}."))
        if server.get("last_error"):
            print("  " + server["last_error"])


def _restart_cli(state: AppState, server_id: str) -> None:
    runtime = state.runtime(server_id)
    state.tunnels.stop(server_id, wait=True)
    if runtime.is_alive():
        print("  Stopping the server...")
        runtime.stop(wait=True)
    _start_cli(state, server_id)


def _select_server(state: AppState, prompt: str = "Select a server") -> str | None:
    servers = state.list_servers()
    if not servers:
        print("\n  No servers yet. Create one with the guided setup first.")
        return None
    print()
    for index, server in enumerate(servers, 1):
        status = server["status"]
        mark = green("running") if status == "running" else (
            yellow(status) if status in ("starting", "stopping") else red(status) if status == "crashed" else dim(status)
        )
        print(
            f"  {index}) {bold(server['name'])}  {dim('[' + server['id'] + ']')}\n"
            f"     {server['loader_name']} {server['version']} | {mark} | {server['local_address']}"
        )
    print()
    while True:
        raw = ask(prompt + " (number or id)", "1")
        if raw.isdigit():
            index = int(raw)
            if 1 <= index <= len(servers):
                return servers[index - 1]["id"]
        for server in servers:
            if server["id"] == raw:
                return raw
        print("  Pick one of the numbers or ids shown above.")


# ------------------------------------------------------------------- wizard bits
def _prompt_name() -> str:
    while True:
        raw = ask("Server name", "My Minecraft Server")
        name = " ".join(raw.split())
        if not name:
            print("  The name cannot be empty.")
            continue
        if len(name) > 48:
            print("  Please keep the name to 48 characters or fewer.")
            continue
        return name


def _prompt_version() -> str:
    versions = catalog.get_versions()
    popular = versions["popular"]
    releases = set(versions["releases"])
    latest = versions["latest"]
    print("\nMinecraft versions:")
    for index, version in enumerate(popular, 1):
        suffix = "  (latest release)" if version == latest else ""
        print(f"  {index}) {version}{suffix}")
    print("  0) Enter another release version")
    while True:
        raw = ask("Version number or exact version", "1")
        if raw in releases:
            return raw
        if raw == "0":
            while True:
                custom = ask("Minecraft release version (for example 1.21.1)", latest)
                if custom in releases:
                    return custom
                print(red("  That version is not in Mojang's release list. Try again."))
        if raw.isdigit():
            index = int(raw)
            if 1 <= index <= len(popular):
                return popular[index - 1]
        print("  Pick a number from the list, or type an exact release version.")


def _prompt_loader(version: str) -> tuple[dict, str]:
    print(f"\nChecking which server software supports Minecraft {version}...")
    info = catalog.loader_info(version)
    loaders = info["loaders"]
    supported = [loader for loader in loaders if loader["supported"]]
    print("\nServer software:")
    for index, loader in enumerate(loaders, 1):
        if loader["supported"]:
            kind = f" [{loader['kind']}]"
            print(
                f"  {index}) {bold(loader['name'])}{dim(kind)} - {loader['tagline']}"
                f"\n     {dim(loader['detail'] or '')}"
            )
        else:
            print(dim(f"  {index}) {loader['name']} - not available for {version}"))
    preferred = "paper" if any(item["id"] == "paper" for item in supported) else supported[0]["id"]
    default_index = next(i for i, item in enumerate(loaders, 1) if item["id"] == preferred)
    while True:
        raw = ask("Choose server software by number or name", str(default_index)).lower()
        chosen = None
        if raw.isdigit():
            index = int(raw)
            if 1 <= index <= len(loaders):
                chosen = loaders[index - 1]
        else:
            chosen = next((item for item in loaders if item["id"] == raw or item["name"].lower() == raw), None)
        if chosen is None:
            print("  Pick one of the options shown above.")
            continue
        if not chosen["supported"]:
            print(red(f"  {chosen['name']} is not available for Minecraft {version}."))
            if chosen.get("reason"):
                print(dim("  " + chosen["reason"]))
            continue
        return info, chosen["id"]


def _prompt_java(info: dict) -> str | None:
    major = int(info["java_major"])
    status = java_status(major)
    print()
    if status["found"]:
        print(green(f"  Java {major} found: ") + f"{status['path']} (Java {status['version']})")
        return None
    print(red(f"  Java {major} was not found on this computer."))
    print("  " + status.get("hint", f"Install Java {major}."))
    while True:
        raw = ask("Path to your Java executable (leave empty to cancel)", "", allow_empty=True)
        if not raw:
            raise Abort()
        detected = detect_java(raw)
        if detected and detected["major"] == major:
            print(green(f"  Using {detected['path']} (Java {detected['version']})."))
            return detected["path"]
        if detected:
            print(red(f"  That is Java {detected['major']}, but Minecraft {info['version']} needs Java {major}."))
        else:
            print(red("  That file could not be run as Java. Check the path and try again."))


def _mod_picker(version: str, loader_id: str, section: str) -> list[dict]:
    picks: list[dict] = []
    print(f"\nSearch Modrinth for {section.lower()} that work with Minecraft {version}.")
    print("Press Enter for popular picks, or type 'done' when you have finished.")
    while len(picks) < 12:
        query = ask("Search", "", allow_empty=True)
        if query.lower() in ("done", "d", "q"):
            break
        print("  Searching...")
        try:
            result = modrinth.search(version, loader_id, query, limit=8)
        except PanelError as exc:
            _print_error(exc)
            continue
        hits = result["hits"]
        if not hits:
            print("  No compatible results. Try a different search.")
            continue
        picked_ids = {item["project_id"] for item in picks}
        for index, hit in enumerate(hits, 1):
            mark = green(" [added]") if hit["project_id"] in picked_ids else ""
            print(f"  {index}) {bold(hit['title'])}{mark} - {hit['description'][:88]}")
            print(dim(f"       {hit['downloads']:,} downloads"))
        raw = ask("Add which numbers? (comma separated, Enter to skip)", "", allow_empty=True)
        if not raw:
            continue
        for token in raw.replace(",", " ").split():
            if not token.isdigit():
                print(f"  Ignoring '{token}'.")
                continue
            index = int(token)
            if not 1 <= index <= len(hits):
                print(f"  There is no result {index}.")
                continue
            hit = hits[index - 1]
            if hit["project_id"] in picked_ids:
                print(f"  {hit['title']} is already on your list.")
                continue
            picks.append({"project_id": hit["project_id"], "title": hit["title"]})
            picked_ids.add(hit["project_id"])
            print(green(f"  Added {hit['title']}."))
    if picks:
        print("  Your picks: " + ", ".join(item["title"] for item in picks))
    return picks


def _install_picks(state: AppState, server_id: str, picks: list[dict]) -> None:
    for pick in picks:
        print(f"\n  Installing {pick['title']}...")
        try:
            result = state.install_mod(server_id, pick["project_id"], log=lambda message: print("    - " + message))
        except PanelError as exc:
            print(f"  Could not install {pick['title']}:")
            _print_error(exc)
            continue
        for item in result["installed"]:
            label = "dependency" if item.get("dependency") else "installed"
            print(green(f"    + {item['title']} {item['version_number']} ({label}) -> {item['filename']}"))
        for warning in result["warnings"]:
            print(yellow("    ! " + warning))


def _ensure_ngrok_token(state: AppState) -> bool:
    if state.tunnels.has_token():
        return True
    print("\n  Internet play uses ngrok, which needs a free authtoken.")
    print(f"  Open: {bold(NGROK_TOKEN_URL)}")
    print("  Sign in, copy the authtoken, then paste it here. It stays on this computer.")
    for _ in range(3):
        try:
            token = getpass.getpass("  ngrok authtoken (typing is hidden): ").strip()
        except EOFError:
            return False
        if not token:
            print("  Skipped internet setup.")
            return False
        try:
            state.save_ngrok_token(token)
            print(green("  Token saved locally."))
            return True
        except PanelError as exc:
            _print_error(exc)
    return False


def _ensure_ngrok_binary(state: AppState) -> bool:
    if state.tunnels.is_installed():
        return True
    print("  CraftPanel will download the ngrok agent once (about 10 MB).")
    try:
        state.tunnels.download_portable(log=lambda message: print("  " + message))
        return True
    except PanelError as exc:
        _print_error(exc)
        return False


def _internet_action(state: AppState, server_id: str) -> None:
    server = state.get_server(server_id)
    tunnel = server["tunnel"]
    if tunnel["state"] in ("online", "starting"):
        print(f"\n  Internet play is {tunnel['state']}." + (f" Address: {tunnel['join_address']}" if tunnel["join_address"] else ""))
        if ask_yes_no("Disconnect internet play?", default=True):
            state.stop_tunnel(server_id)
            print(green("  Internet play disconnected."))
        return
    if tunnel.get("error"):
        print(yellow("  Last tunnel error: " + tunnel["error"]))
    if not server["running"]:
        print("\n  Start the server first, then connect it to the internet.")
        return
    print("\n  ngrok gives your server a public hostname:port so friends anywhere can join.")
    print(dim("  On the free plan that address changes whenever you reconnect. Keep this terminal open while playing."))
    if not ask_yes_no("Connect internet play now?", default=True):
        return
    if not _ensure_ngrok_token(state):
        return
    if not _ensure_ngrok_binary(state):
        return
    try:
        state.start_tunnel(server_id)
        print("  Opening the secure tunnel...")
        tunnel = state.tunnels.wait_for_address(server_id, timeout=30)
    except PanelError as exc:
        _print_error(exc)
        return
    if tunnel["state"] == "online":
        print(green("  Internet play is on!"))
        print(f"  Join address: {bold(tunnel['join_address'])}")
        print("  Friends: Multiplayer > Add Server > paste that address.")
    else:
        print(red("  The tunnel could not be opened: ") + (tunnel.get("error") or "ngrok did not answer in time."))


# ------------------------------------------------------------------ guided setup
def guided_setup(state: AppState) -> None:
    print()
    print(bold("Guided server setup"))
    print("I will create the folder, download the software, write the config and show you the join address.")
    print()
    print(bold("Minecraft EULA"))
    print("Running a Minecraft server means accepting Mojang's EULA:")
    print("  " + EULA_URL)
    if not ask_yes_no("Do you agree to the Minecraft EULA?", default=True):
        print("No problem - nothing was installed.")
        return

    name = _prompt_name()
    try:
        version = _prompt_version()
        loader_info, loader_id = _prompt_loader(version)
    except PanelError as exc:
        _print_error(exc)
        print("Could not load the version list. Check your internet connection and try again.")
        return
    definition = catalog.LOADER_BY_ID[loader_id]

    try:
        java_override = _prompt_java(loader_info)
    except Abort:
        print(yellow("\nSetup paused because Java is missing. Install it, then run the guided setup again."))
        return

    total = total_memory_mb()
    default_ram = default_ram_mb(total)
    print(f"\nRAM: this computer has {total} MB of memory.")
    print("Leave some for the system and other apps. 2-4 GB is plenty for a few friends.")
    while True:
        ram_mb = ask_int("RAM for the server in MB", default_ram, 512, max(512, total))
        if ram_mb > total * 0.85:
            print(yellow(f"  That would leave only {total - ram_mb} MB for everything else."))
            if ask_yes_no("  Use that much anyway?", default=False):
                break
        else:
            break

    try:
        default_port = find_available_port(25565, state._managed_ports())  # noqa: SLF001
    except PanelError:
        default_port = 25565
    print("\nPort: friends on your home network can join using localhost:PORT.")
    print("The public internet address is handled later by internet play.")
    while True:
        port = ask_int("Server port", default_port, 1024, 65535)
        if port in state._managed_ports():  # noqa: SLF001
            print(f"  Port {port} is already assigned to another CraftPanel server.")
            continue
        if not port_is_available(port):
            print(f"  Port {port} is currently used by another program. Try another one.")
            continue
        break

    while True:
        motd = " ".join(ask("MOTD (message under the server name)", "A Minecraft Server").split())
        if 1 <= len(motd) <= 120:
            break
        print("  The MOTD must be 1-120 characters.")
    max_players = ask_int("Max players", 20, 1, 10000)
    print("\nOnline mode requires genuine Minecraft accounts, which keeps random griefers out.")
    print("Only turn it off for a private test server.")
    online_mode = ask_yes_no("Require genuine Minecraft accounts (online mode)?", default=True)

    picks: list[dict] = []
    if definition["mod_type"]:
        if ask_yes_no(
            f"\nAdd {definition['section'].lower()} from Modrinth now? "
            "(You can add more or upload your own .jar files later in the web panel.)",
            default=False,
        ):
            picks = _mod_picker(version, loader_id, definition["section"])
    auto_start = ask_yes_no("\nStart the server as soon as installation finishes?", default=True)

    print("\n" + "-" * 64)
    print(f"  Name:       {name}")
    print(f"  Software:   {definition['name']} for Minecraft {version}  ({loader_info['loaders'][next(i for i, x in enumerate(loader_info['loaders']) if x['id'] == loader_id)]['detail']})")
    print(f"  RAM:        {ram_mb} MB")
    print(f"  Port:       {port}")
    print(f"  MOTD:       {motd}")
    print(f"  Max players:{max_players:>4}")
    print(f"  Online mode:{'yes' if online_mode else 'no'}")
    if picks:
        print("  Extras:     " + ", ".join(item["title"] for item in picks))
    if java_override:
        print(f"  Java:       {java_override}")
    print(f"  Folder:     {state.servers_dir / '...'}")
    print("-" * 64)
    if not ask_yes_no("Install this server now?", default=True):
        print("Cancelled. Nothing was installed.")
        return

    payload = {
        "name": name,
        "version": version,
        "loader": loader_id,
        "ram_mb": ram_mb,
        "port": port,
        "motd": motd,
        "max_players": max_players,
        "online_mode": online_mode,
        "java_override": java_override,
        "agree_eula": True,
    }
    print("\nInstalling. Forge and NeoForge can take a few minutes on the first run...\n")
    try:
        server = state.create_server(payload, log=lambda message: print("  - " + message))
    except PanelError as exc:
        _print_error(exc)
        return
    server_id = server["id"]
    print(green("\nServer installed!"))
    print(f"  Folder: {server['server_dir']}")
    print(f"  Launch: {server['loader_name']} {server['version']} ({server['loader_detail']})")

    if picks:
        print("\nAdding your Modrinth picks...")
        _install_picks(state, server_id, picks)

    if not auto_start:
        print("\nAll set. Start it from this menu or from the web panel.")
        return

    if not _start_cli(state, server_id):
        return

    print("\nWant friends outside your home network to join? CraftPanel can open an ngrok tunnel.")
    if ask_yes_no("Set up internet play now?", default=False):
        if _ensure_ngrok_token(state) and _ensure_ngrok_binary(state):
            try:
                state.start_tunnel(server_id)
                print("  Opening the secure tunnel...")
                tunnel = state.tunnels.wait_for_address(server_id, timeout=30)
            except PanelError as exc:
                _print_error(exc)
            else:
                if tunnel["state"] == "online":
                    print(green("  Internet play is on!"))
                    print(f"  Join address: {bold(tunnel['join_address'])}")
                    print("  Friends: Multiplayer > Add Server > paste that address.")
                else:
                    print(red("  The tunnel could not be opened: ") + (tunnel.get("error") or "ngrok did not answer in time."))
    print("\nTip: run './craftpanel web' for the full control panel - console, mods, uploads, settings and backups.")


# ----------------------------------------------------------------- manage server
def _console_attach(state: AppState, server_id: str) -> None:
    runtime = state.runtime(server_id)
    snapshot = runtime.snapshot_logs(since=0, limit=25)
    for entry in snapshot["lines"]:
        print(entry["text"])
    last_seq = snapshot["last_seq"]
    if not runtime.is_alive():
        print(dim("\n(The server is not running. Start it to see live output.)"))
        return
    print(dim("\nLive console. Type a command and press Enter. Type :back to detach (the server keeps running)."))
    while True:
        snapshot = runtime.snapshot_logs(since=last_seq, limit=300)
        for entry in snapshot["lines"]:
            print(entry["text"])
            last_seq = entry["seq"]
        if not runtime.is_alive():
            snapshot = runtime.snapshot_logs(since=last_seq, limit=300)
            for entry in snapshot["lines"]:
                print(entry["text"])
            print(dim("\n(The server stopped.)"))
            break
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 0.25)
        except (OSError, ValueError, KeyboardInterrupt):
            print()
            break
        if not ready:
            continue
        try:
            line = sys.stdin.readline()
        except KeyboardInterrupt:
            print()
            break
        if line == "":
            break
        command = line.strip()
        if not command:
            continue
        if command in (":back", ":quit", "/back"):
            break
        try:
            runtime.command(command)
        except PanelError as exc:
            print(red("  " + exc.message))


def _send_command_cli(state: AppState, server_id: str) -> None:
    runtime = state.runtime(server_id)
    if not runtime.is_alive():
        print("\n  The server is not running. Start it first.")
        return
    command = ask("\nCommand to send (for example: list, say hello, op Steve)", "", allow_empty=True)
    if not command:
        return
    before = runtime.snapshot_logs(since=0, limit=1)["last_seq"]
    try:
        runtime.command(command)
    except PanelError as exc:
        _print_error(exc)
        return
    time.sleep(0.8)
    snapshot = runtime.snapshot_logs(since=before, limit=60)
    for entry in snapshot["lines"]:
        print("  " + entry["text"])


def _change_ram_cli(state: AppState, server_id: str) -> None:
    server = state.get_server(server_id)
    total = total_memory_mb()
    print(f"\nThis computer has {total} MB of RAM. The server currently uses {server['ram_mb']} MB.")
    ram_mb = ask_int("New RAM in MB", int(server["ram_mb"]), 512, max(512, total))
    try:
        updated = state.update_server(server_id, {"ram_mb": ram_mb})
    except PanelError as exc:
        _print_error(exc)
        return
    if "ram_mb" not in updated["changed"]:
        print("  RAM was already set to that value.")
    elif updated["restart_required"]:
        print(green(f"  RAM saved: {ram_mb} MB.") + " Restart the server to apply it.")
    else:
        print(green(f"  RAM saved: {ram_mb} MB. It will be used on the next start."))


def manage_server(state: AppState, server_id: str) -> None:
    while True:
        try:
            server = state.get_server(server_id)
        except PanelError as exc:
            _print_error(exc)
            return
        status = server["status"]
        status_text = green("running") if status == "running" else (
            yellow(status) if status in ("starting", "stopping") else red(status) if status == "crashed" else dim(status)
        )
        tunnel = server["tunnel"]
        tunnel_text = (
            green(tunnel["join_address"]) if tunnel["state"] == "online" and tunnel["join_address"]
            else yellow("opening...") if tunnel["state"] == "starting"
            else red(tunnel["error"]) if tunnel["state"] == "failed" and tunnel["error"]
            else dim("not connected")
        )
        players = ", ".join(server["players"]) if server["players"] else "no one"
        print("\n" + "-" * 64)
        print(f"  {bold(server['name'])}  {dim('[' + server['id'] + ']')}")
        print(f"  {server['loader_name']} {server['version']} ({server['loader_detail']})")
        print(f"  Status:    {status_text}" + (f"  |  Players: {players}" if status in ("running", "starting") else ""))
        if server.get("last_error") and status in ("stopped", "crashed"):
            print("  Last note: " + yellow(server["last_error"]))
        print(f"  Local:     {cyan(server['local_address'])}")
        print(f"  Internet:  {tunnel_text}")
        print(f"  RAM:       {server['ram_mb']} MB  |  Folder: {server['server_dir']}")
        print("-" * 64)
        print("  1) Start server")
        print("  2) Stop server")
        print("  3) Restart server")
        print("  4) Open live console")
        print("  5) Send a command")
        print(f"  6) Internet play (ngrok) - {'disconnect' if tunnel['state'] in ('online', 'starting') else 'connect'}")
        print("  7) Change RAM")
        print(f"  8) {server['section']} folder")
        print("  9) Back to main menu")
        default = "4" if status == "running" else "1" if status in ("stopped", "crashed") else "2"
        choice = ask("Choose an action", default)
        if choice in ("1", "start"):
            if status in ("starting", "running"):
                print("  The server is already running.")
            else:
                _start_cli(state, server_id)
        elif choice in ("2", "stop"):
            if status in ("stopped", "crashed"):
                state.tunnels.stop(server_id, wait=True)
                print("  The server is not running.")
            else:
                _stop_cli(state, server_id)
        elif choice in ("3", "restart"):
            if status in ("starting", "running", "stopping"):
                _restart_cli(state, server_id)
            else:
                _start_cli(state, server_id)
        elif choice in ("4", "console"):
            _console_attach(state, server_id)
        elif choice in ("5", "command"):
            _send_command_cli(state, server_id)
        elif choice in ("6", "internet", "tunnel"):
            _internet_action(state, server_id)
        elif choice in ("7", "ram"):
            _change_ram_cli(state, server_id)
        elif choice in ("8", "mods"):
            if not server.get("mod_kind"):
                print("\n  Vanilla servers do not load mods or plugins. Use the web panel for datapacks in world/datapacks.")
                continue
            folder = Path(server["server_dir"]) / server["mod_kind"]
            folder.mkdir(exist_ok=True)
            files = sorted(path.name for path in folder.glob("*.jar*") if path.is_file())
            print(f"\n  {server['section']} folder: {folder}")
            if files:
                print("  Files: " + ", ".join(files))
            else:
                print("  No files yet.")
            print("  Install from Modrinth or upload your own .jar files in the web panel (./craftpanel web).")
        elif choice in ("9", "back", "b", "q"):
            return
        else:
            print("  Please choose 1-9.")


# ----------------------------------------------------------------------- doctor
def doctor(state: AppState) -> None:
    print("\n" + bold("CraftPanel doctor"))
    print()
    writable = os.access(state.data_dir, os.W_OK)
    print(f"  Data folder : {state.data_dir} ({'writable' if writable else red('NOT writable')})")
    print(f"  Python      : {platform.python_version()} ({sys.executable})")
    print(f"  System      : {platform.system()} {platform.machine()} | {total_memory_mb()} MB RAM")
    print()
    print(bold("  Java runtimes found"))
    javas = available_javas()
    if javas:
        for item in javas:
            print(f"    - Java {item['major']} ({item['version']}): {item['path']}")
    else:
        print(red("    None found. CraftPanel needs a Java runtime to run servers."))

    versions_ok = False
    latest = None
    print()
    print(bold("  Online services"))
    try:
        versions = catalog.get_versions()
        versions_ok = True
        latest = versions["latest"]
        print(green(f"    Minecraft version list: OK (latest release {latest}, {len(versions['releases'])} releases)"))
    except PanelError as exc:
        print(red("    Minecraft version list: FAILED - " + exc.message))
    try:
        http_json("https://api.modrinth.com/v2/tag/game_version", timeout=10)
        print(green("    Modrinth mod/plugin search: OK"))
    except PanelError as exc:
        print(red("    Modrinth: FAILED - " + exc.message))

    if latest:
        major = catalog.required_java_major(latest)
        status = java_status(major)
        print()
        print(bold(f"  Java for the latest release ({latest})"))
        if status["found"]:
            print(green(f"    Java {major} ready: {status['path']} (Java {status['version']})"))
        else:
            print(red(f"    Java {major} is missing."))
            print("    " + status.get("hint", java_install_hint_fallback(major)))

    print()
    print(bold("  Internet play (ngrok)"))
    binary = state.tunnels.binary_path()
    if binary:
        print(f"    Agent: installed ({binary})")
    else:
        arch = platform_tag()
        if arch in ("amd64", "arm64", "arm", "386"):
            print("    Agent: not installed yet (CraftPanel can download it automatically)")
        else:
            print(yellow(f"    Agent: not installed and no automatic download for CPU '{arch}'. Install ngrok v3 from ngrok.com/download."))
    if state.tunnels.has_token():
        print("    Authtoken: saved")
    else:
        print("    Authtoken: not set (optional; needed for internet play)")
        print("    Get one here: " + NGROK_TOKEN_URL)

    print()
    print(bold("  Phones and other computers on your network"))
    if shutil.which("firewall-cmd"):
        print("    Firewall: firewalld detected. If your phone cannot connect, run:")
        print("      sudo firewall-cmd --add-port=8765/tcp --permanent && sudo firewall-cmd --reload")
        print("      sudo firewall-cmd --add-port=25565/tcp --permanent && sudo firewall-cmd --reload")
    elif shutil.which("ufw") and "active" in _capture(["ufw", "status"]).lower():
        print("    Firewall: ufw is active. If your phone cannot connect, run:")
        print("      sudo ufw allow 8765/tcp && sudo ufw allow 25565/tcp")
    else:
        print("    No firewall manager found. Open ports 8765 (panel) and 25565 (game) if other devices cannot connect.")
    print()
    if not versions_ok:
        print(red("  Some online services are unreachable. Check your internet connection and try again."))
    elif latest and not java_status(catalog.required_java_major(latest))["found"]:
        print(red("  Install the missing Java version above, then run the guided setup."))
    else:
        print(green("  Everything needed to create a server is ready."))


def _capture(command: list[str]) -> str:
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=5)
        return result.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def java_install_hint_fallback(major: int) -> str:
    return f"Install Java {major} or point CRAFTPANEL_JAVA_{major} at its executable."


# ------------------------------------------------------------------- entrypoints
def list_servers_command(state: AppState) -> None:
    servers = state.list_servers()
    if not servers:
        print("No servers yet. Run './craftpanel' and choose guided setup to create one.")
        return
    print()
    print(f"  {'NAME':<24} {'ID':<22} {'SOFTWARE':<14} {'VERSION':<9} {'STATUS':<10} ADDRESS")
    for server in servers:
        print(
            f"  {server['name'][:24]:<24} {server['id'][:22]:<22} "
            f"{server['loader_name'][:14]:<14} {str(server['version'])[:9]:<9} "
            f"{server['status'][:10]:<10} {server['local_address']}"
        )
    print()


def interactive_menu(state: AppState) -> int:
    while True:
        _print_banner(state)
        print("  1) Create a new server (guided setup)")
        print("  2) Manage an existing server")
        print("  3) Open the web panel (console, mods, uploads, settings, backups)")
        print("  4) Check Java and internet setup")
        print("  5) Quit")
        servers = state.list_servers()
        default = "1" if not servers else "2"
        choice = ask("Choose an option", default).lower()
        if choice in ("1", "new", "create", "setup"):
            guided_setup(state)
        elif choice in ("2", "manage"):
            server_id = _select_server(state, "Manage which server?")
            if server_id:
                manage_server(state, server_id)
        elif choice in ("3", "web", "panel"):
            from .web import run_web

            run_web(state, host="0.0.0.0", port=8765, open_browser=True)
            return 0
        elif choice in ("4", "doctor", "check"):
            doctor(state)
        elif choice in ("5", "q", "quit", "exit"):
            with state._lock:  # noqa: SLF001
                any_running = any(runtime.is_alive() for runtime in state._runtimes.values())
            if any_running:
                print("  Stopping running servers cleanly before quitting...")
            state.shutdown()
            print("Bye!")
            return 0
        else:
            print("  Please choose 1-5.")


def import_token_for_session(state: AppState, explicit: str | None) -> None:
    """Pick up the ngrok token from a file next to the program (or the given file)."""
    from .tokens import import_ngrok_token

    project_root = Path(__file__).resolve().parents[2]
    search = [project_root, Path.cwd(), state.data_dir]
    try:
        used = import_ngrok_token(state, explicit=explicit, search_dirs=search)
    except PanelError as exc:
        print(red("Error: ") + exc.message)
        return
    if used:
        print(green("ngrok authtoken loaded from ") + used + dim(" (saved for internet play)"))


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--data-dir",
        default=argparse.SUPPRESS,
        help="Where servers and settings are stored (default: ~/.craftpanel)",
    )
    common.add_argument(
        "--ngrok-token-file",
        default=argparse.SUPPRESS,
        help="Read the ngrok authtoken from this text file (first line is used)",
    )
    parser = argparse.ArgumentParser(
        prog="craftpanel",
        description="CraftPanel - guided Minecraft server installer and local web panel.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"CraftPanel {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    web = sub.add_parser("web", parents=[common], help="Run the local web control panel")
    web.add_argument("--host", default="0.0.0.0", help="Interface to listen on (default: 0.0.0.0 = all, so phones on your Wi-Fi can connect)")
    web.add_argument("--local-only", action="store_true", help="Only accept connections from this computer")
    web.add_argument("--port", type=int, default=8765, help="Panel port (default: 8765)")
    web.add_argument("--no-open", action="store_true", help="Do not open the browser automatically")
    sub.add_parser("menu", parents=[common], help="Open the guided terminal menu (default)")
    sub.add_parser("setup", parents=[common], help="Run the guided setup, then the menu")
    sub.add_parser("list", parents=[common], help="List installed servers")
    sub.add_parser("doctor", parents=[common], help="Check Java, network services and ngrok")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = getattr(args, "data_dir", None)
    command = args.command or "menu"
    state: AppState | None = None
    try:
        state = AppState(data_dir)
        import_token_for_session(state, getattr(args, "ngrok_token_file", None))
        if command == "web":
            from .web import run_web

            run_web(state, host="127.0.0.1" if args.local_only else args.host, port=args.port, open_browser=not args.no_open)
            return 0
        if command == "list":
            list_servers_command(state)
            return 0
        if command == "doctor":
            doctor(state)
            return 0
        if command == "setup":
            guided_setup(state)
            return interactive_menu(state)
        return interactive_menu(state)
    except Abort:
        print("\nCancelled.")
        return 130
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130
    except PanelError as exc:
        _print_error(exc)
        return 1
    except OSError as exc:
        print(red("Error: ") + str(exc))
        return 1
    finally:
        if state is not None:
            state.shutdown()
