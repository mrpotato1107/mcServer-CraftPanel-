"""Shared helpers: errors, downloads, Java discovery, files, ports and properties."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "CraftPanel/1.0.0 (local self-hosted Minecraft server manager)"
EULA_URL = "https://aka.ms/MinecraftEULA"
NGROK_TOKEN_URL = "https://dashboard.ngrok.com/get-started/your-authtoken"


class PanelError(Exception):
    """An error that is safe and helpful to show directly to the user."""

    status = 400

    def __init__(self, message: str, *, detail: str | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail


class ValidationError(PanelError):
    status = 400


class NotFoundError(PanelError):
    status = 404


class ConflictError(PanelError):
    status = 409


class UnsupportedError(PanelError):
    status = 422


class ExternalServiceError(PanelError):
    status = 502


class InternalError(PanelError):
    status = 500


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json_file(path: Path, default=None):
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError):
        return default


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with temp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temp, mode)
        os.replace(temp, path)
        if mode is not None:
            os.chmod(path, mode)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def atomic_write_json(path: Path, data, mode: int | None = None) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode=mode)


def slugify(name: str, fallback: str = "server") -> str:
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:28].strip("-")
    return slug or fallback


def unique_id(base: str, existing: set[str]) -> str:
    if base not in existing:
        return base
    for number in range(2, 1000):
        candidate = f"{base}-{number}"
        if candidate not in existing:
            return candidate
    return f"{base}-{secrets.token_hex(3)}"


def safe_mod_filename(filename: str) -> str:
    """Return a safe .jar filename (no directories, no hidden files)."""
    if not isinstance(filename, str):
        raise ValidationError("Filename is missing.")
    filename = filename.strip()
    if len(filename) > 140:
        raise ValidationError("That filename is too long (maximum 140 characters).")
    if not filename or "/" in filename or "\\" in filename or "\x00" in filename:
        raise ValidationError("That filename is not allowed.")
    if filename.startswith("."):
        raise ValidationError("Hidden files are not allowed.")
    base = unicodedata.normalize("NFKC", filename)
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)
    base = base.replace("/", "_").replace("\\", "_").strip()
    if not base.lower().endswith(".jar"):
        raise ValidationError("Only .jar files can be uploaded as mods or plugins.")
    stem = base[:-4].strip(" .")
    stem = re.sub(r'[<>:"|?*]', "_", stem)
    if not stem:
        raise ValidationError("That filename is not allowed.")
    if len(stem) > 110:
        stem = stem[:110].rstrip(" .")
    return stem + ".jar"


def is_safe_plain_filename(filename: str) -> bool:
    return (
        isinstance(filename, str)
        and filename not in ("", ".", "..")
        and "/" not in filename
        and "\\" not in filename
        and "\x00" not in filename
        and not filename.startswith(".")
        and len(filename) <= 200
    )


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text).rstrip("\r\n")


def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _origin(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def http_json(
    url: str,
    *,
    timeout: float = 20,
    headers: dict[str, str] | None = None,
    not_found=None,
):
    """GET JSON with small retries for rate limits and transient failures."""
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    last_error: Exception | None = None
    for attempt in range(3):
        request = urllib.request.Request(url, headers=request_headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
            try:
                return json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ExternalServiceError(
                    f"{_origin(url)} returned something CraftPanel could not read.",
                    detail=str(exc),
                ) from exc
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and not_found is not None:
                return not_found
            if exc.code in (404, 410):
                raise NotFoundError(
                    f"{_origin(url)} could not find that item (HTTP {exc.code})."
                ) from exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = 1.5 * (attempt + 1)
                if retry_after and retry_after.isdigit():
                    delay = min(3.0, max(delay, float(retry_after)))
                time.sleep(delay)
                last_error = exc
                continue
            if exc.code in (401, 403):
                raise ExternalServiceError(
                    f"{_origin(url)} refused the request (HTTP {exc.code}).",
                    detail=str(exc),
                ) from exc
            raise ExternalServiceError(
                f"{_origin(url)} replied with an error (HTTP {exc.code}). Please try again.",
                detail=str(exc),
            ) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise ExternalServiceError(
                f"Could not reach {_origin(url)}. Check your internet connection and try again.",
                detail=str(exc),
            ) from exc
    raise ExternalServiceError(
        f"Could not reach {_origin(url)} right now. Please try again in a moment.",
        detail=str(last_error) if last_error else None,
    )


def _hash_file(path: Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_file(
    url: str,
    destination: Path,
    *,
    sha256: str | None = None,
    sha1: str | None = None,
    sha512: str | None = None,
    timeout: float = 60,
    max_bytes: int | None = None,
) -> Path:
    """Download a URL to destination atomically, verifying checksums when provided."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not url.startswith(("https://", "http://")):
        raise ValidationError("Refusing to download from an unsupported URL.")
    last_error: Exception | None = None
    for attempt in range(3):
        part = destination.with_name(
            f".{destination.name}.{os.getpid()}.{secrets.token_hex(4)}.part"
        )
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=timeout) as response, part.open("wb") as out:
                total = 0
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if max_bytes is not None and total > max_bytes:
                        raise ValidationError(
                            f"That download is larger than the {human_size(max_bytes)} limit."
                        )
                    out.write(chunk)
            if sha256 and _hash_file(part, "sha256").lower() != sha256.lower():
                raise ExternalServiceError(
                    "The downloaded file did not match its checksum. Please try again."
                )
            if sha1 and _hash_file(part, "sha1").lower() != sha1.lower():
                raise ExternalServiceError(
                    "The downloaded file did not match its checksum. Please try again."
                )
            if sha512 and _hash_file(part, "sha512").lower() != sha512.lower():
                raise ExternalServiceError(
                    "The downloaded file did not match its checksum. Please try again."
                )
            os.replace(part, destination)
            return destination
        except PanelError:
            try:
                part.unlink()
            except FileNotFoundError:
                pass
            raise
        except urllib.error.HTTPError as exc:
            try:
                part.unlink()
            except FileNotFoundError:
                pass
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                last_error = exc
                time.sleep(1.5 * (attempt + 1))
                continue
            if exc.code == 404:
                raise ExternalServiceError(
                    "The download could not be found (HTTP 404). The project may have moved.",
                    detail=url,
                ) from exc
            raise ExternalServiceError(
                f"The download failed (HTTP {exc.code}). Please try again.",
                detail=str(exc),
            ) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            try:
                part.unlink()
            except FileNotFoundError:
                pass
            last_error = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise ExternalServiceError(
                "The download did not finish. Check your internet connection and try again.",
                detail=str(exc),
            ) from exc
        except Exception:
            try:
                part.unlink()
            except FileNotFoundError:
                pass
            raise
    raise ExternalServiceError(
        "The download failed after several attempts.", detail=str(last_error) if last_error else None
    )


