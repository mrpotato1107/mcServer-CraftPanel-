# CraftPanel

CraftPanel runs Minecraft servers on a Linux computer and lets you manage them from any device
on your network (or the internet) through a web portal. It installs the server software, handles
Java, mods and plugins, game rules and the server settings, makes backups, shows the live console, and
can publish the server to friends outside your network.

This document describes how the project works **as it is now**, and how to change it. Read the
sections in order the first time; later you can jump straight to *Maintenance*.

Contents

1. [Quick start](#1-quick-start)
2. [First-time setup from the web portal](#2-first-time-setup-from-the-web-portal)
3. [What each part of the portal does](#3-what-each-part-of-the-portal-does)
4. [Reaching the portal and the server from outside](#4-reaching-the-portal-and-the-server-from-outside)
5. [Mods: updates, compatibility, fixes and backups](#5-mods-updates-compatibility-fixes-and-backups)
6. [Where data lives on disk](#6-where-data-lives-on-disk)
7. [How the code is organised](#7-how-the-code-is-organised)
8. [Important behaviour and design decisions](#8-important-behaviour-and-design-decisions)
9. [Maintenance: how to change things](#9-maintenance-how-to-change-things)
10. [Testing](#10-testing)
11. [Troubleshooting](#11-troubleshooting)
12. [Security notes](#12-security-notes)
13. [Known limitations](#13-known-limitations)

---

## 1. Quick start

Requirements: Linux, **Python 3.10 or newer**, internet access while installing. Nothing else is
needed: Java, ngrok and the tunnel agent are downloaded by the panel into its own folder. No
distribution packages and no root access are required.

```bash
python craftpanel            # terminal menu (create, start, stop, console, doctor)
python craftpanel web        # the web portal, at http://localhost:8765 (opens a browser)
python craftpanel doctor     # checks Python, Java, internet access and the firewall
python craftpanel list       # lists the servers
```

`craftpanel` is a Python script. `python craftpanel.py …` does the same. Options: `--data-dir DIR`
(where everything is stored, default `~/.craftpanel` or `$CRAFTPANEL_HOME`), `--ngrok-token-file FILE`,
and for `web`: `--port N`, `--host ADDR`, `--local-only` (only accept this computer), `--no-open`.

Keep the terminal running while you use the portal: closing it (or pressing Ctrl+C) stops the panel
**and every running server**, after saving the worlds.

## 2. First-time setup from the web portal

The intended setup: the server computer runs the script, and everything else happens from your own PC.

1. On the server computer: `python craftpanel web`. The terminal prints:
   - *Open on this computer* (for example `http://localhost:8765`),
   - *Open on your phone* (for example `http://192.168.1.20:8765`, the same Wi-Fi),
   - a **setup code** (six hex characters).
2. On your PC (or phone), open the address. The first screen asks for the **setup code** and a new
   **panel password** (at least 8 characters). The code is only valid until the password is set;
   after that, every device logs in with the password (sessions last 30 days).
3. In the portal, do the rest:
   - **Java**: the home page shows *Install Java 21 / 25 for me* if a runtime is missing. Java is
     downloaded (Eclipse Temurin, about 200 MB) into CraftPanel's own folder. The wizard also offers it.
   - **Servers**: *+ New server* opens the wizard (section 3).
   - **Internet play** (optional, section 4): install ngrok from the same tab, paste an authtoken.
   - **Outside access** to the portal (optional, section 4): *Turn on outside access* on the home page.
4. Check the server computer's firewall if other devices cannot connect: `python craftpanel doctor`
   prints the command for firewalld or ufw. Ports used: **8765** (the portal), **25565** and up (the
   Minecraft servers, one per server), **4040+** (ngrok's local API, chosen automatically).

## 3. What each part of the portal does

### Home
- Server cards (status, version, address, players) and *+ New server*.
- *This computer*: memory, Java runtimes, and buttons to install missing Java.
- *Panel access*: the phone address, *Turn on outside access* (section 4), *Log out*, and
  *Change the panel password*.

### New server (wizard)
Steps, each validated before *Next*:
1. **Name & version**: the Minecraft release (popular versions first; *show all releases* for old ones).
2. **Server software**: Vanilla, Paper, Purpur (plugins); Fabric, NeoForge, Forge (mods). Only
   software that exists for the chosen version is enabled. Shows the Java version needed; if Java is
   missing you can download it here.
3. **Memory & network**: memory (a slider with a warning when it would starve the computer), the port
   (*Find a free port*), MOTD, max players, online mode (genuine Minecraft accounts only).
4. **World & gameplay**: game mode, difficulty, PvP, hardcore, spawn protection, Nether, mob spawning,
   view and simulation distance, world type and seed, and more (section 8.3 explains which ones apply
   only to new worlds).
5. **Game rules**: the common game rules (keep inventory, day/night cycle, mob griefing, etc.) with
   Minecraft's defaults.
6. **Mods & plugins** (mod/plugin loaders only): search Modrinth; picks are installed after the server.
7. **Review & install**: accept the EULA, choose whether to start immediately. Installation runs in the
   background; the log shows each step. You can leave the page while it runs.

### Server page (each server)
Header: status (Running / Starting / Stopping / Stopped / Crashed), **Start / Stop / Restart**, the
address on this computer (`localhost:port`), the address for your Wi-Fi, the address for friends
outside your network (ngrok, shown when internet play is on). It refreshes every 2 seconds.

Tabs:
- **Console**: live output (refreshes each second), commands, quick buttons. Lines are colour-coded
  (commands, warnings, errors). The panel's own messages appear in `[CraftPanel]` lines.
- **Players**: whitelist (on/off, add, remove), banned players (ban with reason, unban), banned IP
  addresses, and who is online with quick *Whitelist* and *Ban* buttons. Changes are written to the
  server's files when it is stopped, and sent as console commands when it runs (so a ban kicks the
  player at once). Usernames are checked against Mojang when online mode is on.
- **Mods**: *Mod updates & compatibility* (section 5); installed mods/plugins with enable/disable and
  remove; upload your own `.jar` files; search Modrinth and install (with dependencies). Changing mods
  requires the server to be stopped.
- **Backups**: create a world backup (stop the server first), download, delete. Mod backups created by
  updates appear here too.
- **Internet play**: the three steps for ngrok (section 4) and the ngrok agent log for troubleshooting.
- **Settings**: name, memory, max players, MOTD, port, online mode, Java path; **Gameplay & world**
  (every setting the server's `server.properties` has that CraftPanel knows about); **Game rules**; the
  folder and Java in use; and deleting the server (type its name to confirm).

Settings and game rules are **read from the server**, not from the panel's copy: while the server runs
they are queried through the console; while it is stopped they are read from the world file. Rules set
while the server is stopped are *pending* and applied at the next start (the page says so).

## 4. Reaching the portal and the server from outside

There are three separate things, each with its own switch:

**a) The portal on your phone (same Wi-Fi).** The panel listens on all interfaces by default. Use the
phone address the terminal prints. Needs the firewall port open (see doctor).

**b) The portal from anywhere (no card, no account).** Home page → *Turn on outside access*. The panel
downloads Cloudflare's `cloudflared` (about 40 MB, once) into its folder and starts a *quick tunnel*:
you get an `https://<random-words>.trycloudflare.com` address. The address changes each time it is
turned on. The portal's password still protects it. Cloudflare's quick tunnels are for this kind of use;
they have no uptime guarantee.

**c) Minecraft for friends outside your network (ngrok).** Minecraft is a TCP protocol, so the panel
runs `ngrok tcp <server port>`. Steps (the Internet play tab shows them, with copy buttons):
1. **Install ngrok.** The tab shows the official commands for Debian/Ubuntu, macOS and Windows. Or press
   *Download ngrok for me*: the panel downloads the agent into its folder (no root needed). Press
   *Check again* after installing.
2. **Authtoken.** Paste your ngrok authtoken (from `dashboard.ngrok.com/get-started/your-authtoken`).
   It is stored in the panel's `config.json` (owner-only permissions). The file `ngrok token` next to the
   program is also imported automatically, if present (development convenience).
3. **Payment method.** ngrok's free plan only allows TCP tunnels after a payment method is added
   (`dashboard.ngrok.com/settings#id-verification`); ngrok says the card is not charged. Without it, the
   tab shows ngrok's refusal in plain words.
4. **Turn on internet play** (the server must be running). The panel starts
   `ngrok tcp <port> --config <data>/ngrok.yml --log stdout --log-format json` and reads the public address
   from ngrok's local API (`http://127.0.0.1:<api port>/api/endpoints`).
5. Friends add the shown address (for example `2.tcp.eu.ngrok.io:10057`) in Multiplayer > Add Server.
   The address **changes every time the tunnel restarts**; the portal header always shows the current one.

Only one ngrok tunnel runs at a time (the free plan allows one agent session).

`ngrok http …` does not work for Minecraft (it carries web traffic only).

## 5. Mods: finding, installing, updates, compatibility, fixes and backups

### 5a. The Modrinth browser
The same component is used by the Mods tab and by the creation wizard. It has:

- **Mods / Plugins** and **Modpacks** tabs (the first is named after the server: Mods for Fabric, NeoForge
  and Forge; Plugins for Paper and Purpur).
- A search box (Enter or *Search*). An empty search lists the most downloaded items.
- **Genres**: the Modrinth categories for the selected kind (adventure, optimization, magic, utility, ...).
  Click several to combine them: any of the selected genres matches. Loader names (fabric, forge, ...) are
  not genres; the server's loader is always applied separately.
- **Server side only** (on by default): hides projects Modrinth marks as `server_side = unsupported`, so client-only
  mods such as Sodium or Iris are hidden. Turn it off to see everything.
- **Only for Minecraft <version>** (on by default): only projects that support the server's Minecraft version.
- Each result shows its server side (`server: required`, `optional` or `unknown`), downloads and author.
  *Show more* loads the next page.

The filters are kept while you move between pages and between redraws (per server, in the browser session).

Installing a mod checks compatibility (version, loader), installs its required dependencies, and refuses
client-only mods. Installing a **modpack** is described in section 5c.

### 5b. Updates and compatibility
*Mods → Mod updates & compatibility* → **Check for updates** (it also runs when the tab opens).

How a jar is identified: CraftPanel computes each jar's SHA-1 hash and asks Modrinth which version it is
(`POST /v2/version_files`), then asks for the newest version compatible with the server's Minecraft version
and loader (`POST /v2/version_files/update`). So mods you uploaded yourself are checked too.

Checks, per mod:
- **Update available** (a newer compatible version exists), **up to date**, **no version for this setup**
  (nothing for your Minecraft version and loader yet), **not on Modrinth** (can't be checked).
- **Required dependencies** that are not installed → fix *Install <dependency>* (installs it with its
  own dependencies).
- **Conflicts**: Modrinth marks a mod as incompatible with one that is installed → reported; you remove one.
- **Java**: a Fabric mod whose metadata asks for a newer Java than the server uses → fix *Use Java N* (sets the
  server to that Java; CraftPanel installs it if needed, about 200 MB, once).
- **Metadata requirements** read from the jar itself: `fabric.mod.json` (`depends`) for Fabric, and
  `mods.toml` / `neoforge.mods.toml` for Forge/NeoForge. Checked: the Fabric Loader version (fix: *Upgrade
  loader*, which replaces the Fabric launcher jar with the newest one for your Minecraft version, keeping a
  `.previous` copy), the Minecraft version range, and required mod ids that are not installed.
- Version ranges understand `>=`, `<`, `~`, `^`, `||` and `1.21.x` wildcards (`version_satisfies` in `modcheck.py`).

**Update** (*Update N compatible mod(s)*): only mods with **no problems** are updated. Each update
replaces the old file with the new one (the old file is removed; for mods installed from Modrinth the
tracked entry is replaced). Before any change, the whole mods folder is zipped to
`backups/mods-backup-<time>.zip` (with `craftpanel-server.json` recording the versions).
The server must be stopped.

**Fixes** change one thing at a time, each after a backup: *Install <dependency>*, *Use Java N*,
*Upgrade loader* (Fabric only). For Forge/NeoForge loader changes, create a new server with the newer loader.

**Sorting** (browser, top right): most followed (Modrinth has no star rating; followers are the closest measure),
most downloads (default without a search term), recently updated, newest, and best match (default with a search term).

**Automatic recovery** (`autofix.py`): when a server stops unexpectedly, CraftPanel reads the log and:
- turns off a mod that fails while loading (the file is kept as `.disabled`);
- installs a library a mod is missing from Modrinth, or, if that is not possible or was already turned off, turns off the mod that needs it;
- switches the server to a newer Java when a mod requires it.
It restarts the server, records every change in `auto_repairs` (shown as a notice on the Mods tab), and stops after
10 rounds. Recovery is only as good as the log: a turned-off mod may remove a feature the pack relies on.

### 5c. Modpacks
A modpack is a `.mrpack` file (a zip with `modrinth.index.json`). CraftPanel installs only what a **server**
needs (`modpack.py`):

1. **Server files**: each file in the index says whether the server needs it (`env.server`). Files marked
   `unsupported` on the server are client-only and are not installed.
2. **Required dependencies**: the required dependencies of the server files are followed on Modrinth. A library the
   pack marks as client-only that a server mod needs (for example Athena for CobbleFurnies) is added from the pack;
   anything missing from the pack is fetched from Modrinth as a normal server mod. Optional dependencies are not added.
3. **Configuration** (`overrides/`, then `server-overrides/`, which wins) is copied into the server folder.
   Client-only items are skipped (options.txt, shader and resource packs, saves, screenshots, logs). Jars inside
   `overrides/` are skipped too, because the index does not say which side they belong to.
4. **Protected files** are never replaced by a pack: server.properties, eula.txt, the access lists, the server jar.
5. **Java**: the mods' metadata is read. If a mod needs a newer Java than the server uses, the server switches to that
   Java (installed from the portal if needed).
6. **Loader**: if the pack needs a newer Fabric Loader than the server has, the summary warns; use *Upgrade loader*.
7. **Safety**: the pack must be for the server's Minecraft version. Every file is checked against the SHA-512 or SHA-1
   from the index, and downloads come only from Modrinth's CDN (or GitHub). If a file fails, the files written by that
   run are removed. Existing mods are backed up (`mods-backup-*.zip`) first.

How to use: Mods tab (or the wizard) → *Modpacks* → pick one → *Install modpack*. It runs in the background with a
log, and the server must be stopped. The server record then holds the installed pack (`modpack` in `server.json`).
Installing the same pack again is a reinstall, which backs up the mods first.

## 6. Where data lives on disk

Everything is under the data folder: `~/.craftpanel` by default (`--data-dir` or `$CRAFTPANEL_HOME`
changes it). Nothing is written elsewhere except the Java runtime and tunnel agents, which go under it too.

```
<data>/
  config.json          panel settings: the ngrok authtoken
  ngrok.yml            ngrok config the panel writes (contains the token; owner-only)
  auth.json            panel password hash (PBKDF2-SHA256, salted, 200k iterations)
  sessions.json        hashed login sessions (expire after 30 days)
  bin/                 downloaded tools: ngrok, cloudflared
  java/jdk-21/, jdk-25/   Java runtimes installed from the portal
  tmp/                 temporary upload files (files older than an hour are removed at startup)
  servers/<server-id>/
    server.json        the panel's record of the server (see below)
    server.properties  the server's own settings file (read and written by CraftPanel)
    eula.txt           accepted EULA (written when you agree in the wizard)
    world/             the world (level.dat holds the game rules)
    mods/ or plugins/  jars (Fabric/Forge/NeoForge: mods; Paper/Purpur: plugins)
    whitelist.json, banned-players.json, banned-ips.json   access lists (the server's own format)
    user_jvm_args.txt  memory flags for Forge/NeoForge (written by CraftPanel)
    server.jar or the Forge/NeoForge launch files, libraries/, versions/ ...
    backups/           world-backup-*.zip and mods-backup-*.zip
    logs/
      latest.log       the server's own log (Minecraft writes it)
      craftpanel-console.log   everything printed in the console, plus CraftPanel's [CraftPanel] lines
                               (starts, stops and their reasons). Rotated at 5 MB.
```

`server.json` (the panel's record; a modpack install adds `modpack`, with the project, version and server file count): `id, name, version, loader, loader_name, loader_version, loader_detail,
kind, mod_kind, created_at, ram_mb, port, motd, max_players, online_mode, java_major, java_override,
launch` (how the server is started: `{type: jar|run_sh, file}`), `installed_mods` (tracked Modrinth
installs), `gamerules_pending` (rules waiting for the next start), `gamerule_style` / `gamerule_unsupported`
/ `gamerule_names_for` (what the server's version accepts, see 8.2), and `properties` is not stored
(the file is the source of truth).

Back up the **data folder** to keep everything; back up a single server by its folder or with the
portal's Backups tab (world only).

## 7. How the code is organised

```
craftpanel                  launcher script (Python). Sets up sys.path and calls craftpanel_app.cli.main
craftpanel.py               the same launcher under the other name
src/craftpanel_app/
  __main__.py               python -m craftpanel_app
  cli.py                    terminal menu, guided setup, `doctor`, `list`, and the argument parser
  web.py                    HTTP server and JSON API (PanelHandler), login gate, security checks, run_web()
  state.py                  AppState: the single object that owns servers, runtimes, tunnels, auth, jobs,
                            backups, mods and properties. Every API call goes through it
  server_proc.py            ServerRuntime: starts/stops one Java process, reads its output, the console
                            buffer, the readiness check ("Done"), applies pending game rules
  installer.py              downloads and installs the server software for a version + loader
  catalog.py                what is available: Mojang versions, Paper/Purpur/Fabric/Forge/NeoForge builds
  modrinth.py               Modrinth search (kind, genres, server-side and version filters), the genre list,
                            and install plans for mods and plugins (with dependencies and checks)
  modcheck.py               mod update checks, compatibility rules (version, loader, Java, dependencies),
                            updates, fixes, mod backups, the Fabric/Forge metadata reader
  modpack.py                modpack (.mrpack) install: server-side file selection, dependency completion,
                            overrides, Java, safe downloads and rollback
  tunnel.py                 ngrok: install check, portable download, config, start/stop, address, log
  remote.py                 Cloudflare quick tunnel for the portal (outside access)
  auth.py                   panel password, setup code, sessions, cookies
  access.py                 whitelist, banned players, banned IPs (files + console commands)
  properties.py             schema of server.properties settings (types, ranges, restart needs)
  gamerules.py              the common game rules (ids, labels, defaults, validation, command lines)
  gamerule_names.py         how this server's version names its game rules (camelCase vs 26.x names)
  settings_sync.py          reads the real game rules / settings (live via console, or from level.dat)
  nbt.py                    minimal NBT reader for level.dat
  javainstall.py            downloads Eclipse Temurin Java 21/25 into the data folder
  tokens.py                 imports an ngrok token from a text file
  util.py                   errors, HTTP helpers, downloads with hash checks, Java discovery, ports,
                            server.properties read/write, LAN address
  static/index.html         the single page
  static/app.js            the whole web interface (no framework; builds the DOM with h(...))
  static/style.css          the style
```

### Request flow
Browser → `GET/POST /api/...` → `web.PanelHandler._dispatch` (checks Host and Origin headers, the login
session for everything except `/api/health` and `/api/auth/*`) → `_route` / `_route_get` / `_route_post` /
`_route_patch` / `_route_delete` → a method on `AppState` (or a module such as `modcheck`) → JSON reply.
Errors are `PanelError` subclasses (`ValidationError` 400, `NotFoundError` 404, `ConflictError` 409,
`UnsupportedError` 422, `ExternalServiceError` 502, `LoginRequired` 401) and the message shown to the user
is the exception's text.

### Threads
- The HTTP server runs a thread per request (`ThreadingHTTPServer`).
- Each running server has a reader thread (its output) and a watchdog for stopping.
- Long jobs (installing a server, downloading Java, the ngrok/cloudflared downloads, the loader upgrade)
  run in background threads and are polled by the page (`/api/jobs/<id>`, `/api/java`, `/api/ngrok`).
- The live game-rule read runs in a background thread; the page never waits for it (section 8.2).

### Front end
`app.js` is one file of plain JavaScript. The helper `h(tag, props, ...children)` builds elements; text is
always inserted as text (never HTML). Each view is a function returning a DOM node; `render()` swaps the
main area. Polling uses *scopes* (`makeScope`) so timers stop when you leave a page. Controls the user
is editing are never overwritten by polling (`dirty` sets and `document.activeElement` checks).
Styles are in `style.css`. The page uses no external scripts or fonts (the Content-Security-Policy allows only the panel's own files and Modrinth's icon CDN).

## 8. Important behaviour and design decisions

### 8.1 Settings are read from the server, not trusted from the panel
The panel's `server.json` does not store world settings. `server.properties` (for server settings) and the
world's `level.dat` / the running server (for game rules) are the truth. Changes made in the console or
by editing files are shown after the next poll.

### 8.2 Game rules and Minecraft version differences
Minecraft 1.21 uses names like `keepInventory`; Minecraft 26.x renamed them (`keep_inventory`,
`advance_time`, `spawn_mobs`, …) and removed some (for example `doFireTick`). Some are also inverted
(`disableRaids` is `raids` with the opposite value). `gamerule_names.py` has the 26.x table (taken from the
server's own registry: `java -DbundlerMainClass=net.minecraft.data.Main -jar server.jar --reports`
writes `reports/registries.json`, which lists `minecraft:game_rule`).

On first use the panel probes the running server (`gamerule keep_inventory` vs `keepInventory`), then checks
every rule and records which the version does not have (`gamerule_unsupported`). The result is only trusted
for the same Minecraft version (`gamerule_names_for`). Unsupported rules show as disabled with a reason.

Rule changes are sent as console commands. Rules set while stopped are *pending* (`gamerules_pending`) and are
applied when the server reports `Done`, then cleared.

### 8.3 server.properties
`properties.py` lists the settings the editor knows: type, range or choices, a description, whether it needs a
restart, and whether it only applies to a **new world** (`generate-structures`, `level-type`, `level-seed`:
locked once a world exists). The editor only shows keys the file actually has (keys differ between Minecraft
versions). At creation, all chosen values are written in full, because the installer's first file is minimal.
Difficulty is applied live with the `difficulty` command when the server runs; the others are restart-only and
the page says so.

### 8.4 Access lists
`access.py` writes the server's own JSON files while the server is stopped and sends `whitelist add`,
`ban`, `ban-ip`, `pardon`… while it runs (the server then updates its files and kicks banned players). Offline
UUIDs are computed the way Minecraft does (`OfflinePlayer:<name>`, MD5, version 3); online UUIDs come from
Mojang's profile API.

### 8.5 Why a server stops
Every stop is written to `craftpanel-console.log` with its reason: `Stop button in the web panel`,
`restart requested`, `CraftPanel is closing` (the panel was stopped), or `requested` (any other caller, such as the terminal menu).
Closing the panel stops all servers, on purpose, so worlds are saved.

### 8.6 Server readiness and ports
A server is "running" when its output contains `Done (`. The port of each server is kept unique across
CraftPanel servers and checked for availability before starting. New servers get the next free port from 25565.
The Minecraft port the tunnel targets is the server's port (`server-port` in `server.properties`).

### 8.7 Downloads and checks
Java is verified by running `java -version` and comparing the major version. Mod jars are verified by the
SHA-1/SHA-512 hashes Modrinth gives. The server software is verified by the hashes in the metadata where they
exist. Downloads are size-limited (`download_file(max_bytes=…)`), and the JSON lookups retry briefly on rate limits and network errors.

### 8.8 Java discovery
`util.find_java(major)` tries, in order: an explicit path, `CRAFTPANEL_JAVA_<major>`, `JAVA<major>_HOME`,
`JAVA_HOME`, `~/jdk<major>`, `~/java<major>`, the panel's `java/` folder (installed from the portal),
`java<major>` on PATH, `/usr/lib/jvm` and `/usr/local/lib/jvm` entries that name the version, `/opt`, and
`java` on PATH. A candidate is accepted only if `java -version` reports the required major.

### 8.9 Security model
- The portal requires a password for everything except the login pages and `/api/health`.
- Host header check: before a password exists, only localhost and this machine's IP addresses are accepted
  (DNS-rebinding protection). After a password exists, any host name is accepted (needed for the outside address).
- Cross-site writes are refused: a request with an `Origin` that does not match its `Host`, or with
  `Sec-Fetch-Site` other than same-origin, is rejected.
- Session cookies: `HttpOnly`, `SameSite=Strict`, 30 days. Only hashes of session tokens are stored.
- Wrong passwords sleep one second. Uploads are limited (200 MB) and must be `.jar` files that are valid zips.
- Generated files that hold secrets (`config.json`, `ngrok.yml`, `auth.json`, `sessions.json`) are written with
  mode 0600.

## 9. Maintenance: how to change things

**Add a server setting to the editor.** Add a tuple to `_S` in `properties.py` (key, label, group, kind, options,
description, restart, new_world_only) and its entry in `DEFAULTS`. The Settings and wizard pages build their
controls from the schema automatically.

**Add a game rule.** Add it to `_RULES` in `gamerules.py` (id, label, group, type, default). For Minecraft 26.x,
add its 26.x name (and `inverted` if the meaning flips) to `V26` in `gamerule_names.py`; leave it out if 26.x
has no such rule. Re-check with a real server: `java -jar server.jar --reports` then look at `registries.json`.

**Support a new Minecraft version's renames.** Regenerate `registries.json` from that version's server jar (see
8.2) and update `V26` (or add a new table and style name in `gamerule_names.py`).

**Add an API route.** In `web.py`, add a branch in `_route_get`/`_route_post`/`_route_patch`/`_route_delete`
(paths are split into `parts`); put the logic in `state.py` or a module, not in `web.py`. Return JSON. Remember
the login gate applies to everything except the public list in `_route`.

**Change the web interface.** Edit `static/app.js` (views are functions named `view*`/`tab*`). Keep text inserted
with `text:`; never use `innerHTML` with user data. Do not replace controls the user may be editing; use the
`dirty` / `activeElement` pattern already in the file. Check the syntax with a JavaScript parser before shipping.

**Change a mod compatibility rule.** `modcheck.check_mods` produces the issues; each issue has `kind`, `fixable`,
`fix` and `message`. Add a rule there; add the fix name to `fix_mod` and to the Fix button in `app.js` if fixable.

**Update the download addresses** when upstream changes: Java (`javainstall.ADOPTIUM`), ngrok archive
(`tunnel.NGROK_ARCHIVE`), cloudflared (`remote.CLOUDFLARED_URL`), Mojang and loader APIs (`catalog.py`),
Modrinth (`modrinth.MODRINTH`, `modcheck.MODRINTH`).

**Change the ngrok command.** `tunnel.TunnelManager.start`. Keep `tcp` (not `http`).

## 10. Development notes

This build is the finished, shippable copy. It has no test suite and no development tools. The working
copy, with the tests, lives in the development project folder ("work in progress projects/CraftPanel").
Section 9 describes how to bring changes from there into this build. Do not add a `
## 11. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| The phone cannot open the portal | Firewall. Run `python craftpanel doctor` for the command. Use the address printed at start. |
| Game: *Connection refused* | Nothing is listening on that port: the server is stopped, still starting, or the address/port is wrong. Wait for `Done`, check the header's address. `0` and `localhost` both work. |
| ngrok: *must add a credit or debit card* | Add a payment method (section 4), then turn internet play on again. |
| ngrok: address changed | Normal on the free plan. Share the address shown now. |
| ngrok fails after a restart | Turn internet play off and on; check the agent log in the Internet play tab. |
| Java missing | Home page or wizard → *Install Java … for me*. Or `python craftpanel doctor`. |
| Port busy when starting | Another program uses it. Pick a free port in Settings (stopped server). |
| Settings show old values | Refresh the page; while running, values come from the server within a few seconds. |
| `kf.iconthemes: Icon theme ... not found` in the terminal | KDE message from a desktop program; the launcher silences it (`QT_LOGGING_RULES`). Harmless. |
| Server stopped unexpectedly | Read the `[CraftPanel] Stopping the server (…)` line in `craftpanel-console.log`; the reason is there. |
| Mod update says *no version for this setup* | No compatible version exists yet for your Minecraft version/loader. Keep the current version. |
| The server stopped and a notice says CraftPanel turned off a mod | Automatic recovery at work. The mod is kept as `.disabled`; the notice lists the reason. |
| Server crashes with `requires version X of Y ... missing` | A mod needs a library that is not installed. Reinstall the modpack (it adds required dependencies), or see the Mods tab problems list. |
| Server crashes with `requires version 25 ... but only 21` | A mod needs a newer Java. Mods tab → Mod updates → *Use Java 25*. |
| A modpack install says *damaged or not a .mrpack file* | The download was interrupted or changed. Try again. |
| Mods check says *The newer version needs X* | The mod's newest version needs a library X that is not installed. The installed version still works; install X (the Install button) to be able to update. |
| A client-only mod appears in search | Turn on *Server side only* (on by default). If it still shows, its author marked it as needed on the server. |
| Fabric mod needs a newer loader | Use *Upgrade loader* (Mods → Mod updates). Forge/NeoForge: create a new server. |
| A page says *Something went wrong* | The terminal running `craftpanel web` prints the traceback. |

To reset the panel password (for example if it is forgotten), stop the panel and delete `auth.json` and
`sessions.json` from the data folder; the next visit asks for a new setup code. This does not touch servers.

## 12. Security notes

- Passwords and tokens are never printed in the console or saved in logs. The ngrok token is in `config.json`
  and `ngrok.yml`, both owner-only.
- Anyone with the portal password can start servers, run console commands and read files the panel can read.
  Use a strong password and keep the outside-access tunnel off when you are not using it.
- The outside-access address is public. Treat the password as the only protection.
- Minecraft servers run with the permissions of the user who started the panel. Do not run the panel as root.

## 13. Known limitations

- Outside access (cloudflared quick tunnels, ngrok free plan) changes addresses on restart and has no uptime
  guarantee. Free ngrok TCP needs a payment method on the account.
- Game-rule names come from a table for Minecraft 26.x (verified on 26.4.1) and for 1.21.x. Another major version
  may need a table update (section 9).
- Forge and NeoForge loader upgrades are not automatic; create a new server.
- Mod compatibility uses Modrinth's data and the jar metadata; it cannot run the game, so some incompatibilities
  only appear at runtime.
- The live console and settings poll the server, which costs a little CPU; the settings page asks the server for
  game rules at most every 8 seconds while open.
- Modpacks come from Modrinth only (no CurseForge). The server side of each file is the pack author's declaration;
  CraftPanel cannot test a modpack in the game, so a pack can still fail at runtime.
- Forge and NeoForge modpacks use the same file rules, but only a Fabric pack has been tested end to end.
- Only Linux is supported for the panel (process groups, `/proc/meminfo`). Tested on Linux only.

---

## Project layout (summary)

```
README.md                  this document
craftpanel, craftpanel.py  launchers
src/craftpanel_app/        the application (section 7)
```
