"""ngrok TCP tunnel for a Minecraft server.

What the panel runs (the same command you would type in a terminal):

    ngrok tcp <server port> --config <panel config> --log stdout --log-format json

ngrok gives the tunnel a public address such as 0.tcp.ngrok.io:12345. The panel reads that address
from the ngrok agent's local API (http://127.0.0.1:<api port>/api/endpoints).

Notes from the ngrok docs:
- Minecraft is TCP, so the command is `ngrok tcp`, not `ngrok http`.
- TCP endpoints on a free plan are only available after a payment method is added to the account
  (https://dashboard.ngrok.com/settings#id-verification). ngrok says the card is not charged.
- On the free plan the TCP address is random and changes when the tunnel restarts.
"""
from __future__ import annotations

import json
import os
from collections import deque
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from .util import (
    ConflictError,
    ExternalServiceError,
    InternalError,
    UnsupportedError,
    ValidationError,
    atomic_write_text,
    download_file,
    find_available_port,
    platform_tag,
    strip_ansi,
)

NGROK_ARCHIVE = "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-{arch}.tgz"
NGROK_TOKEN_URL = "https://dashboard.ngrok.com/get-started/your-authtoken"
NGROK_VERIFY_URL = "https://dashboard.ngrok.com/settings#id-verification"
NGROK_DOWNLOAD_URL = "https://ngrok.com/download"

INSTALL_STEPS = {
    "debian": {
        "title": "Debian / Ubuntu / Linux Mint",
        "commands": [
            "curl -sSL https://ngrok-agent.s3.amazonaws.com/ngrok.asc | sudo tee /etc/apt/trusted.gpg.d/ngrok.asc >/dev/null",
            'echo "deb https://ngrok-agent.s3.amazonaws.com buster main" | sudo tee /etc/apt/sources.list.d/ngrok.list',
            "sudo apt update && sudo apt install ngrok",
        ],
    },
    "mac": {"title": "macOS", "commands": ["brew install ngrok"]},
    "windows": {"title": "Windows", "commands": ["Install ngrok from the Microsoft Store (search for ngrok)."]},
    "other": {"title": "Other Linux (no sudo)", "commands": [
        "Press \"Download for me\" in the Internet play tab: the panel downloads the agent into its own folder.",
    ]},
}


def friendly_error(raw: str) -> str:
    text = re.sub(r"\s+", " ", strip_ansi(raw or "")).strip()
    lowered = text.lower()
    if not text:
        return "ngrok reported an unknown error."
    if "credit or debit card" in lowered or "payment method" in lowered or "id-verification" in lowered:
        return ("ngrok needs a payment method on your account before it opens TCP tunnels (Minecraft uses TCP). "
                f"Add one at {NGROK_VERIFY_URL} - ngrok says the card is not charged - then press Turn on again.")
    if "authtoken" in lowered and ("invalid" in lowered or "authentication failed" in lowered) or "err_ngrok_105" in lowered:
        return f"ngrok rejected the authtoken. Copy it again from {NGROK_TOKEN_URL}."
    if "limit" in lowered and "account" in lowered:
        return "Your ngrok account has reached a limit. Check the ngrok dashboard."
    if "already" in lowered and "endpoint" in lowered:
        return "ngrok already has a TCP tunnel for this account running elsewhere. Stop it there, then try again."
    return re.sub(r"\s+", " ", text.splitlines()[0])[:260]


class TunnelSession:
    def __init__(self, server_id: str, port: int, api_port: int, command: list[str]):
        self.server_id = server_id
        self.port = port
        self.api_port = api_port
        self.command = command
        self.proc: subprocess.Popen | None = None
        self.state = "starting"  # starting | online | failed | stopping | stopped
        self.public_url: str | None = None
        self.join_address: str | None = None
        self.error: str | None = None
        self.started_at = time.time()
        self.stop_requested = False
        self.lock = threading.RLock()
        self.log: deque[str] = deque(maxlen=80)

    def status(self, installed: bool, configured: bool) -> dict:
        with self.lock:
            return {
                "log": list(self.log)[-40:],
                "server_id": self.server_id,
                "state": self.state,
                "public_url": self.public_url,
                "join_address": self.join_address,
                "error": self.error,
                "installed": installed,
                "configured": configured,
                "command": " ".join(self.command),
                "started_at": self.started_at,
            }


