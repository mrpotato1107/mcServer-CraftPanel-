"""Run a server as a supervised child process and keep its console available."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from .installer import _write_jvm_args
from .util import (
    ConflictError,
    UnsupportedError,
    ValidationError,
    find_java,
    java_install_hint,
    port_is_available,
    read_properties,
    strip_ansi,
)

_JOIN_RE = re.compile(r"\]: ([A-Za-z0-9_]{1,16}) joined the game\s*$")
_LEAVE_RE = re.compile(r"\]: ([A-Za-z0-9_]{1,16}) left the game\s*$")


class ServerRuntime:
    def __init__(self, state, meta: dict):
        self.state = state
        self.meta = dict(meta)
        self.id = meta["id"]
        self.server_dir = state.server_dir(self.id)
        self.proc: subprocess.Popen | None = None
        self.state_name = "stopped"
        self.stop_requested = False
        self.exit_code: int | None = None
        self.last_error: str | None = None
        self.java_path: str | None = None
        self.started_at: float | None = None
        self.ready_at: float | None = None
        self.restarting = False
        self.on_crash = None  # set by AppState: called with the log text after an unexpected stop
        self.repair_rounds = 0
        self.players: set[str] = set()
        self._seq = 0
        self._logs: deque[tuple[int, str]] = deque(maxlen=5000)
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._last_line = ""
        self._reader_thread: threading.Thread | None = None

    # ------------------------------------------------------------------ logging
    def _console_path(self) -> Path:
        return self.server_dir / "logs" / "craftpanel-console.log"

    def _rotate_console_log(self) -> None:
        path = self._console_path()
        try:
            if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
                path.replace(path.with_name("craftpanel-console.old.log"))
        except OSError:
            pass

    def _append(self, line: str, *, to_file: bool = True) -> None:
        clean = strip_ansi(str(line))
        with self._lock:
            self._seq += 1
            self._logs.append((self._seq, clean))
            if clean:
                self._last_line = clean
        if to_file:
            try:
                with self._file_lock:
                    path = self._console_path()
                    path.parent.mkdir(exist_ok=True)
                    with path.open("a", encoding="utf-8", errors="replace") as handle:
                        handle.write(clean + "\n")
            except OSError:
                pass

    def _handle_line(self, raw_line: str) -> None:
        line = strip_ansi(str(raw_line))
        if not line.strip():
            return
        self._append(line, to_file=not line.startswith("[CraftPanel] "))
        if "Done (" in line and self.state_name == "starting" and not self.stop_requested:
            with self._lock:
                self.state_name = "running"
                self.ready_at = time.time()
                self.repair_rounds = 0
            threading.Thread(target=self._apply_gamerules, name=f"craftpanel-rules-{self.id}", daemon=True).start()
        match = _JOIN_RE.search(line)
        if match:
            with self._lock:
                self.players.add(match.group(1))
        match = _LEAVE_RE.search(line)
        if match:
            with self._lock:
                self.players.discard(match.group(1))

    # -------------------------------------------------------------- process life
    def is_alive(self) -> bool:
        proc = self.proc
        return proc is not None and proc.poll() is None

    def _build_command(self) -> tuple[list[str], dict, str]:
        meta = self.meta
        required = int(meta.get("java_major") or 21)
        java = find_java(required, meta.get("java_override"))
        if not java:
            raise UnsupportedError(java_install_hint(required))
        ram_mb = int(meta["ram_mb"])
        launch = meta.get("launch") or {}
        launch_type = launch.get("type")
        launch_file = launch.get("file") or ("server.jar" if launch_type == "jar" else "run.sh")
        if launch_type == "jar":
            command = [
                java["path"],
                f"-Xms{min(ram_mb, 1024)}M",
                f"-Xmx{ram_mb}M",
                "-jar",
                launch_file,
                "nogui",
            ]
        elif launch_type == "run_sh":
            _write_jvm_args(self.server_dir, ram_mb)
            command = ["/bin/bash", launch_file, "nogui"]
        else:
            raise UnsupportedError("This server has an unknown launch configuration.")
        env = os.environ.copy()
        java_bin = Path(java["path"]).parent
        env["PATH"] = str(java_bin) + os.pathsep + env.get("PATH", "")
        env["JAVA_HOME"] = str(java_bin.parent)
        return command, env, java["path"]

    def _ensure_eula(self) -> None:
        eula_path = self.server_dir / "eula.txt"
        properties = read_properties(eula_path)
        if properties.get("eula", "").lower() != "true":
            eula_path.write_text(
                "# By changing the setting below to TRUE you are indicating your agreement to the "
                "Minecraft EULA (https://aka.ms/MinecraftEULA).\neula=true\n",
                encoding="utf-8",
            )

    def start(self) -> dict:
        with self._lock:
            if self.is_alive():
                raise ConflictError("That server is already running.")
            port = int(self.meta["port"])
            if not port_is_available(port):
                raise ConflictError(
                    f"Port {port} is already in use. Change the server port in Settings or stop the "
                    "other program using it."
                )
            command, env, java_path = self._build_command()
            self._ensure_eula()
            self._rotate_console_log()
            self.stop_requested = False
            self.exit_code = None
            self.last_error = None
            self.started_at = time.time()
            self.ready_at = None
            self.players.clear()
            self.java_path = java_path
            self.state_name = "starting"
            self._append(
                f"[CraftPanel] Starting {self.meta['name']} with Java "
                f"{self.meta.get('java_major')} and {self.meta['ram_mb']} MB RAM...",
                to_file=False,
            )
            try:
                proc = subprocess.Popen(
                    command,
                    cwd=str(self.server_dir),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                self.state_name = "crashed"
                self.last_error = f"Could not start Java: {exc}"
                self._append(f"[CraftPanel] {self.last_error}", to_file=False)
                raise UnsupportedError(self.last_error) from exc
            self.proc = proc
            self._reader_thread = threading.Thread(
                target=self._read_output,
                args=(proc,),
                name=f"craftpanel-output-{self.id}",
                daemon=True,
            )
            self._reader_thread.start()
            return self.status()

    def _read_output(self, proc: subprocess.Popen) -> None:
        try:
            stream = proc.stdout
            if stream is not None:
                for line in stream:
                    self._handle_line(line)
        except Exception as exc:  # noqa: BLE001 - keep the supervisor thread alive
            self._append(f"[CraftPanel] Console reader error: {exc}", to_file=False)
        finally:
            try:
                code = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                code = proc.poll()
            with self._lock:
                if self.proc is proc:
                    self.exit_code = code
                    if self.stop_requested or self.state_name == "stopping":
                        self.state_name = "stopped"
                        self.last_error = None
                    elif code == 0:
                        self.state_name = "stopped"
                        self.last_error = (
                            "The server exited before CraftPanel asked it to stop. "
                            "Check the console for details."
                        )
                        self._append(f"[CraftPanel] {self.last_error}", to_file=False)
                    else:
                        self.state_name = "crashed"
                        self.last_error = (
                            f"The server stopped unexpectedly (exit code {code}). "
                            "Check the console for the last error."
                        )
                        self._append(f"[CraftPanel] {self.last_error}", to_file=False)
                self.stop_requested = self.stop_requested and self.state_name == "stopped"
                unexpected = not self.stop_requested and self.state_name in ("crashed", "stopped") and self.proc is proc
                tail = "\n".join(line for _seq, line in list(self._logs)[-400:]) if unexpected else ""
            for stream in (proc.stdin, proc.stdout):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass
            if unexpected and self.on_crash is not None:
                threading.Thread(target=self.on_crash, args=(tail,), name=f"craftpanel-autofix-{self.id}",
                                 daemon=True).start()

    def _send_stdin(self, line: str) -> bool:
        proc = self.proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return False
        try:
            with self._io_lock:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _apply_gamerules(self) -> None:
        """Apply the server's stored game rules once it has finished starting."""
        from . import gamerules

        pending = dict(self.meta.get("gamerules_pending") or {})
        if not pending:
            return
        from .settings_sync import _server_names

        names = _server_names(self.state, self.id, self)
        sent = 0
        for line in gamerules.command_lines(pending, names.get("style"), names.get("unsupported") or []):
            if not self.is_alive() or self.stop_requested:
                return
            self._send_stdin(line)
            sent += 1
            time.sleep(0.05)
        self._append(f"[CraftPanel] Applied {sent} pending game rule(s).", to_file=False)
        try:
            self.state.consume_pending_rules(self.id)
        except Exception:  # noqa: BLE001
            pass

    def request_stop(self, reason: str | None = None) -> bool:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return False
        with self._lock:
            if self.stop_requested:
                return False
            self.stop_requested = True
            self.state_name = "stopping"
            # Saved to the server's log, so it is clear afterwards what stopped the server and why.
            self._append(f"[CraftPanel] Stopping the server ({reason or 'requested'}).", to_file=True)
        self._send_stdin("stop")
        threading.Thread(
            target=self._stop_watchdog, args=(proc,), name=f"craftpanel-stop-{self.id}", daemon=True
        ).start()
        return True

    def _stop_watchdog(self, proc: subprocess.Popen) -> None:
        try:
            proc.wait(timeout=45)
        except subprocess.TimeoutExpired:
            if proc.poll() is None:
                self._append(
                    "[CraftPanel] The server did not stop in time; ending the process.",
                    to_file=False,
                )
                self._kill_process_group(proc)

    def _kill_process_group(self, proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def force_kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            with self._lock:
                self.stop_requested = True
                self.state_name = "stopping"
            self._kill_process_group(self.proc)

    def wait_stopped(self, timeout: float = 50) -> bool:
        proc = self.proc
        if proc is None:
            return True
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=2)
        return True

    def stop(self, wait: bool = True, timeout: float = 50, reason: str | None = None) -> dict:
        if self.is_alive():
            self.request_stop(reason)
            if wait and not self.wait_stopped(timeout):
                self.force_kill()
                self.wait_stopped(5)
        return self.status()

    def wait_until_ready(self, timeout: float = 180) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.state_name == "running":
                return True
            if self.state_name in ("crashed", "stopped") and not self.restarting:
                return False
            time.sleep(0.4)
        return self.state_name == "running"

    def wait_until_stopped(self, timeout: float = 60) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_alive() and self.state_name in ("stopped", "crashed"):
                return True
            time.sleep(0.25)
        return not self.is_alive()

    # ---------------------------------------------------------------- console IO
    def command(self, command: str) -> None:
        if not isinstance(command, str):
            raise ValidationError("Command must be text.")
        command = command.strip()
        if not command:
            raise ValidationError("Type a command first.")
        if "\n" in command or "\r" in command:
            raise ValidationError("Commands must be a single line.")
        if len(command) > 2000:
            raise ValidationError("That command is too long.")
        if not self.is_alive():
            raise ConflictError("Start the server before sending commands.")
        if not self._send_stdin(command):
            raise ConflictError("The server console is not accepting commands right now.")
        self._append(f"> {command}", to_file=False)

    def snapshot_logs(self, since: int = 0, limit: int = 400) -> dict:
        limit = max(50, min(int(limit or 400), 1000))
        with self._lock:
            entries = list(self._logs)
            current_seq = self._seq
            first_seq = entries[0][0] if entries else current_seq + 1
            total = len(entries)
            reset = False
            if since <= 0:
                chosen = entries[-limit:]
                reset = True
            else:
                if since > current_seq or since < first_seq - 1:
                    reset = True
                chosen = [(seq, line) for seq, line in entries if seq > since]
                if len(chosen) > limit:
                    chosen = chosen[-limit:]
                    reset = True
            return {
                "lines": [{"seq": seq, "text": line} for seq, line in chosen],
                "last_seq": current_seq,
                "first_seq": first_seq,
                "reset": reset,
            }

    # ------------------------------------------------------------------- status
    def status(self) -> dict:
        with self._lock:
            alive = self.is_alive()
            state_name = self.state_name
            if state_name != "stopping" and not alive and state_name in ("starting", "running"):
                state_name = "stopped"
            uptime = None
            if self.started_at and state_name in ("starting", "running", "stopping"):
                uptime = max(0, int(time.time() - self.started_at))
            return {
                "id": self.id,
                "state": state_name,
                "running": alive,
                "restarting": self.restarting,
                "pid": self.proc.pid if alive and self.proc is not None else None,
                "started_at": self.started_at,
                "uptime_seconds": uptime,
                "players": sorted(self.players),
                "exit_code": self.exit_code,
                "last_error": self.last_error,
                "java_path": self.java_path,
                "port": int(self.meta["port"]),
                "local_address": f"localhost:{int(self.meta['port'])}",
            }

    def update_meta(self, meta: dict) -> None:
        with self._lock:
            self.meta = dict(meta)
