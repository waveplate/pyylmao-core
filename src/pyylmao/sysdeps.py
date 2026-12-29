"""Fast Python (uv/pip) and Debian/Ubuntu system package dependency helpers."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)

# Normalized Python package name -> Debian/Ubuntu apt packages needed at build or runtime.
PYTHON_TO_APT_PACKAGES: dict[str, tuple[str, ...]] = {
    "cairosvg": ("libcairo2",),
    "jq": ("autoconf", "automake", "libtool", "gcc", "make"),
    "lxml": ("libxml2", "libxslt1.1"),
    "pdf2image": ("poppler-utils",),
    "pillow": ("libjpeg62-turbo", "zlib1g"),
    "psycopg2": ("libpq5",),
    "pydub": ("ffmpeg",),
    "pytesseract": ("tesseract-ocr",),
    "python-magic": ("libmagic1",),
    "pyzbar": ("libzbar0",),
    "soundfile": ("libsndfile1",),
    "weasyprint": ("libcairo2", "libpango-1.0-0", "libgdk-pixbuf-2.0-0"),
}

_PKG_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_APT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]*$")


def _normalize_py_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def parse_python_requirement_names(requirements_file: Path) -> list[str]:
    """Extract normalized package names from a pip requirements.txt file."""
    if not requirements_file.is_file():
        return []
    names: list[str] = []
    for raw_line in requirements_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        # Handle PEP 508 direct URLs (`name @ url`) or standard specs (`name>=1.0`)
        match = _PKG_NAME_RE.match(line)
        if match:
            names.append(_normalize_py_name(match.group(1)))
    return list(dict.fromkeys(names))


def read_system_requirements(directory: Path) -> list[str]:
    """Collect explicit and inferred Debian/Ubuntu apt packages for a directory."""
    packages: list[str] = []

    txt_file = directory / "system-requirements.txt"
    if txt_file.is_file():
        for raw_line in txt_file.read_text(encoding="utf-8", errors="replace").splitlines():
            pkg = raw_line.split("#", 1)[0].strip()
            if pkg:
                packages.append(pkg)

    json_file = directory / "_system_dependencies.json"
    if json_file.is_file():
        data = json.loads(json_file.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise ValueError("_system_dependencies.json must contain a list of package names")
        packages.extend(x.strip() for x in data if x.strip())

    req_file = directory / "requirements.txt"
    for py_pkg in parse_python_requirement_names(req_file):
        packages.extend(PYTHON_TO_APT_PACKAGES.get(py_pkg, ()))

    # Validate package names and preserve order without duplicates.
    valid: list[str] = []
    for pkg in dict.fromkeys(packages):
        if not _APT_NAME_RE.match(pkg):
            logger.warning("Ignoring invalid apt package name: %r", pkg)
            continue
        valid.append(pkg)
    return valid


def find_missing_apt_packages(packages: Iterable[str]) -> list[str]:
    """Return the subset of Debian/Ubuntu packages that are not currently installed."""
    ordered = [p for p in dict.fromkeys(packages) if _APT_NAME_RE.match(p)]
    if not ordered or not shutil.which("dpkg-query"):
        return []

    # Inspect both exact package names and virtual Provides (e.g. libmagic1t64 -> libmagic1).
    proc = subprocess.run(
        ["dpkg-query", "-W", "-f=${Status}\t${Package}\t${Provides}\n"],
        capture_output=True,
        text=True,
        check=False,
    )
    installed: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) >= 2 and parts[0].strip() == "install ok installed":
            installed.add(parts[1].strip())
            if len(parts) == 3 and parts[2].strip():
                for item in parts[2].split(","):
                    prov = item.strip().split(" ", 1)[0].strip()
                    if prov:
                        installed.add(prov)
    return [pkg for pkg in ordered if pkg not in installed]


def ensure_system_packages(packages: Iterable[str]) -> list[str]:
    """Install any missing Debian/Ubuntu apt packages needed by Python packages or commands."""
    if os.environ.get("PYYLMAO_AUTO_APT", "1").strip().lower() in ("0", "false", "no", "off"):
        return []
    missing = find_missing_apt_packages(packages)
    if not missing:
        return []
    apt_get = shutil.which("apt-get")
    if not apt_get:
        logger.warning("Missing system packages %s, but apt-get is unavailable", ", ".join(missing))
        return []

    prefix: list[str] = []
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        if not shutil.which("sudo"):
            logger.warning("Missing system packages %s, but sudo is unavailable", ", ".join(missing))
            return []
        prefix = ["sudo", "-n"]

    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    logger.info("Installing missing system packages: %s", ", ".join(missing))
    subprocess.run(
        [*prefix, apt_get, "update", "-qq"],
        check=True,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    subprocess.run(
        [*prefix, apt_get, "install", "-y", "--no-install-recommends", *missing],
        check=True,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    return missing


def pip_install_command(
    *args: str,
    wheel_dirs: Iterable[Path] = (),
) -> list[str]:
    """Build a fast `uv pip install` command (falling back to `python -m pip install`)."""
    find_links: list[str] = []
    seen_dirs: set[Path] = set()
    env_wheel_dir = os.environ.get("PYYLMAO_WHEEL_DIR")
    all_dirs = list(wheel_dirs)
    if env_wheel_dir:
        all_dirs.append(Path(env_wheel_dir))
    for d in all_dirs:
        if d.is_dir():
            resolved = d.resolve()
            if resolved not in seen_dirs:
                seen_dirs.add(resolved)
                find_links.extend(["--find-links", str(resolved)])

    uv_bin = shutil.which("uv")
    if uv_bin:
        return [uv_bin, "pip", "install", "--python", sys.executable, *find_links, *args]
    return [sys.executable, "-m", "pip", "install", *find_links, *args]


def clean_broken_dist_info() -> list[str]:
    """Remove incomplete *.dist-info directories missing METADATA (e.g. from interrupted installs)."""
    import sysconfig

    removed: list[str] = []
    purelib = sysconfig.get_path("purelib")
    if not purelib:
        return removed
    site_packages = Path(purelib)
    if not site_packages.is_dir():
        return removed
    for entry in site_packages.glob("*.dist-info"):
        if entry.is_dir() and not (entry / "METADATA").is_file():
            logger.warning("Removing corrupted dist-info directory missing METADATA: %s", entry)
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed


def install_directory_dependencies(
    directory: Path,
    *,
    requirements_name: str = "requirements.txt",
    wheel_dirs: Iterable[Path] = (),
) -> None:
    """Ensure required OS packages exist, then install Python requirements using uv/pip."""
    sys_pkgs = read_system_requirements(directory)
    if sys_pkgs:
        ensure_system_packages(sys_pkgs)

    req_file = directory / requirements_name
    if not req_file.is_file():
        return
    content = req_file.read_bytes()
    if not any(line.strip() and not line.lstrip().startswith(b"#") for line in content.splitlines()):
        return

    clean_broken_dist_info()
    cmd = pip_install_command("-r", requirements_name, wheel_dirs=wheel_dirs)
    subprocess.run(
        cmd,
        cwd=directory,
        check=True,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PIP_NO_INPUT": "1", "GIT_TERMINAL_PROMPT": "0"},
    )


def main(argv: list[str] | None = None) -> int:
    targets = [Path(arg) for arg in (argv if argv is not None else sys.argv[1:])]
    pkgs: list[str] = []
    for target in targets:
        if target.is_dir():
            pkgs.extend(read_system_requirements(target))
        elif target.is_file():
            for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
                pkg = raw_line.split("#", 1)[0].strip()
                if pkg:
                    pkgs.append(pkg)
        else:
            pkgs.append(str(target))
    ensure_system_packages(pkgs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