class TunnelManager:
    """Runs one ngrok TCP tunnel at a time (the free plan allows one agent session)."""

    def __init__(self, state):
        self.state = state
        self.data_dir: Path = state.data_dir
        self.bin_dir = self.data_dir / "bin"
        self.config_path = self.data_dir / "ngrok.yml"
        self._sessions: dict[str, TunnelSession] = {}
        self._lock = threading.RLock()
        self._install_lock = threading.Lock()

    # ------------------------------------------------------------ install
    def binary_path(self) -> Path | None:
        bundled = self.bin_dir / "ngrok"
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return bundled
        found = shutil.which("ngrok")
        return Path(found) if found else None

    def is_installed(self) -> bool:
        return self.binary_path() is not None

    def install_info(self) -> dict:
        path = self.binary_path()
        version = None
        if path:
            try:
                result = subprocess.run([str(path), "version"], stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, timeout=15)
                version = result.stdout.strip().splitlines()[0] if result.stdout.strip() else None
            except (OSError, subprocess.SubprocessError):
                version = None
        return {
            "installed": path is not None,
            "path": str(path) if path else None,
            "version": version,
            "steps": INSTALL_STEPS,
            "download_url": NGROK_DOWNLOAD_URL,
        }

    def download_portable(self, log=None) -> Path:
        """Download the ngrok agent into the panel's own folder (no administrator rights needed)."""
        with self._install_lock:
            existing = self.binary_path()
            if existing:
                return existing
            arch = platform_tag()
            if arch not in ("amd64", "arm64"):
                raise InternalError(f"There is no automatic ngrok download for this CPU ({arch}). Use the install steps.")
            self.bin_dir.mkdir(parents=True, exist_ok=True)
            if log:
                log("Downloading the ngrok agent (about 10 MB)...")
            with tempfile.TemporaryDirectory(prefix="craftpanel-ngrok-") as tmp:
                archive = Path(tmp) / "ngrok.tgz"
                download_file(NGROK_ARCHIVE.format(arch=arch), archive, timeout=120, max_bytes=120 * 1024 * 1024)
                with tarfile.open(archive, "r:gz") as tar:
                    member = next((m for m in tar.getmembers() if m.isfile() and os.path.basename(m.name) == "ngrok"), None)
                    if member is None:
                        raise ExternalServiceError("The ngrok download did not contain the ngrok program.")
                    source = tar.extractfile(member)
                    target = self.bin_dir / "ngrok"
                    with source, target.open("wb") as out:
                        out.write(source.read())
                os.chmod(target, 0o755)
            check = subprocess.run([str(self.bin_dir / "ngrok"), "version"], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, timeout=15)
            if check.returncode != 0:
                raise ExternalServiceError("The downloaded ngrok agent could not be started.", detail=check.stdout)
            return self.bin_dir / "ngrok"

    # ------------------------------------------------------------ token
    def _token(self) -> str:
        return (self.state.config.get("ngrok_token") or "").strip()

    def has_token(self) -> bool:
        return bool(self._token())

    def set_token(self, token: str) -> None:
        if not isinstance(token, str):
            raise ValidationError("Paste the authtoken as text.")
        token = token.strip()
        if len(token) < 8 or len(token) > 300 or any(ch.isspace() for ch in token):
            raise ValidationError(f"That does not look like an ngrok authtoken. Copy the whole token from {NGROK_TOKEN_URL}.")
        self.state.config["ngrok_token"] = token
        self.state.save_config()
        self._write_config(token, 4040)

    def clear_token(self) -> None:
        with self._lock:
            if any(s.state in ("starting", "online") for s in self._sessions.values()):
                raise ConflictError("Turn off internet play before removing the ngrok token.")
        self.state.config["ngrok_token"] = ""
        self.state.save_config()
        try:
            self.config_path.unlink()
        except FileNotFoundError:
            pass

    def _write_config(self, token: str, api_port: int) -> None:
        # The token is kept in a 0600 file, never on the command line.
        text = (
            'version: "3"\n'
            "agent:\n"
            f"  authtoken: {json.dumps(token)}\n"
            f"  web_addr: 127.0.0.1:{int(api_port)}\n"
        )
        atomic_write_text(self.config_path, text, mode=0o600)

    # ------------------------------------------------------------ status
    def get_status(self, server_id: str) -> dict:
        with self._lock:
            session = self._sessions.get(server_id)
        if session is None:
            return {
                "server_id": server_id, "state": "stopped", "public_url": None, "join_address": None,
                "error": None, "installed": self.is_installed(), "configured": self.has_token(),
                "command": None, "started_at": None, "log": [],
            }
        return session.status(self.is_installed(), self.has_token())

    # ------------------------------------------------------------ start / stop
    def start(self, server_id: str, log=None) -> dict:
        with self._lock:
            existing = self._sessions.get(server_id)
            if existing and existing.state in ("starting", "online"):
                return existing.status(self.is_installed(), self.has_token())
            for other_id, other in self._sessions.items():
                if other_id != server_id and other.state in ("starting", "online"):
                    raise ConflictError("Internet play is already on for another server. Turn it off there first.")
        binary = self.binary_path()
        if binary is None:
            raise UnsupportedError("ngrok is not installed yet. Follow the install steps first.")
        if not self.has_token():
            raise ConflictError("Paste your ngrok authtoken first.")
        meta = self.state.get_server_meta(server_id)
        if not self.state.runtime(server_id).is_alive():
            raise ConflictError("Start the server first, then turn on internet play.")
        port = int(meta["port"])
        api_port = find_available_port(4040, set())
        self._write_config(self._token(), api_port)
        command = [str(binary), "tcp", str(port), "--config", str(self.config_path),
                   "--log", "stdout", "--log-format", "json"]
        session = TunnelSession(server_id, port, api_port, command)
        try:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                    errors="replace", bufsize=1, start_new_session=True)
        except OSError as exc:
            raise InternalError(f"Could not start ngrok: {exc}") from exc
        session.proc = proc
        with self._lock:
            self._sessions[server_id] = session
        threading.Thread(target=self._read_log, args=(session, proc), name=f"ngrok-log-{server_id}", daemon=True).start()
        threading.Thread(target=self._poll_api, args=(session, proc), name=f"ngrok-api-{server_id}", daemon=True).start()
        return session.status(True, True)

    def _set_address(self, session: TunnelSession, url: str) -> None:
        if not url.startswith("tcp://"):
            return
        with session.lock:
            if session.stop_requested:
                return
            session.public_url = url
            session.join_address = url[len("tcp://"):]
            session.state = "online"
            session.error = None

    def _read_log(self, session: TunnelSession, proc: subprocess.Popen) -> None:
        for raw in proc.stdout or []:
            line = strip_ansi(raw).strip()
            if not line:
                continue
            with session.lock:
                session.log.append(line[:400])
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                # Plain-text errors (for example a broken config file) are reported too.
                if line.upper().startswith("ERROR"):
                    with session.lock:
                        if session.state != "online" and not session.stop_requested:
                            session.error = friendly_error(line)
                continue
            if not isinstance(event, dict):
                continue
            url = event.get("url")
            if isinstance(url, str) and url.startswith("tcp://"):
                self._set_address(session, url)
            level = str(event.get("lvl", "")).lower()
            if level in ("eror", "error", "crit"):
                message = event.get("err") or event.get("msg") or ""
                if "ERR" in str(message) or "failed" in str(message).lower() or "error" in str(message).lower():
                    with session.lock:
                        if session.state != "online" and not session.stop_requested:
                            session.error = friendly_error(str(message))
        code = proc.wait()
        with session.lock:
            if session.stop_requested:
                session.state = "stopped"
                session.error = None
            elif session.state != "online":
                session.state = "failed"
                if not session.error:
                    session.error = f"ngrok stopped before the address was ready (exit code {code})."
            else:
                session.state = "failed"
                session.error = session.error or "ngrok stopped. Turn internet play on again."
            session.join_address = None
            session.public_url = None

    def _poll_api(self, session: TunnelSession, proc: subprocess.Popen) -> None:
        """Ask the ngrok agent for its endpoint address (the authoritative source)."""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and proc.poll() is None:
            with session.lock:
                if session.state == "online" or session.stop_requested:
                    return
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{session.api_port}/api/endpoints", timeout=2) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                for endpoint in data.get("endpoints", []):
                    if str(endpoint.get("url", "")).startswith("tcp://"):
                        self._set_address(session, endpoint["url"])
                        return
            except Exception:  # noqa: BLE001 - the agent may still be starting
                pass
            time.sleep(0.5)

    def wait_for_address(self, server_id: str, timeout: float = 45) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.get_status(server_id)
            if status["state"] in ("online", "failed", "stopped"):
                return status
            time.sleep(0.25)
        return self.get_status(server_id)

    def stop(self, server_id: str, wait: bool = True) -> dict:
        with self._lock:
            session = self._sessions.get(server_id)
        if session is None:
            return self.get_status(server_id)
        proc = session.proc
        with session.lock:
            session.stop_requested = True
            if session.state in ("starting", "online"):
                session.state = "stopping"
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                proc.terminate()
            if wait:
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        proc.kill()
        with self._lock:
            if self._sessions.get(server_id) is session and session.state in ("stopping", "stopped"):
                self._sessions.pop(server_id, None)
        return session.status(self.is_installed(), self.has_token())

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._sessions.values() if s.state in ("starting", "online"))

    def shutdown(self) -> None:
        with self._lock:
            ids = list(self._sessions)
        for server_id in ids:
            try:
                self.stop(server_id, wait=True)
            except Exception:  # noqa: BLE001
                pass