def parse_java_major(output: str) -> int | None:
    match = re.search(r'version "(\d+)(?:\.(\d+))?', output)
    if not match:
        return None
    first = int(match.group(1))
    second = int(match.group(2)) if match.group(2) else 0
    return second if first == 1 else first


_JAVA_DETECTION_CACHE: dict[tuple[str, int, int], dict | None] = {}


def _as_java_executable(path: str | os.PathLike) -> Path | None:
    if not path:
        return None
    candidate = Path(os.path.expanduser(str(path)))
    if candidate.is_dir():
        candidate = candidate / "bin" / "java"
    try:
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            return None
        return candidate.resolve()
    except OSError:
        return None


def detect_java(path: str | os.PathLike) -> dict | None:
    """Return {path, major, version} when path is a working Java executable."""
    candidate = _as_java_executable(path)
    if candidate is None:
        return None
    try:
        stat = candidate.stat()
    except OSError:
        return None
    cache_key = (str(candidate), stat.st_mtime_ns, stat.st_size)
    if cache_key in _JAVA_DETECTION_CACHE:
        return _JAVA_DETECTION_CACHE[cache_key]
    info: dict | None = None
    try:
        proc = subprocess.run(
            [str(candidate), "-version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=6,
        )
        output = proc.stdout or ""
        major = parse_java_major(output)
        if proc.returncode == 0 and major is not None:
            version_match = re.search(r'version "([^"]+)"', output)
            info = {
                "path": str(candidate),
                "major": major,
                "version": version_match.group(1) if version_match else str(major),
            }
    except (OSError, subprocess.SubprocessError):
        info = None
    _JAVA_DETECTION_CACHE[cache_key] = info
    return info


# Folders the panel installs Java into (each child folder with bin/java is a candidate).
EXTRA_JAVA_DIRS: list[Path] = []


def _java_candidates(major: int, preferred: str | None = None) -> list[Path]:
    raw: list[str] = []
    if preferred:
        raw.append(preferred)
    for folder in EXTRA_JAVA_DIRS:
        try:
            raw.extend(str(child) for child in sorted(Path(folder).iterdir()) if child.is_dir())
        except OSError:
            pass
    for env_name in (f"CRAFTPANEL_JAVA_{major}", f"JAVA{major}_HOME", "JAVA_HOME"):
        value = os.environ.get(env_name)
        if value:
            raw.append(os.path.join(value, "bin", "java") if env_name.endswith("_HOME") else value)
            if env_name.endswith("_HOME"):
                raw.append(value)
    raw.extend(
        [
            str(Path.home() / f"jdk{major}" / "bin" / "java"),
            str(Path.home() / f"java{major}" / "bin" / "java"),
        ]
    )
    found = shutil.which(f"java{major}")
    if found:
        raw.append(found)
    for jvm_dir in ("/usr/lib/jvm", "/usr/local/lib/jvm", "/opt"):
        directory = Path(jvm_dir)
        try:
            if directory.is_dir():
                for child in sorted(directory.iterdir()):
                    name = child.name.lower()
                    if str(major) in re.findall(r"\d+", name):
                        raw.append(str(child))
        except OSError:
            pass
    raw.extend([f"/usr/lib/jvm/java-{major}-openjdk/bin/java", "/usr/bin/java"])
    for name in ("java", f"java{major}"):
        found = shutil.which(name)
        if found:
            raw.append(found)

    candidates: list[Path] = []
    seen: set[str] = set()
    for item in raw:
        executable = _as_java_executable(item)
        if executable is None:
            continue
        key = str(executable)
        if key not in seen:
            seen.add(key)
            candidates.append(executable)
    return candidates


def find_java(major: int, preferred: str | None = None) -> dict | None:
    """Find an installed Java runtime matching the required major version."""
    for candidate in _java_candidates(major, preferred):
        info = detect_java(candidate)
        if info and info["major"] == major:
            return info
    return None


def java_status(major: int, preferred: str | None = None) -> dict:
    info = find_java(major, preferred)
    result = {"required": major, "found": info is not None}
    if info:
        result.update(info)
    else:
        result["hint"] = java_install_hint(major)
    return result


def java_install_hint(major: int) -> str:
    if major >= 25:
        return (
            f"Java {major} is required. Install a JDK {major} (for example Temurin {major}) "
            f"or point CRAFTPANEL_JAVA_{major} at your Java {major} executable."
        )
    if major >= 21:
        return (
            "Java 21 is required. Install a JDK 21 (for example Temurin 21) or set "
            "CRAFTPANEL_JAVA_21 to its java executable."
        )
    if major >= 17:
        return (
            "Java 17 is required. Install a JDK 17 (for example Temurin 17) or set "
            "CRAFTPANEL_JAVA_17 to its java executable."
        )
    if major >= 16:
        return "Java 16 is required. Install it or set CRAFTPANEL_JAVA_16 to its java executable."
    return "Java 8 is required. Install it or set CRAFTPANEL_JAVA_8 to its java executable."


def available_javas() -> list[dict]:
    """Best-effort list of usable Java installations for the doctor screen."""
    majors: set[int] = {8, 17, 21, 25}
    for name in ("JAVA_HOME", "JAVA21_HOME", "JAVA25_HOME", "JAVA17_HOME", "JAVA8_HOME"):
        value = os.environ.get(name)
        info = detect_java(value) if value else None
        if info:
            majors.add(info["major"])
    for directory in (Path.home(), Path("/usr/lib/jvm")):
        try:
            if directory.is_dir():
                for child in directory.iterdir():
                    match = re.search(r"(?:jdk|java-?)(\d+)", child.name.lower())
                    if match:
                        majors.add(int(match.group(1)))
        except OSError:
            pass
    result = []
    for major in sorted(majors):
        status = java_status(major)
        if status["found"]:
            result.append(status)
    return result


def total_memory_mb() -> int:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(int(line.split()[1]) / 1024)
    except (OSError, ValueError, IndexError):
        pass
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        return int(pages * page_size / (1024 * 1024))
    except (ValueError, OSError, AttributeError):
        return 8192


def default_ram_mb(total: int | None = None) -> int:
    total = total or total_memory_mb()
    if total >= 24 * 1024:
        return 4096
    if total >= 12 * 1024:
        return 4096
    if total >= 6 * 1024:
        return 2048
    if total >= 3 * 1024:
        return 1024
    return 768


def max_ram_slider_mb(total: int | None = None) -> int:
    total = total or total_memory_mb()
    return max(2048, min(total, 16384) // 512 * 512)


def port_is_available(port: int, host: str = "0.0.0.0") -> bool:
    if not (1 <= port <= 65535):
        return False
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
        return True
    except OSError:
        return False


def find_available_port(preferred: int = 25565, avoid: set[int] | None = None) -> int:
    avoid = avoid or set()
    start = preferred if 1 <= preferred <= 65535 else 25565
    for port in range(max(1024, start), 65536):
        if port not in avoid and port_is_available(port):
            return port
    for port in range(1024, max(1024, start)):
        if port not in avoid and port_is_available(port):
            return port
    raise ConflictError("No free network port could be found on this machine.")


def read_properties(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "!")):
            continue
        if "=" in line:
            key, value = line.split("=", 1)
            result[key.strip()] = value.strip()
    return result


def update_properties(path: Path, updates: dict[str, object]) -> None:
    """Update keys in a .properties file while keeping comments and other keys."""
    path = Path(path)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        lines = []
    pending = {key: str(value) for key, value in updates.items()}
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith(("#", "!")) and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in pending:
                out.append(f"{key}={pending.pop(key)}")
                continue
        out.append(line)
    for key, value in pending.items():
        out.append(f"{key}={value}")
    atomic_write_text(path, "\n".join(out).rstrip("\n") + "\n")


def validate_port(value) -> int:
    if isinstance(value, bool):
        raise ValidationError("Port must be a number between 1 and 65535.")
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValidationError("Port must be a number between 1 and 65535.") from None
    if not (1 <= port <= 65535):
        raise ValidationError("Port must be a number between 1 and 65535.")
    if port < 1024:
        raise ValidationError("Please use a port between 1024 and 65535 (ports below 1024 need root).")
    return port


def validate_jar(path: Path) -> bool:
    try:
        if path.stat().st_size < 22:
            return False
        with path.open("rb") as handle:
            if handle.read(2) != b"PK":
                return False
        return zipfile.is_zipfile(path)
    except OSError:
        return False


def platform_tag() -> str:
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        machine, machine
    )


def lan_ip() -> str | None:
    """The address other devices on this network can use to reach this computer (no traffic is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            address = sock.getsockname()[0]
        if address and not address.startswith("127."):
            return address
    except OSError:
        pass
    return None


def http_post_json(url: str, body, *, timeout: float = 25):
    """POST JSON and read a JSON reply (used for Modrinth's file lookups)."""
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ExternalServiceError(f"{_origin(url)} replied with an error (HTTP {exc.code}). Please try again.",
                                   detail=str(exc)) from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError) as exc:
        raise ExternalServiceError(f"Could not reach {_origin(url)}. Check your internet connection and try again.",
                                   detail=str(exc)) from exc
