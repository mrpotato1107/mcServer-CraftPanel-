"""Import an ngrok authtoken from a plain text file (so the token never has to be typed in)."""
from __future__ import annotations

from pathlib import Path

from .util import ValidationError

# File names checked automatically, in the project folder, the current folder and the data folder.
TOKEN_FILE_NAMES = (
    "ngrok token",
    "ngrok token.txt",
    "ngrok_token.txt",
    "ngrok-token.txt",
    "ngrok_token",
    "ngrok-token",
)


def read_token_file(path: Path) -> str:
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ValidationError(f"Could not read the token file {path}: {exc.strerror or exc}") from None
    text = raw.decode("utf-8-sig", errors="replace")
    token = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if not token:
        raise ValidationError(f"The token file {path} is empty.")
    return token


def candidate_paths(extra_dirs: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    found: list[Path] = []
    for directory in extra_dirs:
        for name in TOKEN_FILE_NAMES:
            candidate = Path(directory) / name
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved not in seen and candidate.is_file():
                seen.add(resolved)
                found.append(candidate)
    return found


def import_ngrok_token(state, explicit: str | None = None, search_dirs: list[Path] | None = None,
                       force: bool = False) -> str | None:
    """Save the ngrok token from a file. Returns the file used, or None.

    - explicit path: always imported (replaces the saved token).
    - automatic search: only when no token is saved yet, so UI changes are never overwritten.
    """
    if explicit:
        path = Path(explicit).expanduser()
        state.save_ngrok_token(read_token_file(path))
        return str(path)
    if state.tunnels.has_token() and not force:
        return None
    for path in candidate_paths(search_dirs or []):
        token = read_token_file(path)
        state.save_ngrok_token(token)
        return str(path)
    return None
