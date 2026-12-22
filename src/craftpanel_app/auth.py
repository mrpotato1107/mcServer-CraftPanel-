"""Panel login: a password chosen during first-time setup, plus browser sessions.

- The first visit asks for a setup code printed in the terminal, then a new password.
- The password is stored only as a salted PBKDF2 hash.
- Logged-in browsers get an HttpOnly session cookie. Sessions are stored (hashed) on disk so a
  panel restart does not log everyone out.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from pathlib import Path

from .util import ConflictError, PanelError, ValidationError, atomic_write_json, read_json_file

SESSION_DAYS = 30
ITERATIONS = 200_000
MIN_PASSWORD = 8
COOKIE_NAME = "cp_session"


class AuthError(PanelError):
    status = 401


def _hash(password: str, salt: bytes, iterations: int = ITERATIONS) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations).hex()


class PanelAuth:
    def __init__(self, state):
        self.state = state
        self._path = state.data_dir / "auth.json"
        self._sessions_path = state.data_dir / "sessions.json"
        self._lock = threading.Lock()
        self._setup_code: str | None = None
        self._sessions: dict[str, float] = {}
        data = read_json_file(self._sessions_path, {})
        if isinstance(data, dict):
            now = time.time()
            self._sessions = {k: v for k, v in data.items() if isinstance(v, (int, float)) and v > now}

    # ----------------------------------------------------------- password
    def is_configured(self) -> bool:
        data = read_json_file(self._path, {})
        return isinstance(data, dict) and bool(data.get("hash"))

    def new_setup_code(self) -> str:
        self._setup_code = secrets.token_hex(3)
        return self._setup_code

    def setup(self, code, password) -> str:
        if self.is_configured():
            raise ConflictError("The panel already has a password. Log in instead.")
        if not self._setup_code or not isinstance(code, str) or not hmac.compare_digest(code.strip(), self._setup_code):
            raise AuthError("The setup code is not correct. Copy it from the terminal where CraftPanel is running.")
        self._check_password(password)
        self._store_password(password)
        self._setup_code = None
        return self._new_session()

    def _check_password(self, password) -> None:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise ValidationError(f"Use a password of at least {MIN_PASSWORD} characters.")
        if len(password) > 200:
            raise ValidationError("That password is too long.")

    def _store_password(self, password: str) -> None:
        salt = secrets.token_bytes(16)
        atomic_write_json(self._path, {"salt": salt.hex(), "hash": _hash(password, salt), "iterations": ITERATIONS}, mode=0o600)

    def login(self, password) -> str:
        if not self.is_configured():
            raise AuthError("Set up the panel password first.")
        if not isinstance(password, str) or not password:
            time.sleep(0.5)
            raise AuthError("Enter the panel password.")
        data = read_json_file(self._path, {})
        salt = bytes.fromhex(data["salt"])
        candidate = _hash(password, salt, int(data.get("iterations", ITERATIONS)))
        if not hmac.compare_digest(candidate, data["hash"]):
            time.sleep(1.0)  # slow down password guessing
            raise AuthError("That password is not correct.")
        return self._new_session()

    def change_password(self, token: str | None, current, new) -> str:
        if not self.verify(token):
            raise AuthError("Log in first.")
        if not isinstance(current, str) or not current:
            raise ValidationError("Enter your current password.")
        data = read_json_file(self._path, {})
        candidate = _hash(current, bytes.fromhex(data["salt"]), int(data.get("iterations", ITERATIONS)))
        if not hmac.compare_digest(candidate, data["hash"]):
            raise AuthError("The current password is not correct.")
        self._check_password(new)
        self._store_password(new)
        with self._lock:
            self._sessions.clear()
            self._save_sessions()
        return self._new_session()

    # ----------------------------------------------------------- sessions
    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _new_session(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[self._digest(token)] = time.time() + SESSION_DAYS * 86400
            self._save_sessions()
        return token

    def _save_sessions(self) -> None:
        atomic_write_json(self._sessions_path, self._sessions, mode=0o600)

    def verify(self, token: str | None) -> bool:
        if not token:
            return False
        digest = self._digest(token)
        with self._lock:
            expires = self._sessions.get(digest)
            if expires is None:
                return False
            if expires < time.time():
                self._sessions.pop(digest, None)
                self._save_sessions()
                return False
            return True

    def logout(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(self._digest(token), None)
            self._save_sessions()

    def cookie_header(self, token: str, max_age: int = SESSION_DAYS * 86400) -> str:
        return f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"

    def clear_cookie_header(self) -> str:
        return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"


def read_cookie(header: str | None, name: str = COOKIE_NAME) -> str | None:
    if not header:
        return None
    for part in header.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name and value:
            return value
    return None
