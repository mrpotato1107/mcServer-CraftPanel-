"""Install a Java runtime (Eclipse Temurin JDK) into the panel's own folder.

No root access and no distro packages are needed, so this works the same on every Linux distro.
"""
from __future__ import annotations

import os
import shutil
import tarfile
import tempfile
import threading
from pathlib import Path

from .util import ExternalServiceError, InternalError, PanelError, detect_java, download_file, platform_tag

ADOPTIUM = "https://api.adoptium.net/v3/binary/latest/{major}/ga/linux/{arch}/jdk/hotspot/normal/eclipse"
ARCH = {"amd64": "x64", "arm64": "aarch64"}
SUPPORTED_MAJORS = (21, 25)


class JavaInstaller:
    def __init__(self, data_dir: Path):
        self.java_dir = Path(data_dir) / "java"
        self._lock = threading.Lock()
        self.jobs: dict[int, dict] = {}

    def install_dir(self, major: int) -> Path:
        return self.java_dir / f"jdk-{major}"

    def status(self) -> dict:
        with self._lock:
            jobs = {str(k): dict(v) for k, v in self.jobs.items()}
        return {"arch_supported": platform_tag() in ARCH, "supported": list(SUPPORTED_MAJORS), "jobs": jobs}

    def start(self, major) -> None:
        try:
            major = int(major)
        except (TypeError, ValueError):
            raise InternalError("Choose Java 21 or Java 25.") from None
        if major not in SUPPORTED_MAJORS:
            raise InternalError("The panel can install Java 21 or Java 25.")
        if platform_tag() not in ARCH:
            raise InternalError("There is no automatic Java download for this CPU. Install a JDK with your package manager.")
        with self._lock:
            current = self.jobs.get(major)
            if current and current["state"] == "running":
                return
            self.jobs[major] = {"state": "running", "error": None, "message": f"Downloading Java {major}..."}
        threading.Thread(target=self._run, args=(major,), name=f"craftpanel-java-{major}", daemon=True).start()

    def _set(self, major: int, **values) -> None:
        with self._lock:
            self.jobs.setdefault(major, {}).update(values)

    def _run(self, major: int) -> None:
        try:
            self.install(major, log=lambda text: self._set(major, message=text))
            self._set(major, state="done", error=None, message=f"Java {major} is ready.")
        except PanelError as exc:
            self._set(major, state="failed", error=exc.message, message=None)
        except Exception as exc:  # noqa: BLE001
            self._set(major, state="failed", error=f"The Java download failed: {exc}", message=None)

    def install(self, major: int, log=None) -> Path:
        arch = ARCH[platform_tag()]
        url = ADOPTIUM.format(major=major, arch=arch)
        self.java_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="craftpanel-java-", dir=self.java_dir) as tmp:
            archive = Path(tmp) / "jdk.tar.gz"
            if log:
                log(f"Downloading Java {major} (about 200 MB, one time)...")
            download_file(url, archive, timeout=900, max_bytes=400 * 1024 * 1024)
            staging = Path(tmp) / "extract"
            staging.mkdir()
            if log:
                log("Unpacking...")
            with tarfile.open(archive, "r:gz") as tar:
                for member in tar.getmembers():
                    name = member.name
                    if name.startswith(("/", "..")) or ".." in Path(name).parts or member.issym() and os.path.isabs(member.linkname):
                        raise ExternalServiceError("The Java download contained an unsafe path.")
                tar.extractall(staging)
            roots = [p for p in staging.iterdir() if p.is_dir()]
            if not roots:
                raise ExternalServiceError("The Java download was empty.")
            target = self.install_dir(major)
            if target.exists():
                shutil.rmtree(target)
            shutil.move(str(roots[0]), str(target))
        java = target / "bin" / "java"
        if not java.is_file():
            raise ExternalServiceError("The downloaded Java has no bin/java program.")
        os.chmod(java, 0o755)
        info = detect_java(java)
        if not info or info["major"] != major:
            raise ExternalServiceError(f"The downloaded runtime is not Java {major}.")
        return java
