"""Public web address for the panel, using a Cloudflare quick tunnel.

Quick tunnels need no Cloudflare account and no payment card. The address is a random
https://<words>.trycloudflare.com URL that changes each time the tunnel is started.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

from .util import ExternalServiceError, InternalError, PanelError, download_file, platform_tag, strip_ansi

CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class RemoteAccess:
    def __init__(self, state):
        self.state = state
        self.bin_dir: Path = state.data_dir / "bin"
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._url: str | None = None
        self._error: str | None = None
        self._state = "off"
        self.panel_port: int | None = None
        self.enabled_at: float | None = None

    def binary_path(self) -> Path | None:
        path = self.bin_dir / "cloudflared"
        return path if path.is_file() and os.access(path, os.X_OK) else None

    def ensure_binary(self, log=None) -> Path:
        existing = self.binary_path()
        if existing:
            return existing
        arch = platform_tag()
        if arch not in ("amd64", "arm64"):
            raise InternalError(f"Remote access is not available for this CPU ({arch}).")
        if log:
            log("Downloading the Cloudflare tunnel agent (one time, about 40 MB)...")
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        target = self.bin_dir / "cloudflared"
        temp = self.bin_dir / ".cloudflared.tmp"
        download_file(CLOUDFLARED_URL.format(arch=arch), temp, timeout=180, max_bytes=120 * 1024 * 1024)
        os.chmod(temp, 0o755)
        check = subprocess.run([str(temp), "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, timeout=20)
        if check.returncode != 0:
            temp.unlink(missing_ok=True)
            raise ExternalServiceError("The downloaded tunnel agent could not be started.", detail=check.stdout)
        os.replace(temp, target)
        return target

    def status(self) -> dict:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            if self._state == "on" and not running:
                self._state = "off"
            return {
                "state": self._state,
                "url": self._url if self._state == "on" else None,
                "error": self._error,
                "port": self.panel_port,
                "installed": self.binary_path() is not None,
            }

    def start(self, port: int, log=None) -> dict:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self.status()
            self.panel_port = int(port)
            binary = self.ensure_binary(log)
            self._url = None
            self._error = None
            self._state = "starting"
            try:
                self._proc = subprocess.Popen(
                    [str(binary), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.panel_port}"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
                )
            except OSError as exc:
                self._state = "off"
                raise InternalError(f"Could not start the tunnel agent: {exc}") from exc
            threading.Thread(target=self._read, args=(self._proc,), name="craftpanel-remote", daemon=True).start()
            return self.status()

    def _read(self, proc: subprocess.Popen) -> None:
        try:
            for raw in proc.stdout or []:
                line = strip_ansi(raw)
                match = URL_RE.search(line)
                with self._lock:
                    if match and self._proc is proc:
                        self._url = match.group(0)
                        self._state = "on"
                        self.enabled_at = time.time()
                    elif "ERR" in line and self._proc is proc and self._state != "on":
                        self._error = re.sub(r"^.*?\bmsg=", "", line).strip()[:240]
        finally:
            code = proc.poll()
            with self._lock:
                if self._proc is proc:
                    self._state = "off"
                    self._url = None
                    if code not in (None, 0) and not self._error:
                        self._error = "The public address stopped unexpectedly."

    def stop(self) -> dict:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._state = "off"
            self._url = None
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
        return self.status()

    def start_background(self, port: int) -> None:
        """Start the tunnel without blocking the HTTP request (the first run downloads the agent)."""
        with self._lock:
            self.panel_port = int(port)
            self._state = "starting"
            self._error = None

        def worker():
            try:
                self.start(port)
            except PanelError as exc:
                with self._lock:
                    self._state = "off"
                    self._error = exc.message
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._state = "off"
                    self._error = f"The public address could not be started: {exc}"

        threading.Thread(target=worker, name="craftpanel-remote-start", daemon=True).start()

    def wait_for_url(self, timeout: float = 40) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.status()
            if status["state"] != "starting":
                return status
            time.sleep(0.25)
        return self.status()

    def shutdown(self) -> None:
        self.stop()
