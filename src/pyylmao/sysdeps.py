"""Fast Python (uv/pip) and Debian/Ubuntu system package dependency helpers."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.metadata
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
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_VERSION_TAG_RE = re.compile(r"^v?\d+(?:\.\d+)*(?:[.-][0-9A-Za-z._-]+)?$")
_PEP508_GIT_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]+\])?\s*@\s*(git\+[^\s;]+)"
)
_BARE_GIT_RE = re.compile(r"^\s*(git\+[^\s;]+)")
_EGG_RE = re.compile(r"(?:^|&)egg=([A-Za-z0-9][A-Za-z0-9._-]*)")


@dataclass(frozen=True)
class GitRequirement:
    package: str | None
    repo_url: str
    ref: str | None
    raw_spec: str

    @property
    def key(self) -> str:
        return f"{self.repo_url}@{self.ref or 'HEAD'}"


def is_pinned_git_ref(ref: str | None) -> bool:
    """Return True if a git ref pins a specific commit SHA or version/release tag."""
    if not ref:
        return False
    ref = ref.strip()
    if not ref or ref == "HEAD" or ref.startswith("refs/heads/"):
        return False
    if ref.startswith("refs/tags/"):
        return True
    if _GIT_SHA_RE.match(ref):
        return True
    if _VERSION_TAG_RE.match(ref):
        return True
    return False


def _strip_inline_comment(line: str) -> str:
    """Strip pip-style comments (leading `#` or whitespace followed by `#`)."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return ""
    return re.split(r"\s+#", stripped, maxsplit=1)[0].strip()


def _split_git_url(vcs_url: str) -> tuple[str, str | None, str | None]:
    """Split `git+<url>[@<ref>][#<fragment>]` into `(repo_url, ref, egg_name)`."""
    body = vcs_url[4:] if vcs_url.startswith("git+") else vcs_url
    fragment = ""
    if "#" in body:
        body, fragment = body.split("#", 1)

    egg_name: str | None = None
    if fragment:
        m = _EGG_RE.search(fragment)
        if m:
            egg_name = _normalize_py_name(m.group(1))

    # Only treat `@` in the path portion (after scheme://authority/) as `@<ref>`,
    # so `ssh://git@host/...` or `https://user@host/...` is never misparsed.
    ref: str | None = None
    scheme_idx = body.find("://")
    path_start = body.find("/", scheme_idx + 3) if scheme_idx != -1 else body.find(":")
    if path_start != -1:
        at_idx = body.rfind("@", path_start)
        if at_idx != -1:
            ref = body[at_idx + 1 :] or None
            body = body[:at_idx]

    return body, ref, egg_name


def parse_unpinned_git_requirements(requirements_file: Path) -> list[GitRequirement]:
    """Return unpinned `git+` requirements from a requirements.txt file."""
    if not requirements_file.is_file():
        return []
    results: list[GitRequirement] = []
    for raw_line in requirements_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = _strip_inline_comment(raw_line)
        if not line or line.startswith("-"):
            continue
        # Strip environment markers (`; python_version >= ...`)
        spec = line.split(";", 1)[0].strip()
        package: str | None = None
        vcs_url: str | None = None

        pep_match = _PEP508_GIT_RE.match(spec)
        if pep_match:
            package = _normalize_py_name(pep_match.group(1))
            vcs_url = pep_match.group(2)
        else:
            bare_match = _BARE_GIT_RE.match(spec)
            if bare_match:
                vcs_url = bare_match.group(1)

        if not vcs_url:
            continue

        repo_url, ref, egg_name = _split_git_url(vcs_url)
        if package is None:
            package = egg_name
        if is_pinned_git_ref(ref):
            continue
        results.append(GitRequirement(package=package, repo_url=repo_url, ref=ref, raw_spec=spec))
    return results


def get_installed_git_commit(package: str) -> str | None:
    """Return the installed VCS commit_id for a package from its direct_url.json, if any."""
    try:
        dist = importlib.metadata.distribution(package)
    except importlib.metadata.PackageNotFoundError:
        return None
    try:
        raw = dist.read_text("direct_url.json")
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    vcs_info = data.get("vcs_info")
    if isinstance(vcs_info, dict):
        commit_id = vcs_info.get("commit_id")
        if isinstance(commit_id, str) and commit_id:
            return commit_id
    return None


def get_remote_git_commit(
    repo_url: str,
    ref: str | None = None,
    *,
    timeout: float = 10.0,
) -> str | None:
    """Query the remote git repository for the current commit SHA of `ref` (or HEAD)."""
    git_bin = shutil.which("git")
    if not git_bin:
        return None

    queries: list[str]
    if not ref or ref == "HEAD":
        queries = ["HEAD"]
    elif ref.startswith("refs/"):
        queries = [ref]
    else:
        queries = [f"refs/heads/{ref}", ref]

    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for query in queries:
        try:
            proc = subprocess.run(
                [git_bin, "ls-remote", repo_url, query],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning("Could not query remote git repo %s (%s): %s", repo_url, query, error)
            return None
        if proc.returncode != 0:
            logger.warning(
                "git ls-remote failed for %s (%s): %s",
                repo_url,
                query,
                (proc.stderr or "").strip(),
            )
            return None
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if parts and _GIT_SHA_RE.match(parts[0]):
                return parts[0]
    return None


def find_outdated_git_requirements(
    requirements_file: Path,
    *,
    timeout: float = 10.0,
) -> tuple[dict[str, str], list[GitRequirement]]:
    """Check unpinned git requirements against remote HEAD/branch commits.

    Returns ``(resolved_commits, outdated_requirements)`` where ``resolved_commits``
    maps ``"<repo_url>@<ref_or_HEAD>"`` to the remote commit SHA.
    """
    if os.environ.get("PYYLMAO_AUTO_UPDATE_GIT", "1").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return {}, []

    unpinned = parse_unpinned_git_requirements(requirements_file)
    if not unpinned:
        return {}, []

    resolved: dict[str, str] = {}
    outdated: list[GitRequirement] = []
    for req in unpinned:
        remote_sha = get_remote_git_commit(req.repo_url, req.ref, timeout=timeout)
        if not remote_sha:
            continue
        resolved[req.key] = remote_sha
        installed_sha = get_installed_git_commit(req.package) if req.package else None
        if installed_sha != remote_sha:
            logger.info(
                "Remote update detected for %s (%s): %s -> %s",
                req.package or req.repo_url,
                req.ref or "HEAD",
                installed_sha[:8] if installed_sha else "not installed",
                remote_sha[:8],
            )
            outdated.append(req)
    return resolved, outdated


def sync_git_requirements_file(requirements_file: Path, *, timeout: float = 10.0) -> list[str]:
    """Check a requirements.txt for unpinned git updates and reinstall any that changed."""
    _, outdated = find_outdated_git_requirements(requirements_file, timeout=timeout)
    if not outdated:
        return []

    clean_broken_dist_info()
    reinstall_pkgs = [r.package for r in outdated if r.package]
    reinstall_specs = [r.raw_spec for r in outdated]
    uv_bin = shutil.which("uv")
    env = {**os.environ, "PIP_NO_INPUT": "1", "GIT_TERMINAL_PROMPT": "0"}
    if uv_bin and reinstall_pkgs:
        extra: list[str] = []
        for pkg in dict.fromkeys(reinstall_pkgs):
            extra.extend(["--reinstall-package", pkg])
        cmd = pip_install_command(*extra, "-r", str(requirements_file))
    else:
        cmd = pip_install_command("--upgrade", "--force-reinstall", "--no-deps", *reinstall_specs)
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, env=env)
    return [r.package or r.repo_url for r in outdated]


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
    reinstall_packages: Iterable[str] = (),
    reinstall_specs: Iterable[str] = (),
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
    env = {**os.environ, "PIP_NO_INPUT": "1", "GIT_TERMINAL_PROMPT": "0"}
    reinstall_pkgs = list(dict.fromkeys(p for p in reinstall_packages if p))
    specs = list(dict.fromkeys(s for s in reinstall_specs if s))
    uv_bin = shutil.which("uv")

    extra_args: list[str] = []
    if uv_bin and reinstall_pkgs:
        for pkg in reinstall_pkgs:
            extra_args.extend(["--reinstall-package", pkg])

    cmd = pip_install_command(*extra_args, "-r", requirements_name, wheel_dirs=wheel_dirs)
    subprocess.run(
        cmd,
        cwd=directory,
        check=True,
        stdin=subprocess.DEVNULL,
        env=env,
    )

    # For bare git specs without a package name (or when falling back to pip),
    # explicitly force-reinstall the outdated specs so new commits are applied.
    if not uv_bin and specs:
        force_cmd = pip_install_command(
            "--upgrade", "--force-reinstall", "--no-deps", *specs, wheel_dirs=wheel_dirs
        )
        subprocess.run(
            force_cmd,
            cwd=directory,
            check=True,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    elif uv_bin and specs and not reinstall_pkgs:
        force_cmd = pip_install_command(
            "--reinstall", "--no-deps", *specs, wheel_dirs=wheel_dirs
        )
        subprocess.run(
            force_cmd,
            cwd=directory,
            check=True,
            stdin=subprocess.DEVNULL,
            env=env,
        )


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if args and args[0] == "--sync-git-requirements":
        for req_arg in args[1:]:
            updated = sync_git_requirements_file(Path(req_arg))
            if updated:
                print("Updated git requirements: " + ", ".join(updated))
        return 0

    targets = [Path(arg) for arg in args]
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
